"""Deterministic CheckRunner and application RunService coordinating execution, review, and integration (S05 / T06)."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
import uuid

from hydra_orch.bridge.worker_runner import (
    WorkerRunner,
    cancel_process_tree,
    filter_worker_env,
)
from hydra_orch.bridge.worker_deadline import WorkerDeadline
from hydra_orch.core.checkpointer import (
    ExecutionStore,
    OptimisticLockError,
    StorageIntegrityError,
)
from hydra_orch.core.git_workspace import (
    GitWorkspaceError,
    GitWorkspaceService,
    IntegrationOutcome,
    WorkspaceRecord,
)
from hydra_orch.core.redaction import redact_text
from hydra_orch.core.skill_registry import SecretBundle
from hydra_orch.core.budget import BudgetGovernor
from hydra_orch.core.metrics import MetricsService
from hydra_orch.core.hitl import HITLService
from hydra_orch.model import (
    Artifact,
    CheckResult,
    CheckSpec,
    ContractViolation,
    FailureDetail,
    IntegrationStatus,
    ProcessStatus,
    ReviewDecision,
    RunSpec,
    RunStatus,
    TaskAttempt,
    TaskResult,
    TaskSpec,
    TaskStatus,
    assert_integrable,
    transition_status,
    validate_result,
)

logger = logging.getLogger(__name__)

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_token(value: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip())
    return cleaned.strip("._-") or "item"


def _normalize_rel_posix(path_str: str) -> str:
    normalized = path_str.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.strip("/")


def _write_check_artifact_atomic(
    target_path: Path,
    content: bytes,
    *,
    artifact_id: str,
    run_id: str,
    attempt_id: Optional[str],
    relative_path: str,
) -> Artifact:
    content = redact_text(content.decode("utf-8", errors="replace")).encode("utf-8")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp_path, "wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)
    digest = hashlib.sha256(content).hexdigest()
    return Artifact(
        artifact_id=artifact_id,
        run_id=run_id,
        attempt_id=attempt_id,
        relative_path=relative_path,
        kind="check_output",
        sha256=digest,
        size_bytes=len(content),
    )


@dataclass(frozen=True)
class TaskExecutionOutcome:
    """Complete outcome of executing a single TaskAttempt through WorkerRunner, GitWorkspaceService, and CheckRunner."""

    run_id: str
    task_id: str
    attempt: TaskAttempt
    workspace: WorkspaceRecord
    result: TaskResult
    worker_raw: Dict[str, Any]


class CheckRunner:
    """
    Executes CheckSpec commands deterministically as argv arrays (without shell) inside a target workspace,
    capturing stdout/stderr as SHA-256 artifacts and binding results to tested_sha (RT06 / T06.1).
    """

    def __init__(
        self,
        repo_root: Union[str, Path],
        runtime_dir: Union[str, Path] = ".orchestrator",
        default_timeout_seconds: float = 120.0,
    ):
        self.repo_root = Path(os.path.realpath(repo_root))
        rt_candidate = Path(runtime_dir)
        if not rt_candidate.is_absolute():
            rt_candidate = self.repo_root / rt_candidate
        self.runtime_dir = Path(os.path.realpath(rt_candidate))
        self.default_timeout_seconds = default_timeout_seconds

    def diagnostics(self, run_id, scope, results, *, tail_chars=2000):
        """Bounded redacted excerpts from the canonical check logs."""
        directory = self.runtime_dir/'run'/_sanitize_token(run_id)/'checks'/_sanitize_token(scope)
        details = []
        for result in results:
            output = []
            for stream in ('stdout', 'stderr'):
                path = directory/(_sanitize_token(result.check_id)+'.'+stream+'.log')
                if path.is_file():
                    with path.open('rb') as log:
                        log.seek(max(0, path.stat().st_size-tail_chars*4))
                        output.append(redact_text(log.read().decode('utf-8', errors='replace')[-tail_chars:]))
            details.append({**result.model_dump(mode='json'), 'output': '\n'.join(output)})
        return details

    async def run_checks(
        self,
        *,
        run_id: str,
        attempt_id: Optional[str],
        workspace_path: Union[str, Path],
        tested_sha: str,
        checks: Sequence[CheckSpec],
        scope_prefix: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        allowed_env: Optional[Mapping[str, str]] = None,
        on_check: Optional[Callable] = None,
    ) -> Tuple[Tuple[CheckResult, ...], Tuple[Artifact, ...]]:
        """Execute a sequence of CheckSpecs and return (check_results, artifacts)."""
        ws_real = Path(os.path.realpath(workspace_path))
        if not ws_real.exists() or not ws_real.is_dir():
            raise ContractViolation(
                "workspace_invalid",
                f"Check workspace directory does not exist: '{ws_real}'",
            )

        safe_run = _sanitize_token(run_id)
        safe_scope = _sanitize_token(scope_prefix or attempt_id or "integration")
        checks_dir = self.runtime_dir / "run" / safe_run / "checks" / safe_scope
        checks_dir.mkdir(parents=True, exist_ok=True)

        env = filter_worker_env(allowed_env=allowed_env)
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        env["HYDRA_CHECK_WORKSPACE"] = str(ws_real)
        effective_timeout = timeout_seconds or self.default_timeout_seconds

        results: List[CheckResult] = []
        artifacts: List[Artifact] = []
        failed_node_preparations: set[Path] = set()

        for spec in checks:
            if spec.cwd:
                target_cwd = Path(os.path.realpath(ws_real / spec.cwd))
                ws_norm = os.path.normcase(str(ws_real))
                cwd_norm = os.path.normcase(str(target_cwd))
                if not (cwd_norm == ws_norm or cwd_norm.startswith(ws_norm + os.sep)):
                    raise ContractViolation(
                        "scope_violation",
                        f"Check '{spec.check_id}' cwd '{spec.cwd}' escapes workspace '{ws_real}'",
                    )
            else:
                target_cwd = ws_real

            t0 = time.perf_counter()
            stdout_bytes = b""
            stderr_bytes = b""
            exit_code = -1
            proc: Optional[asyncio.subprocess.Process] = None
            communication = None
            command = list(spec.command)
            node_binary = command[1] if (len(command) > 1 and Path(command[0]).name.casefold() in {'node', 'node.exe'}
                                        and command[1].startswith("node_modules/")) else None
            node_setup = tuple(spec.command[1:3]) == ('-m', 'hydra_orch.core.node_check')
            if node_binary:
                for candidate in (target_cwd, *target_cwd.parents):
                    binary = candidate / node_binary
                    if candidate.is_relative_to(ws_real) and binary.is_file() and binary.resolve().is_relative_to(ws_real):
                        command[1] = str(binary)
                        break

            try:
                if node_binary and target_cwd in failed_node_preparations:
                    raise ValueError("Verificação indisponível após falha na preparação das dependências.")
                if node_binary and (target_cwd / command[1]).is_file() and not (target_cwd / command[1]).resolve().is_relative_to(ws_real):
                    raise ValueError("O binário da verificação sai da cópia isolada.")
                kwargs: Dict[str, Any] = {
                    "cwd": str(target_cwd),
                    "stdin": asyncio.subprocess.DEVNULL,
                    "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.PIPE,
                    "env": ({key: value for key, value in env.items() if key not in {
                        'OMNIROUTE_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY',
                    }} if node_setup else env),
                }
                if os.name != "nt":
                    kwargs["start_new_session"] = True
                else:
                    kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

                proc = await asyncio.create_subprocess_exec(*command, **kwargs)
                communication = asyncio.create_task(proc.communicate())
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    asyncio.shield(communication),
                    timeout=effective_timeout,
                )
                exit_code = int(proc.returncode if proc.returncode is not None else 1)
            except asyncio.CancelledError:
                if proc is not None and proc.pid:
                    await cancel_process_tree(proc.pid)
                    await proc.wait()
                if communication is not None:
                    await asyncio.gather(communication, return_exceptions=True)
                raise
            except asyncio.TimeoutError:
                if proc is not None and proc.pid:
                    await cancel_process_tree(proc.pid)
                if communication is not None:
                    try:
                        stdout_bytes, stderr_bytes = await asyncio.wait_for(communication, timeout=5)
                    except asyncio.TimeoutError:
                        pass
                stderr_bytes = (
                    stderr_bytes
                    + f"\nCheck '{spec.check_id}' timed out after {effective_timeout}s\n".encode("utf-8")
                )
                exit_code = 124
            except FileNotFoundError as exc:
                stderr_bytes = f"Check executable not found: {exc}\n".encode("utf-8")
                exit_code = 127
            except Exception as exc:
                stderr_bytes = f"Check execution failed: {exc}\n".encode("utf-8")
                exit_code = 1

            duration = max(time.perf_counter() - t0, 0.0)
            if exit_code and node_setup:
                failed_node_preparations.add(target_cwd)
            safe_chk = _sanitize_token(spec.check_id)
            stdout_file = checks_dir / f"{safe_chk}.stdout.log"
            stderr_file = checks_dir / f"{safe_chk}.stderr.log"

            try:
                stdout_rel = _normalize_rel_posix(str(stdout_file.relative_to(self.repo_root)))
                stderr_rel = _normalize_rel_posix(str(stderr_file.relative_to(self.repo_root)))
            except ValueError:
                stdout_rel = f".orchestrator/run/{safe_run}/checks/{safe_scope}/{safe_chk}.stdout.log"
                stderr_rel = f".orchestrator/run/{safe_run}/checks/{safe_scope}/{safe_chk}.stderr.log"

            stdout_art_id = f"art-chk-{safe_scope}-{safe_chk}-stdout"
            stderr_art_id = f"art-chk-{safe_scope}-{safe_chk}-stderr"

            stdout_art = _write_check_artifact_atomic(
                stdout_file,
                stdout_bytes,
                artifact_id=stdout_art_id,
                run_id=run_id,
                attempt_id=attempt_id,
                relative_path=stdout_rel,
            )
            stderr_art = _write_check_artifact_atomic(
                stderr_file,
                stderr_bytes,
                artifact_id=stderr_art_id,
                run_id=run_id,
                attempt_id=attempt_id,
                relative_path=stderr_rel,
            )
            artifacts.extend((stdout_art, stderr_art))

            results.append(
                CheckResult(
                    check_id=spec.check_id,
                    command=spec.command,
                    cwd=spec.cwd,
                    tested_sha=tested_sha,
                    exit_code=exit_code,
                    duration_seconds=duration,
                    stdout_artifact_id=stdout_art.artifact_id,
                    stderr_artifact_id=stderr_art.artifact_id,
                )
            )
            if on_check is not None:
                await on_check(results[-1], (stdout_art, stderr_art))

        return tuple(results), tuple(artifacts)


class RunService:
    """
    Canonical application service coordinating run submission, isolated worktree execution,
    deterministic check validation, optimistic review, serialized integration, retry, and cancellation (T06).
    """

    def __init__(
        self,
        repo_root: Union[str, Path],
        store: Optional[ExecutionStore] = None,
        git_workspace: Optional[GitWorkspaceService] = None,
        worker_runner: Optional[WorkerRunner] = None,
        check_runner: Optional[CheckRunner] = None,
        runtime_dir: Union[str, Path] = ".orchestrator",
        budget_governor: Optional[BudgetGovernor] = None,
    ):
        self.repo_root = GitWorkspaceService.resolve_repo_root(repo_root)
        rt_candidate = Path(runtime_dir)
        if not rt_candidate.is_absolute():
            rt_candidate = self.repo_root / rt_candidate
        self.runtime_dir = Path(os.path.realpath(rt_candidate))

        self.store = store or ExecutionStore(
            db_path=self.runtime_dir / "checkpoints.sqlite",
        )
        self.git_workspace = git_workspace or GitWorkspaceService(
            repo_root=self.repo_root,
            runtime_dir=self.runtime_dir,
            store=self.store,
        )
        if self.git_workspace.store is None:
            self.git_workspace.store = self.store
        self.worker_runner = worker_runner or WorkerRunner()
        self.check_runner = check_runner or CheckRunner(
            repo_root=self.repo_root,
            runtime_dir=self.runtime_dir,
        )
        self._workspaces_by_root: Dict[str, GitWorkspaceService] = {
            os.path.normcase(str(self.repo_root)): self.git_workspace
        }
        self._check_runners_by_root: Dict[str, CheckRunner] = {
            os.path.normcase(str(self.repo_root)): self.check_runner
        }
        self._project_meta: Dict[str, Dict[str, str]] = {}
        self.budget_governor = budget_governor or BudgetGovernor(self.store)

    def _get_git_workspace(self, repo_root: Union[str, Path]) -> GitWorkspaceService:
        resolved = GitWorkspaceService.resolve_repo_root(repo_root)
        key = os.path.normcase(str(resolved))
        ws = self._workspaces_by_root.get(key)
        if ws is None:
            rt_dir = resolved / ".orchestrator" if resolved != self.repo_root else self.runtime_dir
            ws = GitWorkspaceService(
                repo_root=resolved,
                runtime_dir=rt_dir,
                store=self.store,
            )
            self._workspaces_by_root[key] = ws
        return ws

    def _get_check_runner(self, repo_root: Union[str, Path]) -> CheckRunner:
        resolved = GitWorkspaceService.resolve_repo_root(repo_root)
        key = os.path.normcase(str(resolved))
        cr = self._check_runners_by_root.get(key)
        if cr is None:
            rt_dir = resolved / ".orchestrator" if resolved != self.repo_root else self.runtime_dir
            cr = CheckRunner(
                repo_root=resolved,
                runtime_dir=rt_dir,
            )
            self._check_runners_by_root[key] = cr
        return cr

    async def create_project(
        self,
        canonical_root: Union[str, Path],
        name: str,
        base_branch: str = "main",
        base_sha: Optional[str] = None,
        project_id: Optional[str] = None,
        allow_plain_folder: bool = False,
    ) -> Dict[str, Any]:
        """Validate a Git repository root and register it as a project in ExecutionStore."""
        await self.store.initialize()
        raw_str = str(canonical_root).strip()
        if not raw_str or ".." in Path(raw_str).parts:
            raise ContractViolation(
                "workspace_invalid",
                f"Invalid or path-traversal canonical_root: '{canonical_root}'",
            )
        candidate = Path(os.path.realpath(raw_str))
        if not candidate.exists() or not candidate.is_dir():
            raise ContractViolation(
                "workspace_invalid",
                f"A pasta '{canonical_root}' não existe neste computador ou não é uma pasta.",
            )
        is_git = (candidate / ".git").exists()
        if not is_git and not allow_plain_folder:
            raise ContractViolation("workspace_invalid", "Esta operação exige um repositório Git. Para conversar em uma pasta comum, cadastre-a pelo Novo chat.")
        resolved_root = GitWorkspaceService.resolve_repo_root(candidate) if is_git else candidate
        if os.path.normcase(str(resolved_root)) != os.path.normcase(str(candidate)):
            raise ContractViolation(
                "workspace_invalid",
                f"Path '{canonical_root}' is not the top-level Git root ('{resolved_root}')",
            )

        resolved_sha = None
        if is_git:
            ws = self._get_git_workspace(resolved_root)
            if base_sha:
                resolved_sha = ws.resolve_commit_sha(base_sha)
            else:
                try:
                    resolved_sha = ws.resolve_commit_sha(base_branch)
                except (ContractViolation, GitWorkspaceError):
                    try:
                        resolved_sha = ws.resolve_commit_sha("HEAD")
                    except (ContractViolation, GitWorkspaceError):
                        if not allow_plain_folder:
                            raise
                        is_git = False  # An empty repository can still be used as a folder.
        kind = "git" if is_git else "folder"

        pid = project_id or f"proj-{uuid.uuid4().hex[:12]}"
        now_iso = datetime.now(timezone.utc).isoformat()

        async with self.store._connect() as db:
            async with self.store._transaction(db):
                cur = await db.execute(
                    "SELECT id, canonical_root FROM projects WHERE id = ? OR canonical_root = ?",
                    (pid, str(resolved_root)),
                )
                existing = await cur.fetchone()
                if existing is not None:
                    raise StorageIntegrityError(
                        f"Project already registered for root '{resolved_root}' (id={existing['id']})"
                    )
                await db.execute(
                    """
                    INSERT INTO projects (id, canonical_root, name, created_at, updated_at,metadata_json,base_branch,base_sha)
                    VALUES (?, ?, ?, ?, ?,?,?,?)
                    """,
                    (pid, str(resolved_root), name.strip(), now_iso, now_iso,json.dumps({"workspace_kind":kind}),base_branch if is_git else None,resolved_sha),
                )

        self._project_meta[pid] = {
            "base_branch": base_branch if is_git else None,
            "base_sha": resolved_sha,
            "workspace_kind": kind,
        }
        return {
            "id": pid,
            "canonical_root": str(resolved_root),
            "name": name.strip(),
            "base_branch": base_branch if is_git else None,
            "base_sha": resolved_sha,
            "workspace_kind": kind,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

    async def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a registered project by ID."""
        await self.store.initialize()
        async with self.store._connect() as db:
            cur = await db.execute(
                "SELECT id, canonical_root, name, created_at, updated_at,metadata_json,base_branch,base_sha FROM projects WHERE id = ?",
                (project_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            meta = self._project_meta.get(project_id, {})
            kind = json.loads(row["metadata_json"]).get("workspace_kind", "git")
            base_branch = meta.get("base_branch", row["base_branch"] or "main") if kind == "git" else None
            base_sha = meta.get("base_sha") or row["base_sha"]
            if not base_sha and kind == "git":
                try:
                    ws = self._get_git_workspace(row["canonical_root"])
                    base_sha = ws.resolve_commit_sha("HEAD")
                except Exception:
                    base_sha = "0" * 40
            return {
                "id": row["id"],
                "canonical_root": row["canonical_root"],
                "name": row["name"],
                "base_branch": base_branch,
                "base_sha": base_sha,
                "workspace_kind": kind,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    async def list_projects(self) -> List[Dict[str, Any]]:
        """List all registered projects."""
        await self.store.initialize()
        async with self.store._connect() as db:
            cur = await db.execute("SELECT id FROM projects ORDER BY created_at DESC, id ASC")
            ids = [r["id"] for r in await cur.fetchall()]
        projects: List[Dict[str, Any]] = []
        for pid in ids:
            proj = await self.get_project(pid)
            if proj is not None:
                projects.append(proj)
        return projects

    async def submit_run(
        self,
        run_spec: RunSpec,
        *,
        request_hash: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Validate repository and base_sha, then persist RunSpec idempotently in ExecutionStore."""
        await self.store.initialize()
        resolved_root = GitWorkspaceService.resolve_repo_root(run_spec.repo_root)
        if os.path.normcase(str(resolved_root)) != os.path.normcase(str(self.repo_root)):
            proj = await self.get_project(run_spec.project_id)
            if proj is None or os.path.normcase(str(proj["canonical_root"])) != os.path.normcase(str(resolved_root)):
                raise ContractViolation(
                    "workspace_invalid",
                    f"RunSpec repo_root '{resolved_root}' does not match service repo_root '{self.repo_root}'",
                )
        ws = self._get_git_workspace(resolved_root)
        verified_sha = ws.resolve_commit_sha(run_spec.base_sha)
        if verified_sha != run_spec.base_sha:
            raise ContractViolation(
                "base_sha_mismatch",
                f"RunSpec base_sha '{run_spec.base_sha}' did not resolve to exact commit '{verified_sha}'",
            )
        return await self.store.submit_run_idempotent(
            run_spec,
            request_hash=request_hash,
            initial_status=RunStatus.QUEUED,
            correlation_id=correlation_id,
        )

    async def _ensure_run_running(
        self,
        run_id: str,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        current_status = RunStatus(run_rec["status"])
        if current_status == RunStatus.RUNNING:
            return run_rec
        if current_status in {RunStatus.QUEUED, RunStatus.WAITING, RunStatus.REVIEWING}:
            ev_type = "run.started" if current_status == RunStatus.QUEUED else "run.resumed"
            return await self.store.update_run_status_atomic(
                run_id=run_id,
                new_status=RunStatus.RUNNING,
                expected_revision=int(run_rec["revision"]),
                event_type=ev_type,
                correlation_id=correlation_id,
            )
        raise ContractViolation(
            "invalid_run_state",
            f"Run '{run_id}' in terminal status '{current_status.value}' cannot start task execution",
        )

    async def _prepare_task_running(
        self,
        run_id: str,
        task_id: str,
        allow_retry_from_terminal: bool = False,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        task_rec = await self.store.get_task(task_id)
        if task_rec is None or task_rec["run_id"] != run_id:
            raise StorageIntegrityError(f"Task '{task_id}' not found in run '{run_id}'")

        for dependency_id in task_rec["spec"].dependencies:
            dependency = await self.store.get_task(dependency_id)
            if dependency is None or dependency["status"] != TaskStatus.ACCEPTED.value:
                raise ContractViolation("dependency_not_accepted", "Dependencies require explicit acceptance before dispatch")

        current_status = TaskStatus(task_rec["status"])
        current_rev = int(task_rec["revision"])

        if current_status == TaskStatus.RUNNING:
            return task_rec

        if current_status in {TaskStatus.PENDING, TaskStatus.NEEDS_CONTEXT, TaskStatus.BLOCKED}:
            return await self.store.update_task_status_atomic(
                task_id=task_id,
                new_status=TaskStatus.RUNNING,
                expected_revision=current_rev,
                event_type="task.started",
                correlation_id=correlation_id,
            )

        if allow_retry_from_terminal and current_status in {
            TaskStatus.FAILED,
            TaskStatus.REJECTED,
            TaskStatus.CANCELLED,
        }:
            async with self.store._connect() as db:
                async with self.store._transaction(db):
                    await self.store._assert_no_pending_hitl_in_tx(db, run_id)
                    upd = await db.execute(
                        """
                        UPDATE tasks
                        SET status = ?, revision = revision + 1, updated_at = datetime('now')
                        WHERE id = ? AND revision = ?
                        """,
                        (TaskStatus.RUNNING.value, task_id, current_rev),
                    )
                    if upd.rowcount != 1:
                        raise OptimisticLockError(f"Concurrent modification on task '{task_id}'")
                    await self.store._insert_event_in_tx(
                        db,
                        run_id=run_id,
                        event_type="task.started",
                        payload={
                            "previous_status": current_status.value,
                            "status": TaskStatus.RUNNING.value,
                            "revision": current_rev + 1,
                            "retry": True,
                        },
                        correlation_id=correlation_id,
                        task_id=task_id,
                    )
            refreshed = await self.store.get_task(task_id)
            assert refreshed is not None
            return refreshed

        raise ContractViolation(
            "invalid_task_state",
            f"Task '{task_id}' in status '{current_status.value}' cannot be started",
        )

    async def execute_task_attempt(
        self,
        run_id: str,
        task_id: str,
        *,
        prompt: Optional[str] = None,
        provider: str = "local_cli",
        model: str = "default",
        dry_run: bool = False,
        custom_command: Optional[Sequence[str]] = None,
        extra_args: Sequence[str] = (),
        forbidden_paths: Sequence[str] = (),
        allowed_env: Optional[Mapping[str, str]] = None,
        secret_bundle: Optional[SecretBundle] = None,
        allow_retry_from_terminal: bool = False,
        execution_base_sha: Optional[str] = None,
        resume_from_attempt_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        on_worker_line: Optional[Callable[[bytes], Awaitable[None]]] = None,
        worker_deadline: Optional[WorkerDeadline] = None,
    ) -> TaskExecutionOutcome:
        """Execute a single task attempt inside an isolated Git worktree with optional SecretBundle."""
        merged_env: Optional[Dict[str, str]] = None
        if secret_bundle is not None or allowed_env is not None:
            merged_env = {}
            if secret_bundle is not None:
                merged_env.update(secret_bundle.as_allowed_env())
            if allowed_env is not None:
                merged_env.update(allowed_env)
        scope_cm = secret_bundle.redaction_scope() if secret_bundle is not None else nullcontext()
        with scope_cm:
            return await self._execute_task_attempt_inner(
                run_id,
                task_id,
                prompt=prompt,
                provider=provider,
                model=model,
                dry_run=dry_run,
                custom_command=custom_command,
                extra_args=extra_args,
                forbidden_paths=forbidden_paths,
                allowed_env=merged_env,
                secret_bundle=secret_bundle,
                allow_retry_from_terminal=allow_retry_from_terminal,
                execution_base_sha=execution_base_sha,
                resume_from_attempt_id=resume_from_attempt_id,
                correlation_id=correlation_id,
                on_worker_line=on_worker_line,
                worker_deadline=worker_deadline,
            )

    async def _execute_task_attempt_inner(
        self,
        run_id: str,
        task_id: str,
        *,
        prompt: Optional[str] = None,
        provider: str = "local_cli",
        model: str = "default",
        dry_run: bool = False,
        custom_command: Optional[Sequence[str]] = None,
        extra_args: Sequence[str] = (),
        forbidden_paths: Sequence[str] = (),
        allowed_env: Optional[Mapping[str, str]] = None,
        allow_retry_from_terminal: bool = False,
        secret_bundle: Optional[SecretBundle] = None,
        execution_base_sha: Optional[str] = None,
        resume_from_attempt_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        on_worker_line: Optional[Callable[[bytes], Awaitable[None]]] = None,
        worker_deadline: Optional[WorkerDeadline] = None,
    ) -> TaskExecutionOutcome:
        """
        Execute a single task attempt inside an isolated Git worktree, validate scope, commit patch,
        run acceptance checks on the resulting commit SHA, and persist TaskResult atomically.
        """
        await HITLService(self.store).assert_dispatchable(run_id)
        run_pre = await self.store.get_run(run_id)
        if run_pre is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        await self.budget_governor.assert_dispatchable(run_id, correlation_id=correlation_id)

        task_pre = await self.store.get_task(task_id)
        if task_pre is None or task_pre["run_id"] != run_id:
            raise StorageIntegrityError(f"Task '{task_id}' not found in run '{run_id}'")

        prior_attempts = await self.store.list_attempts(task_id)
        pre_spec: RunSpec = run_pre["spec"]
        if RunStatus(run_pre["status"]) not in {RunStatus.SUCCEEDED, RunStatus.CANCELLED}:
            if len(prior_attempts) >= pre_spec.budget_policy.max_attempts:
                raise ContractViolation(
                    "max_attempts_exceeded",
                    f"Task '{task_id}' has reached max_attempts ({pre_spec.budget_policy.max_attempts})",
                )

        run_rec = await self._ensure_run_running(run_id, correlation_id=correlation_id)
        run_spec: RunSpec = run_rec["spec"]
        effective_base = execution_base_sha or run_spec.base_sha
        if effective_base != run_spec.base_sha:
            async with self.store._connect() as db:
                proof = await (await db.execute("SELECT 1 FROM integrations WHERE run_id=? AND result_sha=? AND status='integrated'", (run_id, effective_base))).fetchone()
            if proof is None:
                raise ContractViolation("base_sha_mismatch", "Task base must be an integrated checkpoint of this run")
        resume_attempt = None
        if resume_from_attempt_id:
            resume_attempt = await self.store.get_attempt(resume_from_attempt_id)
            if (resume_attempt is None or resume_attempt.run_id != run_id or resume_attempt.task_id != task_id
                    or resume_attempt.process_status in {ProcessStatus.QUEUED, ProcessStatus.RUNNING}
                    or resume_attempt.base_sha != effective_base or not resume_attempt.workspace_path):
                raise ContractViolation("handoff_invalid", "Handoff requires a terminal attempt of the same task and base")

        # Re-check max_attempts right before mutating task status to RUNNING
        prior_attempts = await self.store.list_attempts(task_id)
        if len(prior_attempts) >= run_spec.budget_policy.max_attempts:
            raise ContractViolation(
                "max_attempts_exceeded",
                f"Task '{task_id}' has reached max_attempts ({run_spec.budget_policy.max_attempts})",
            )

        task_rec = await self._prepare_task_running(
            run_id=run_id,
            task_id=task_id,
            allow_retry_from_terminal=allow_retry_from_terminal,
            correlation_id=correlation_id,
        )
        task_spec: TaskSpec = task_rec["spec"]
        ordinal = (prior_attempts[-1].ordinal + 1) if prior_attempts else 1
        attempt_id = f"att_{_sanitize_token(task_id)}_{ordinal}"
        result_id = f"res_{_sanitize_token(task_id)}_{ordinal}"

        git_ws = self._get_git_workspace(run_spec.repo_root)
        chk_runner = self._get_check_runner(run_spec.repo_root)
        cancel_ctx: Dict[str, Any] = {
            "ws_record": None,
            "started_dt": None,
            "attempt_saved": False,
        }

        async def _reconcile_cancelled_attempt() -> None:
            with suppress(Exception):
                await self.worker_runner.cancel(attempt_id, reason="asyncio_cancelled")
            ws_cancel: Optional[WorkspaceRecord] = cancel_ctx.get("ws_record")
            if cancel_ctx.get("attempt_saved"):
                cur_att = await self.store.get_attempt(attempt_id)
                if cur_att is not None and cur_att.process_status in {ProcessStatus.QUEUED, ProcessStatus.RUNNING}:
                    cancelled_att = TaskAttempt(
                        attempt_id=cur_att.attempt_id,
                        task_id=cur_att.task_id,
                        run_id=cur_att.run_id,
                        ordinal=cur_att.ordinal,
                        executor_id=cur_att.executor_id,
                        provider=cur_att.provider,
                        model=cur_att.model,
                        base_sha=cur_att.base_sha,
                        workspace_path=cur_att.workspace_path,
                        provider_session=cur_att.provider_session,
                        process_status=ProcessStatus.CANCELLED,
                        exit_code=None,
                        started_at=cur_att.started_at or cancel_ctx.get("started_dt") or datetime.now(timezone.utc),
                        finished_at=datetime.now(timezone.utc),
                        exit_reason="asyncio_cancelled",
                    )
                    await self.store.save_attempt_atomic(
                        cancelled_att,
                        event_type="attempt.finished",
                        event_payload={"cancelled": True, "reason": "asyncio_cancelled"},
                        correlation_id=correlation_id,
                    )
                if ws_cancel is not None:
                    ws_cancel.status = "preserved"
                    with suppress(Exception):
                        await git_ws.save_workspace_record(ws_cancel)
            cur_task = await self.store.get_task(task_id)
            if cur_task is not None and TaskStatus(cur_task["status"]) in {
                TaskStatus.PENDING,
                TaskStatus.RUNNING,
                TaskStatus.NEEDS_CONTEXT,
                TaskStatus.BLOCKED,
            }:
                with suppress(OptimisticLockError):
                    await self.store.update_task_status_atomic(
                        task_id=task_id,
                        new_status=TaskStatus.CANCELLED,
                        expected_revision=int(cur_task["revision"]),
                        event_type="task.cancelled",
                        event_payload={"reason": "asyncio_cancelled", "attempt_id": attempt_id},
                        correlation_id=correlation_id,
                    )

        try:
            return await self._run_prepared_task_attempt(
                run_id=run_id,
                task_id=task_id,
                task_spec=task_spec,
                ordinal=ordinal,
                attempt_id=attempt_id,
                result_id=result_id,
                effective_base=effective_base,
                resume_attempt=resume_attempt,
                git_ws=git_ws,
                chk_runner=chk_runner,
                cancel_ctx=cancel_ctx,
                prompt=prompt,
                provider=provider,
                model=model,
                dry_run=dry_run,
                custom_command=custom_command,
                extra_args=extra_args,
                forbidden_paths=forbidden_paths,
                allowed_env=allowed_env,
                secret_bundle=secret_bundle,
                correlation_id=correlation_id,
                on_worker_line=on_worker_line,
                worker_deadline=worker_deadline,
            )
        except asyncio.CancelledError:
            cleanup_task = asyncio.create_task(_reconcile_cancelled_attempt())
            await asyncio.shield(cleanup_task)
            raise

    async def _run_prepared_task_attempt(
        self,
        *,
        run_id: str,
        task_id: str,
        task_spec: TaskSpec,
        ordinal: int,
        attempt_id: str,
        result_id: str,
        effective_base: str,
        resume_attempt: Optional[TaskAttempt],
        git_ws: GitWorkspaceService,
        chk_runner: CheckRunner,
        cancel_ctx: Dict[str, Any],
        prompt: Optional[str],
        provider: str,
        model: str,
        dry_run: bool,
        custom_command: Optional[Sequence[str]],
        extra_args: Sequence[str],
        forbidden_paths: Sequence[str],
        allowed_env: Optional[Mapping[str, str]],
        secret_bundle: Optional[SecretBundle],
        correlation_id: Optional[str],
        on_worker_line: Optional[Callable[[bytes], Awaitable[None]]] = None,
        worker_deadline: Optional[WorkerDeadline] = None,
    ) -> TaskExecutionOutcome:
        human_context = await HITLService(self.store).context_for_task(run_id, task_id)
        if human_context:
            prompt = (prompt or task_spec.objective) + "\n\nOperator responses (JSON):\n" + json.dumps(human_context, sort_keys=True)

        # 1. Create isolated Git worktree at pinned base_sha
        ws_record = git_ws.create_worktree(
            run_id=run_id,
            task_id=task_id,
            attempt_id=attempt_id,
            base_sha=effective_base,
        )
        cancel_ctx["ws_record"] = ws_record

        if resume_attempt is not None:
            prior = await self.store.get_result_by_attempt(resume_attempt.attempt_id)
            if prior and prior.patch_commit_sha and any(f.code == "acceptance_check_failed" for f in prior.failures):
                # Checks may generate ignored or untracked output. Only copy the
                # patch that passed scope validation before they ran.
                patch = git_ws._run_git_bytes(
                    ["diff", "--binary", "--no-ext-diff", effective_base, prior.patch_commit_sha],
                    cwd=ws_record.canonical_path, check=True,
                ).stdout
                applied = git_ws._run_git_bytes(["apply", "--binary", "-"],
                    cwd=ws_record.canonical_path, input_bytes=patch)
                if applied.returncode or not git_ws.validate_worktree_scope(
                    ws_record.canonical_path, base_sha=effective_base, allowed_paths=task_spec.allowed_paths,
                    forbidden_paths=forbidden_paths,
                ).valid:
                    raise ContractViolation("handoff_scope_violation", "Não foi possível restaurar o patch verificado.")
            else:
                git_ws.restore_attempt_state(Path(resume_attempt.workspace_path), ws_record,
                    allowed_paths=task_spec.allowed_paths, forbidden_paths=forbidden_paths)
        started_dt = datetime.now(timezone.utc)
        cancel_ctx["started_dt"] = started_dt
        running_attempt = TaskAttempt(
            attempt_id=attempt_id,
            task_id=task_id,
            run_id=run_id,
            ordinal=ordinal,
            executor_id=task_spec.assigned_executor,
            provider=provider,
            model=model,
            base_sha=effective_base,
            workspace_path=str(ws_record.canonical_path),
            process_status=ProcessStatus.RUNNING,
            started_at=started_dt,
        )
        await self.store.save_attempt_atomic(
            running_attempt,
            event_type="attempt.started",
            correlation_id=correlation_id,
        )
        cancel_ctx["attempt_saved"] = True
        await git_ws.save_workspace_record(ws_record)

        safe_run = _sanitize_token(run_id)
        safe_att = _sanitize_token(attempt_id)
        logs_dir = git_ws.runtime_dir / "run" / safe_run / "logs" / safe_att
        logs_rel_prefix = f".orchestrator/run/{safe_run}/logs/{safe_att}"

        # 2. Run worker subprocess in worktree
        worker_raw = await self.worker_runner.execute_task_in_worktree(
            ws_record.canonical_path,
            prompt or task_spec.objective,
            cli_name=task_spec.assigned_executor,
            timeout=float(task_spec.timeout_seconds),
            dry_run=dry_run,
            forbidden_files=list(forbidden_paths),
            attempt_id=attempt_id,
            task_id=task_id,
            run_id=run_id,
            ordinal=ordinal,
            provider=provider,
            model=model,
            base_sha=effective_base,
            custom_command=custom_command,
            extra_args=extra_args,
            allowed_env=allowed_env,
            artifacts_dir=logs_dir,
            artifacts_rel_prefix=logs_rel_prefix,
            **({'on_line': on_worker_line, 'deadline': worker_deadline} if on_worker_line or worker_deadline else {}),
        )

        raw_attempt: TaskAttempt = worker_raw["attempt"]
        # Ensure executor_id matches task_spec.assigned_executor for strict attribution validation
        finished_attempt = TaskAttempt(
            attempt_id=raw_attempt.attempt_id,
            task_id=task_spec.task_id,
            run_id=run_id,
            ordinal=ordinal,
            executor_id=task_spec.assigned_executor,
            provider=provider,
            model=model,
            base_sha=effective_base,
            workspace_path=str(ws_record.canonical_path),
            provider_session=raw_attempt.provider_session,
            process_status=raw_attempt.process_status,
            exit_code=raw_attempt.exit_code,
            started_at=raw_attempt.started_at or started_dt,
            finished_at=raw_attempt.finished_at or datetime.now(timezone.utc),
            exit_reason=raw_attempt.exit_reason,
        )
        worker_artifacts: List[Artifact] = list(worker_raw.get("artifacts", ()))
        is_simulated = bool(worker_raw.get("simulated", False))

        # 3. Evaluate worker output, scope, diff, and checks
        if is_simulated:
            ws_record.status = "preserved"
            await git_ws.save_workspace_record(ws_record)
            result = TaskResult(
                result_id=result_id,
                attempt_id=attempt_id,
                run_id=run_id,
                base_sha=effective_base,
                process_status=finished_attempt.process_status,
                exit_code=finished_attempt.exit_code,
                task_status=TaskStatus.FAILED,
                summary="Dry-run simulated execution completed (not eligible for review or integration)",
                simulated=True,
                artifacts=tuple(worker_artifacts),
                failures=(
                    FailureDetail(
                        code="simulated_execution",
                        message="Simulated dry-run results cannot be promoted to ready_for_review or integrated",
                        retryable=False,
                    ),
                ),
            )
        elif finished_attempt.process_status != ProcessStatus.EXITED or finished_attempt.exit_code != 0:
            ws_record.status = "preserved"
            await git_ws.save_workspace_record(ws_record)
            worker_failure: FailureDetail = worker_raw.get("failure") or FailureDetail(
                code="worker_execution_failed",
                message=f"Worker process terminated with status {finished_attempt.process_status.value}",
                retryable=True,
            )
            target_task_status = (
                TaskStatus.CANCELLED
                if finished_attempt.process_status == ProcessStatus.CANCELLED
                else TaskStatus.FAILED
            )
            result = TaskResult(
                result_id=result_id,
                attempt_id=attempt_id,
                run_id=run_id,
                base_sha=effective_base,
                process_status=finished_attempt.process_status,
                exit_code=finished_attempt.exit_code,
                task_status=target_task_status,
                summary=f"Worker execution failed ({worker_failure.code})",
                simulated=False,
                artifacts=tuple(worker_artifacts),
                failures=(worker_failure,),
            )
        else:
            # Worker exited 0 -> validate scope and capture patch
            try:
                diff_art = git_ws.capture_and_commit_patch(
                    ws_record,
                    commit_message=f"feat({task_id}): {task_spec.objective[:72]}",
                    allowed_paths=task_spec.allowed_paths,
                    forbidden_paths=forbidden_paths,
                )
            except GitWorkspaceError as git_err:
                ws_record.status = "preserved"
                await git_ws.save_workspace_record(ws_record)
                result = TaskResult(
                    result_id=result_id,
                    attempt_id=attempt_id,
                    run_id=run_id,
                    base_sha=effective_base,
                    process_status=finished_attempt.process_status,
                    exit_code=finished_attempt.exit_code,
                    task_status=TaskStatus.FAILED,
                    summary=f"Scope validation failed: {git_err.failure.message}",
                    simulated=False,
                    artifacts=tuple(worker_artifacts),
                    failures=(git_err.failure,),
                )
            else:
                if not diff_art.has_changes or diff_art.patch_commit_sha is None or diff_art.artifact is None:
                    ws_record.status = "preserved"
                    await git_ws.save_workspace_record(ws_record)
                    result = TaskResult(
                        result_id=result_id,
                        attempt_id=attempt_id,
                        run_id=run_id,
                        base_sha=effective_base,
                        process_status=finished_attempt.process_status,
                        exit_code=finished_attempt.exit_code,
                        task_status=TaskStatus.FAILED,
                        summary="Worker exited with code 0 but produced no file modifications",
                        simulated=False,
                        artifacts=tuple(worker_artifacts),
                        failures=(
                            FailureDetail(
                                code="empty_patch",
                                message="Coding task requires attributable file changes; none were produced",
                                retryable=True,
                            ),
                        ),
                    )
                elif secret_bundle is not None and diff_art.patch_path is not None and secret_bundle.contains_secret_in_text(diff_art.patch_path.read_text(encoding="utf-8", errors="replace")):

                    ws_record.status = "preserved"
                    await git_ws.save_workspace_record(ws_record)
                    result = TaskResult(
                        result_id=result_id,
                        attempt_id=attempt_id,
                        run_id=run_id,
                        base_sha=effective_base,
                        process_status=finished_attempt.process_status,
                        exit_code=finished_attempt.exit_code,
                        task_status=TaskStatus.FAILED,
                        summary="Resolved secret literal detected in worktree patch",
                        simulated=False,
                        artifacts=tuple(worker_artifacts),
                        failures=(
                            FailureDetail(
                                code="secret_in_patch",
                                message="Resolved secret literal detected in worktree patch",
                                retryable=False,
                            ),
                        ),
                    )
                else:
                    # Run acceptance checks against the committed patch SHA
                    await self.store.record_event_atomic(
                        run_id=run_id,
                        event_type="check.started",
                        payload={
                            "tested_sha": diff_art.patch_commit_sha,
                            "check_ids": [c.check_id for c in task_spec.acceptance_criteria],
                        },
                        correlation_id=correlation_id,
                        task_id=task_id,
                        attempt_id=attempt_id,
                    )
                    check_results, check_artifacts = await chk_runner.run_checks(
                        run_id=run_id,
                        attempt_id=attempt_id,
                        workspace_path=ws_record.canonical_path,
                        tested_sha=diff_art.patch_commit_sha,
                        checks=task_spec.acceptance_criteria,
                        scope_prefix=attempt_id,
                        timeout_seconds=float(task_spec.timeout_seconds),
                        allowed_env=allowed_env,
                    )
                    await self.store.record_event_atomic(
                        run_id=run_id,
                        event_type="check.finished",
                        payload={
                            "tested_sha": diff_art.patch_commit_sha,
                            "all_passed": all(c.exit_code == 0 for c in check_results),
                            "checks": [
                                {"check_id": c.check_id, "exit_code": c.exit_code}
                                for c in check_results
                            ],
                        },
                        correlation_id=correlation_id,
                        task_id=task_id,
                        attempt_id=attempt_id,
                    )

                    all_artifacts = (*worker_artifacts, diff_art.artifact, *check_artifacts)
                    failed_checks = [c for c in check_results if c.exit_code != 0]

                    if failed_checks:
                        ws_record.status = "preserved"
                        await git_ws.save_workspace_record(ws_record)
                        failed_ids = ", ".join(c.check_id for c in failed_checks)
                        diagnostic = '\n'.join(
                            f"{c['check_id']}: exit {c['exit_code']}\n{c['output']}"
                            for c in chk_runner.diagnostics(run_id, attempt_id, failed_checks))
                        result = TaskResult(
                            result_id=result_id,
                            attempt_id=attempt_id,
                            run_id=run_id,
                            base_sha=effective_base,
                            process_status=finished_attempt.process_status,
                            exit_code=finished_attempt.exit_code,
                            task_status=TaskStatus.FAILED,
                            summary=f"Acceptance checks failed: {failed_ids}\n{diagnostic}"[:8000],
                            simulated=False,
                            patch_commit_sha=diff_art.patch_commit_sha,
                            patch_artifact_id=diff_art.artifact.artifact_id,
                            changed_files=diff_art.changed_files,
                            checks_executed=check_results,
                            artifacts=all_artifacts,
                            failures=(
                                FailureDetail(
                                    code="acceptance_check_failed",
                                    message=f"Required acceptance checks failed: {failed_ids}",
                                    retryable=True,
                                ),
                            ),
                        )
                    else:
                        result = TaskResult(
                            result_id=result_id,
                            attempt_id=attempt_id,
                            run_id=run_id,
                            base_sha=effective_base,
                            process_status=finished_attempt.process_status,
                            exit_code=finished_attempt.exit_code,
                            task_status=TaskStatus.READY_FOR_REVIEW,
                            summary=f"Task '{task_id}' produced verified patch {diff_art.patch_commit_sha[:8]} and passed all checks",
                            simulated=False,
                            patch_commit_sha=diff_art.patch_commit_sha,
                            patch_artifact_id=diff_art.artifact.artifact_id,
                            changed_files=diff_art.changed_files,
                            checks_executed=check_results,
                            artifacts=all_artifacts,
                            failures=(),
                        )

        await self.store.save_task_result_atomic(
            task_spec=task_spec,
            attempt=finished_attempt,
            result=result,
            correlation_id=correlation_id,
        )
        metrics = MetricsService(self.store)
        await metrics.record_local_timing(run_id, attempt_id)
        # The CLI transport currently has no certified structured usage data.
        await metrics.record_usage(run_id, attempt_id, source="worker:not_reported",
            observed_at=datetime.now(timezone.utc))
        await self._reconcile_run_status_after_task(run_id, correlation_id=correlation_id)
        await self.budget_governor.check(run_id, correlation_id=correlation_id)

        return TaskExecutionOutcome(
            run_id=run_id,
            task_id=task_id,
            attempt=finished_attempt,
            workspace=ws_record,
            result=result,
            worker_raw=worker_raw,
        )

    @staticmethod
    def _compute_transitively_blocked_tasks(
        tasks: Sequence[Mapping[str, Any]],
        unrecoverable_ids: set[str],
    ) -> set[str]:
        blocked: set[str] = set()
        if not unrecoverable_ids:
            return blocked
        changed = True
        while changed:
            changed = False
            for t in tasks:
                tid = str(t["id"])
                if tid in blocked or tid in unrecoverable_ids:
                    continue
                t_spec: TaskSpec = t["spec"]
                if any(dep in unrecoverable_ids or dep in blocked for dep in t_spec.dependencies):
                    blocked.add(tid)
                    changed = True
        return blocked

    async def _reconcile_run_status_after_task(
        self,
        run_id: str,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        current_run_status = RunStatus(run_rec["status"])
        if current_run_status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
            return run_rec

        run_spec: RunSpec = run_rec["spec"]
        max_attempts = int(run_spec.budget_policy.max_attempts)
        tasks = await self.store.list_tasks(run_id)
        statuses = {TaskStatus(t["status"]) for t in tasks}

        if statuses and statuses.issubset({TaskStatus.READY_FOR_REVIEW, TaskStatus.ACCEPTED}):
            if current_run_status == RunStatus.RUNNING:
                try:
                    return await self.store.update_run_status_atomic(
                        run_id=run_id,
                        new_status=RunStatus.REVIEWING,
                        expected_revision=int(run_rec["revision"]),
                        event_type="run.waiting",
                        event_payload={"reason": "ready_for_review"},
                        correlation_id=correlation_id,
                    )
                except OptimisticLockError:
                    # A sibling may have reconciled the same canonical results.
                    refreshed = await self.store.get_run(run_id)
                    if refreshed is not None and refreshed["status"] in {
                        RunStatus.REVIEWING.value, RunStatus.FAILED.value, RunStatus.CANCELLED.value
                    }:
                        return refreshed
                    raise

        exhausted_failed_ids: set[str] = set()
        unrecoverable_ids: set[str] = set()
        for t in tasks:
            tid = str(t["id"])
            st = TaskStatus(t["status"])
            if st in {TaskStatus.REJECTED, TaskStatus.CANCELLED}:
                unrecoverable_ids.add(tid)
            elif st == TaskStatus.FAILED:
                atts = await self.store.list_attempts(tid)
                if len(atts) >= max_attempts:
                    exhausted_failed_ids.add(tid)
                    unrecoverable_ids.add(tid)

        if exhausted_failed_ids:
            blocked_by_unrecoverable = self._compute_transitively_blocked_tasks(tasks, unrecoverable_ids)
            all_finished_or_blocked = all(
                TaskStatus(t["status"]) in {
                    TaskStatus.READY_FOR_REVIEW,
                    TaskStatus.ACCEPTED,
                    TaskStatus.REJECTED,
                    TaskStatus.CANCELLED,
                }
                or str(t["id"]) in exhausted_failed_ids
                or (
                    TaskStatus(t["status"]) in {TaskStatus.PENDING, TaskStatus.BLOCKED}
                    and str(t["id"]) in blocked_by_unrecoverable
                )
                for t in tasks
            )
            if all_finished_or_blocked:
                try:
                    return await self.store.update_run_status_atomic(
                        run_id=run_id,
                        new_status=RunStatus.FAILED,
                        expected_revision=int(run_rec["revision"]),
                        event_type="run.finished",
                        event_payload={
                            "reason": "task_failed_max_attempts_exhausted",
                            "failed_tasks": sorted(exhausted_failed_ids),
                        },
                        correlation_id=correlation_id,
                    )
                except OptimisticLockError:
                    refreshed = await self.store.get_run(run_id)
                    if refreshed is not None and refreshed["status"] in {
                        RunStatus.FAILED.value, RunStatus.CANCELLED.value, RunStatus.SUCCEEDED.value
                    }:
                        return refreshed
                    raise

        return run_rec

    async def finalize_run_if_terminal(
        self,
        run_id: str,
        *,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Finalize run status to FAILED when all non-blocked tasks finished and at least one task failed."""
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        current_run_status = RunStatus(run_rec["status"])
        if current_run_status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
            return run_rec

        tasks = await self.store.list_tasks(run_id)
        if not tasks:
            return run_rec

        failed_ids = {
            str(t["id"])
            for t in tasks
            if TaskStatus(t["status"]) in {TaskStatus.FAILED, TaskStatus.REJECTED}
        }
        unrecoverable_ids = failed_ids | {
            str(t["id"]) for t in tasks if TaskStatus(t["status"]) == TaskStatus.CANCELLED
        }
        blocked_ids = self._compute_transitively_blocked_tasks(tasks, unrecoverable_ids)

        if failed_ids:
            all_settled = all(
                TaskStatus(t["status"]) in {
                    TaskStatus.READY_FOR_REVIEW,
                    TaskStatus.ACCEPTED,
                    TaskStatus.FAILED,
                    TaskStatus.REJECTED,
                    TaskStatus.CANCELLED,
                }
                or (
                    TaskStatus(t["status"]) in {TaskStatus.PENDING, TaskStatus.BLOCKED}
                    and str(t["id"]) in blocked_ids
                )
                for t in tasks
            )
            if all_settled:
                for t in tasks:
                    tid = str(t["id"])
                    if TaskStatus(t["status"]) == TaskStatus.PENDING and tid in blocked_ids:
                        with suppress(OptimisticLockError):
                            await self.store.update_task_status_atomic(
                                task_id=tid,
                                new_status=TaskStatus.BLOCKED,
                                expected_revision=int(t["revision"]),
                                event_type="task.failed",
                                event_payload={"reason": "dependency_failed"},
                                correlation_id=correlation_id,
                            )
                refreshed = await self.store.get_run(run_id)
                assert refreshed is not None
                if RunStatus(refreshed["status"]) not in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
                    return await self.store.update_run_status_atomic(
                        run_id=run_id,
                        new_status=RunStatus.FAILED,
                        expected_revision=int(refreshed["revision"]),
                        event_type="run.finished",
                        event_payload={"reason": "tasks_failed", "failed_tasks": sorted(failed_ids)},
                        correlation_id=correlation_id,
                    )
                return refreshed

        return await self._reconcile_run_status_after_task(run_id, correlation_id=correlation_id)

    async def execute_run(
        self,
        run_id: str,
        *,
        dry_run: bool = False,
        custom_command: Optional[Sequence[str]] = None,
        provider: str = "local_cli",
        model: str = "default",
        extra_args: Sequence[str] = (),
        forbidden_paths: Sequence[str] = (),
        allowed_env: Optional[Mapping[str, str]] = None,
        auto_retry: bool = False,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute runnable tasks in topological order and finalize run status (DAY-10)."""
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        run_spec: RunSpec = run_rec["spec"]
        max_attempts = int(run_spec.budget_policy.max_attempts)

        remaining_specs: List[TaskSpec] = list(run_spec.tasks)
        progressed = True
        while remaining_specs and progressed:
            progressed = False
            task_rows = {str(t["id"]): t for t in await self.store.list_tasks(run_id)}
            for t_spec in list(remaining_specs):
                t_row = task_rows.get(t_spec.task_id)
                if t_row is None:
                    remaining_specs.remove(t_spec)
                    continue
                cur_st = TaskStatus(t_row["status"])
                if cur_st in {
                    TaskStatus.READY_FOR_REVIEW,
                    TaskStatus.ACCEPTED,
                    TaskStatus.REJECTED,
                    TaskStatus.CANCELLED,
                }:
                    remaining_specs.remove(t_spec)
                    progressed = True
                    continue

                dep_statuses = [
                    TaskStatus(task_rows[dep]["status"])
                    for dep in t_spec.dependencies
                    if dep in task_rows
                ]
                if any(ds in {TaskStatus.FAILED, TaskStatus.REJECTED, TaskStatus.CANCELLED, TaskStatus.BLOCKED} for ds in dep_statuses):
                    if cur_st == TaskStatus.PENDING:
                        await self.store.update_task_status_atomic(
                            task_id=t_spec.task_id,
                            new_status=TaskStatus.BLOCKED,
                            expected_revision=int(t_row["revision"]),
                            event_type="task.failed",
                            event_payload={"reason": "dependency_failed"},
                            correlation_id=correlation_id,
                        )
                    remaining_specs.remove(t_spec)
                    progressed = True
                    continue

                if any(ds != TaskStatus.ACCEPTED for ds in dep_statuses):
                    continue

                attempts_so_far = await self.store.list_attempts(t_spec.task_id)
                while len(attempts_so_far) < max_attempts:
                    outcome = await self.execute_task_attempt(
                        run_id=run_id,
                        task_id=t_spec.task_id,
                        provider=provider,
                        model=model,
                        dry_run=dry_run,
                        custom_command=custom_command,
                        extra_args=extra_args,
                        forbidden_paths=forbidden_paths,
                        allowed_env=allowed_env,
                        allow_retry_from_terminal=len(attempts_so_far) > 0,
                        correlation_id=correlation_id,
                    )
                    attempts_so_far = await self.store.list_attempts(t_spec.task_id)
                    if outcome.result.task_status != TaskStatus.FAILED:
                        break
                    if not auto_retry or not any(f.retryable for f in outcome.result.failures):
                        break
                remaining_specs.remove(t_spec)
                progressed = True

        return await self.finalize_run_if_terminal(run_id, correlation_id=correlation_id)

    async def review_task_result(
        self,
        run_id: str,
        result_id: str,
        *,
        actor: str,
        decision: str,
        reason: str,
        expected_revision: int,
        expected_task_revision: Optional[int] = None,
        correlation_id: Optional[str] = None,
    ) -> TaskResult:
        """Apply an explicit review; delegated agent review is limited to a chat copy."""
        if actor.startswith('agent:'):
            await self._assert_isolated_agent_review(run_id)
        result = await self.store.get_result(result_id)
        if result is None or result.run_id != run_id:
            raise StorageIntegrityError(f"Result '{result_id}' not found in run '{run_id}'")

        attempt = await self.store.get_attempt(result.attempt_id)
        if attempt is None:
            raise StorageIntegrityError(f"Attempt '{result.attempt_id}' not found")

        task_rec = await self.store.get_task(attempt.task_id)
        if task_rec is None:
            raise StorageIntegrityError(f"Task '{attempt.task_id}' not found")

        review_obj = ReviewDecision(
            result_id=result_id,
            actor=actor,
            decision=decision,  # type: ignore[arg-type]
            reason=reason,
            expected_revision=expected_revision,
        )
        reviewed = await self.store.record_review_atomic(
            task_spec=task_rec["spec"],
            attempt=attempt,
            decision=review_obj,
            expected_task_revision=expected_task_revision,
            correlation_id=correlation_id,
        )
        await self._reconcile_run_status_after_task(run_id, correlation_id=correlation_id)
        return reviewed

    async def _assert_isolated_agent_review(self, run_id):
        record = await self.store.get_run(run_id)
        if record is None or record['spec'].integration_policy != 'agent_review_in_isolation':
            raise ContractViolation('review_policy_invalid', 'A revisão de agente não foi autorizada para esta execução.')
        spec = record['spec']
        root = Path(spec.repo_root).resolve()
        if not (root / '.git').is_file():
            raise ContractViolation('review_policy_invalid', 'A revisão automática exige a worktree isolada de uma conversa.')
        async with self.store._connect() as db:
            rows = await (await db.execute('SELECT workspace_path FROM conversations WHERE project_id=? AND workspace_path IS NOT NULL', (spec.project_id,))).fetchall()
        if not any(os.path.normcase(str(Path(r[0]).resolve())) == os.path.normcase(str(root)) for r in rows):
            raise ContractViolation('review_policy_invalid', 'A execução não pertence a uma cópia de conversa registrada.')

    def _fast_forward_target_branch(
        self,
        git_ws: GitWorkspaceService,
        ref_branch: str,
        target_sha: str,
    ) -> str:
        """Safely fast-forward or create ref_branch at target_sha without corrupting dirty checkouts."""
        branch = git_ws._validate_branch_name(ref_branch)
        resolved_target = git_ws.resolve_commit_sha(target_sha, cwd=git_ws.repo_root)
        ref_full = f"refs/heads/{branch}"
        existing_ref = git_ws._run_git(["show-ref", "--verify", ref_full], cwd=git_ws.repo_root)
        old_tip: Optional[str] = None
        if existing_ref.returncode == 0:
            old_tip = git_ws.resolve_commit_sha(ref_full, cwd=git_ws.repo_root)
            if old_tip == resolved_target:
                return branch
            anc = git_ws._run_git(
                ["merge-base", "--is-ancestor", old_tip, resolved_target],
                cwd=git_ws.repo_root,
            )
            if anc.returncode != 0:
                raise ContractViolation(
                    "non_fast_forward",
                    f"Target branch '{branch}' at '{old_tip}' cannot be fast-forwarded to '{resolved_target}'",
                )

        active_branch = git_ws._run_git(["branch", "--show-current"], cwd=git_ws.repo_root).stdout.strip()
        if active_branch == branch:
            snap = git_ws.snapshot_operator_checkout()
            if snap.staged_files or snap.unstaged_files or snap.untracked_files:
                raise ContractViolation(
                    "dirty_checkout",
                    f"Cannot fast-forward active branch '{branch}' while operator checkout has local changes",
                )
            ff = git_ws._run_git(["merge", "--ff-only", resolved_target], cwd=git_ws.repo_root)
            if ff.returncode != 0:
                raise ContractViolation(
                    "non_fast_forward",
                    f"Fast-forward merge onto '{branch}' failed: {ff.stderr.strip()}",
                )
        else:
            upd_args = ["update-ref", ref_full, resolved_target]
            if old_tip is not None:
                upd_args.append(old_tip)
            upd = git_ws._run_git(upd_args, cwd=git_ws.repo_root)
            if upd.returncode != 0:
                raise ContractViolation(
                    "git_operation_failed",
                    f"Failed updating branch ref '{ref_full}': {upd.stderr.strip()}",
                )
        return branch

    async def _load_existing_integration_outcome(
        self,
        run_id: str,
        run_spec: RunSpec,
        target_branch: Optional[str] = None,
    ) -> Optional[IntegrationOutcome]:
        safe_run = _sanitize_token(run_id)
        preferred_id = f"int_{safe_run}"
        async with self.store._connect() as db:
            int_row = await (
                await db.execute(
                    """
                    SELECT id, run_id, workspace_path, expected_base_sha, result_sha, status
                    FROM integrations
                    WHERE run_id = ? AND status = 'integrated'
                    ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END ASC, created_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (run_id, preferred_id),
                )
            ).fetchone()
            if int_row is None:
                return None

            int_id = str(int_row["id"])
            item_rows = await (
                await db.execute(
                    "SELECT result_id FROM integration_items WHERE integration_id = ? ORDER BY position ASC",
                    (int_id,),
                )
            ).fetchall()
            merged_ids = tuple(str(r["result_id"]) for r in item_rows)
            if not merged_ids:
                fallback_ids: List[str] = []
                for t_spec in run_spec.tasks:
                    atts = await self.store.list_attempts(t_spec.task_id)
                    if atts:
                        res = await self.store.get_result_by_attempt(atts[-1].attempt_id)
                        if res is not None:
                            fallback_ids.append(res.result_id)
                merged_ids = tuple(fallback_ids)

            chk_rows = await (
                await db.execute(
                    """
                    SELECT check_id, command_json, cwd, tested_sha, exit_code, duration_seconds,
                           stdout_artifact_id, stderr_artifact_id
                    FROM check_results
                    WHERE integration_id = ?
                    ORDER BY rowid ASC
                    """,
                    (int_id,),
                )
            ).fetchall()

        checks_list: List[CheckResult] = []
        art_ids: set[str] = set()
        for cr in chk_rows:
            if cr["stdout_artifact_id"] and cr["stderr_artifact_id"]:
                art_ids.update((str(cr["stdout_artifact_id"]), str(cr["stderr_artifact_id"])))
                checks_list.append(
                    CheckResult(
                        check_id=str(cr["check_id"]),
                        command=tuple(json.loads(cr["command_json"])),
                        cwd=cr["cwd"],
                        tested_sha=str(cr["tested_sha"]),
                        exit_code=int(cr["exit_code"]),
                        duration_seconds=float(cr["duration_seconds"] or 0.0),
                        stdout_artifact_id=str(cr["stdout_artifact_id"]),
                        stderr_artifact_id=str(cr["stderr_artifact_id"]),
                    )
                )
        all_arts = await self.store.get_artifacts(run_id)
        chk_arts = tuple(a for a in all_arts if a.artifact_id in art_ids)
        branch_name = target_branch or f"integrate/{safe_run}"
        return IntegrationOutcome(
            integration_id=int_id,
            run_id=run_id,
            target_branch=branch_name,
            integration_worktree_path=Path(int_row["workspace_path"]),
            expected_base_sha=str(int_row["expected_base_sha"]),
            result_sha=str(int_row["result_sha"]) if int_row["result_sha"] else None,
            status=IntegrationStatus.INTEGRATED,
            merged_result_ids=merged_ids,
            checks_executed=tuple(checks_list),
            check_artifacts=chk_arts,
            failure=None,
        )

    async def integrate_run(
        self,
        run_id: str,
        *,
        target_branch: Optional[str] = None,
        cleanup_on_success: bool = True,
        update_target_branch: bool = False,
        correlation_id: Optional[str] = None,
    ) -> IntegrationOutcome:
        """
        Integrate all accepted task results for a run in topological/task order into `integrate/<run_id>`,
        re-running all combined acceptance checks on the merged tree before marking the run SUCCEEDED.
        Idempotent when run is already SUCCEEDED (DAY-16).
        """
        await HITLService(self.store).assert_dispatchable(run_id)
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        run_spec: RunSpec = run_rec["spec"]
        git_ws = self._get_git_workspace(run_spec.repo_root)

        if RunStatus(run_rec["status"]) == RunStatus.SUCCEEDED:
            existing_outcome = await self._load_existing_integration_outcome(
                run_id, run_spec, target_branch=target_branch
            )
            if existing_outcome is not None:
                if update_target_branch and existing_outcome.result_sha:
                    ff_branch = self._fast_forward_target_branch(
                        git_ws,
                        target_branch or run_spec.base_branch,
                        existing_outcome.result_sha,
                    )
                    return IntegrationOutcome(
                        integration_id=existing_outcome.integration_id,
                        run_id=existing_outcome.run_id,
                        target_branch=ff_branch,
                        integration_worktree_path=existing_outcome.integration_worktree_path,
                        expected_base_sha=existing_outcome.expected_base_sha,
                        result_sha=existing_outcome.result_sha,
                        status=existing_outcome.status,
                        merged_result_ids=existing_outcome.merged_result_ids,
                        conflicted_files=existing_outcome.conflicted_files,
                        checks_executed=existing_outcome.checks_executed,
                        check_artifacts=existing_outcome.check_artifacts,
                        failure=None,
                    )
                return existing_outcome

        accepted_results: List[TaskResult] = []
        if run_spec.integration_policy == 'agent_review_in_isolation':
            await self._assert_isolated_agent_review(run_id)
        combined_checks: List[CheckSpec] = []
        seen_checks: set[Tuple[str, Tuple[str, ...], Optional[str]]] = set()

        for task_spec in run_spec.tasks:
            attempts = await self.store.list_attempts(task_spec.task_id)
            if not attempts:
                raise ContractViolation(
                    "result_not_accepted",
                    f"Task '{task_spec.task_id}' has no attempts to integrate",
                )
            latest_attempt = attempts[-1]
            latest_result = await self.store.get_result_by_attempt(latest_attempt.attempt_id)
            if latest_result is None:
                raise ContractViolation(
                    "result_not_accepted",
                    f"Task '{task_spec.task_id}' attempt '{latest_attempt.attempt_id}' has no result",
                )
            assert_integrable(task_spec, latest_attempt, latest_result)
            accepted_results.append(latest_result)

            for chk in task_spec.acceptance_criteria:
                key = (chk.check_id, chk.command, chk.cwd)
                if key not in seen_checks:
                    seen_checks.add(key)
                    combined_checks.append(chk)

        await self.store.record_event_atomic(
            run_id=run_id,
            event_type="merge.started",
            payload={
                "base_sha": run_spec.base_sha,
                "result_ids": [r.result_id for r in accepted_results],
            },
            correlation_id=correlation_id,
        )

        chk_runner = self._get_check_runner(run_spec.repo_root)

        async def _combined_check_runner(
            int_wt_path: Path,
            merged_sha: str,
            checks: Sequence[CheckSpec],
        ) -> Tuple[Tuple[CheckResult, ...], Tuple[Artifact, ...]]:
            return await chk_runner.run_checks(
                run_id=run_id,
                attempt_id=None,
                workspace_path=int_wt_path,
                tested_sha=merged_sha,
                checks=checks,
                scope_prefix=f"integrate_{_sanitize_token(run_id)}",
            )

        async with self.store._connect() as db:
            stage_bases = tuple(row[0] for row in await (await db.execute(
                "SELECT DISTINCT result_sha FROM integrations WHERE run_id=? AND status='integrated' AND result_sha IS NOT NULL",
                (run_id,),
            )).fetchall())

        worktree_target_branch = target_branch
        if update_target_branch and target_branch is not None:
            clean_tb = git_ws._validate_branch_name(target_branch)
            if git_ws._run_git(["show-ref", "--verify", f"refs/heads/{clean_tb}"], cwd=git_ws.repo_root).returncode == 0:
                worktree_target_branch = None

        outcome = await git_ws.integrate_results(
            run_id=run_id,
            expected_base_sha=run_spec.base_sha,
            results=accepted_results,
            target_branch=worktree_target_branch,
            post_merge_checks=tuple(combined_checks),
            check_runner=_combined_check_runner,
            verified_base_shas=stage_bases,
        )

        refreshed_run = await self.store.get_run(run_id)
        assert refreshed_run is not None
        run_status = RunStatus(refreshed_run["status"])
        run_rev = int(refreshed_run["revision"])

        if outcome.status == IntegrationStatus.INTEGRATED:
            if update_target_branch and outcome.result_sha:
                ff_branch = self._fast_forward_target_branch(
                    git_ws,
                    target_branch or run_spec.base_branch,
                    outcome.result_sha,
                )
                if target_branch is not None:
                    outcome = IntegrationOutcome(
                        integration_id=outcome.integration_id,
                        run_id=outcome.run_id,
                        target_branch=ff_branch,
                        integration_worktree_path=outcome.integration_worktree_path,
                        expected_base_sha=outcome.expected_base_sha,
                        result_sha=outcome.result_sha,
                        status=outcome.status,
                        merged_result_ids=outcome.merged_result_ids,
                        conflicted_files=outcome.conflicted_files,
                        checks_executed=outcome.checks_executed,
                        check_artifacts=outcome.check_artifacts,
                        failure=outcome.failure,
                        ours_sha=outcome.ours_sha,
                        theirs_sha=outcome.theirs_sha,
                    )

            if run_status == RunStatus.RUNNING:
                refreshed_run = await self.store.update_run_status_atomic(
                    run_id=run_id,
                    new_status=RunStatus.REVIEWING,
                    expected_revision=run_rev,
                    event_type="run.waiting",
                    event_payload={"reason": "integration_verified"},
                    correlation_id=correlation_id,
                )
                run_rev = int(refreshed_run["revision"])

            await self.store.update_run_status_atomic(
                run_id=run_id,
                new_status=RunStatus.SUCCEEDED,
                expected_revision=run_rev,
                event_type="run.finished",
                event_payload={
                    "integration_id": outcome.integration_id,
                    "result_sha": outcome.result_sha,
                    "target_branch": outcome.target_branch,
                },
                correlation_id=correlation_id,
            )
            if cleanup_on_success:
                for res in accepted_results:
                    ws_rec = git_ws._workspaces.get(res.attempt_id)
                    if ws_rec is not None and ws_rec.canonical_path.exists():
                        try:
                            git_ws.cleanup_worktree(
                                ws_rec,
                                force_discard=True,
                                delete_branch=False,
                            )
                            await git_ws.save_workspace_record(ws_rec)
                        except GitWorkspaceError:
                            pass
        else:
            if run_status in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING, RunStatus.REVIEWING}:
                await self.store.update_run_status_atomic(
                    run_id=run_id,
                    new_status=RunStatus.FAILED,
                    expected_revision=run_rev,
                    event_type="run.finished",
                    event_payload={
                        "integration_id": outcome.integration_id,
                        "integration_status": outcome.status.value,
                        "conflicted_files": list(outcome.conflicted_files),
                    },
                    correlation_id=correlation_id,
                )

        return outcome

    async def retry_task(
        self,
        run_id: str,
        task_id: str,
        *,
        prompt: Optional[str] = None,
        provider: str = "local_cli",
        model: str = "default",
        custom_command: Optional[Sequence[str]] = None,
        extra_args: Sequence[str] = (),
        forbidden_paths: Sequence[str] = (),
        allowed_env: Optional[Mapping[str, str]] = None,
        correlation_id: Optional[str] = None,
    ) -> TaskExecutionOutcome:
        """Create a new attempt (ordinal + 1) in a fresh isolated worktree for a failed/rejected/blocked task."""
        return await self.execute_task_attempt(
            run_id=run_id,
            task_id=task_id,
            prompt=prompt,
            provider=provider,
            model=model,
            dry_run=False,
            custom_command=custom_command,
            extra_args=extra_args,
            forbidden_paths=forbidden_paths,
            allowed_env=allowed_env,
            allow_retry_from_terminal=True,
            correlation_id=correlation_id,
        )

    async def cancel_run(
        self,
        run_id: str,
        *,
        reason: str = "operator_cancelled",
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cancel all active attempts and tasks in a run, preserving worktree evidence."""
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")

        current_run_status = RunStatus(run_rec["status"])
        if current_run_status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
            raise ContractViolation(
                "invalid_run_state",
                f"Cannot cancel run '{run_id}' already in terminal status '{current_run_status.value}'",
            )

        tasks = await self.store.list_tasks(run_id)
        cancelled_attempts: List[str] = []

        for t in tasks:
            tid = t["id"]
            attempts = await self.store.list_attempts(tid)
            for att in attempts:
                if att.process_status in {ProcessStatus.QUEUED, ProcessStatus.RUNNING}:
                    await self.worker_runner.cancel(att.attempt_id, reason=reason)
                    cancelled_attempts.append(att.attempt_id)

        await self.store.reconcile_interrupted_attempts(run_id=run_id, reason=reason)

        # Transition any non-terminal tasks to CANCELLED
        tasks_after = await self.store.list_tasks(run_id)
        for t in tasks_after:
            t_status = TaskStatus(t["status"])
            if t_status in {
                TaskStatus.PENDING,
                TaskStatus.RUNNING,
                TaskStatus.NEEDS_CONTEXT,
                TaskStatus.BLOCKED,
                TaskStatus.READY_FOR_REVIEW,
            }:
                await self.store.update_task_status_atomic(
                    task_id=t["id"],
                    new_status=TaskStatus.CANCELLED,
                    expected_revision=int(t["revision"]),
                    event_type="task.cancelled",
                    event_payload={"reason": reason},
                    correlation_id=correlation_id,
                )

        latest_run = await self.store.get_run(run_id)
        assert latest_run is not None
        updated_run = await self.store.update_run_status_atomic(
            run_id=run_id,
            new_status=RunStatus.CANCELLED,
            expected_revision=int(latest_run["revision"]),
            event_type="run.cancelled",
            event_payload={
                "reason": reason,
                "cancelled_attempts": cancelled_attempts,
            },
            correlation_id=correlation_id,
        )
        return updated_run

    async def cancel_task(
        self,
        run_id: str,
        task_id: str,
        *,
        reason: str = "operator_cancelled",
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cancel a single task within a run without terminating sibling tasks."""
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")

        task_rec = await self.store.get_task(task_id)
        if task_rec is None or task_rec["run_id"] != run_id:
            raise StorageIntegrityError(f"Task '{task_id}' not found in run '{run_id}'")

        t_status = TaskStatus(task_rec["status"])
        if t_status in {TaskStatus.ACCEPTED, TaskStatus.REJECTED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
            raise ContractViolation(
                "invalid_task_state",
                f"Cannot cancel task '{task_id}' already in terminal status '{t_status.value}'",
            )

        cancelled_attempts: List[str] = []
        attempts = await self.store.list_attempts(task_id)
        for att in attempts:
            if att.process_status in {ProcessStatus.QUEUED, ProcessStatus.RUNNING}:
                await self.worker_runner.cancel(att.attempt_id, reason=reason)
                cancelled_attempts.append(att.attempt_id)
                updated_att = TaskAttempt(
                    attempt_id=att.attempt_id,
                    task_id=att.task_id,
                    run_id=att.run_id,
                    ordinal=att.ordinal,
                    executor_id=att.executor_id,
                    provider=att.provider,
                    model=att.model,
                    base_sha=att.base_sha,
                    workspace_path=att.workspace_path,
                    provider_session=att.provider_session,
                    process_status=ProcessStatus.CANCELLED,
                    exit_code=att.exit_code,
                    started_at=att.started_at,
                    finished_at=datetime.now(timezone.utc),
                    exit_reason=reason,
                )
                await self.store.save_attempt_atomic(
                    updated_att,
                    event_type="attempt.finished",
                    event_payload={"cancelled": True, "reason": reason},
                    correlation_id=correlation_id,
                )

        refreshed_task = await self.store.get_task(task_id)
        assert refreshed_task is not None
        updated_task = await self.store.update_task_status_atomic(
            task_id=task_id,
            new_status=TaskStatus.CANCELLED,
            expected_revision=int(refreshed_task["revision"]),
            event_type="task.cancelled",
            event_payload={"reason": reason, "cancelled_attempts": cancelled_attempts},
            correlation_id=correlation_id,
        )
        return updated_task

    async def list_runs(
        self,
        *,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        page: int = 1,
        size: int = 20,
    ) -> Dict[str, Any]:
        """Return paginated run summaries."""
        await self.store.initialize()
        page_num = max(int(page), 1)
        page_size = max(min(int(size), 100), 1)
        offset = (page_num - 1) * page_size

        where_clauses: List[str] = []
        params: List[Any] = []
        if project_id:
            where_clauses.append("project_id = ?")
            params.append(project_id)
        if status:
            where_clauses.append("status = ?")
            params.append(status)

        where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        async with self.store._connect() as db:
            cnt_cur = await db.execute(f"SELECT COUNT(*) AS cnt FROM runs{where_sql}", tuple(params))
            cnt_row = await cnt_cur.fetchone()
            total = int(cnt_row["cnt"]) if cnt_row else 0

            cur = await db.execute(
                f"SELECT id, project_id, spec_json, base_sha, status, revision, created_at, updated_at "
                f"FROM runs{where_sql} ORDER BY created_at DESC, id ASC LIMIT ? OFFSET ?",
                tuple([*params, page_size, offset]),
            )
            rows = await cur.fetchall()

        items: List[Dict[str, Any]] = []
        for r in rows:
            spec = RunSpec.model_validate_json(r["spec_json"])
            items.append(
                {
                    "id": r["id"],
                    "run_id": r["id"],
                    "project_id": r["project_id"],
                    "objective": spec.objective,
                    "mode": spec.orchestration_mode,
                    "status": r["status"],
                    "revision": int(r["revision"]),
                    "base_sha": r["base_sha"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )
        pages = max((total + page_size - 1) // page_size, 1)
        return {
            "items": items,
            "total": total,
            "page": page_num,
            "size": page_size,
            "pages": pages,
        }

    async def list_run_tasks(self, run_id: str) -> List[Dict[str, Any]]:
        """List all tasks of a run with their attempts and latest results."""
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")
        tasks = await self.store.list_tasks(run_id)
        out: List[Dict[str, Any]] = []
        for t in tasks:
            tid = t["id"]
            attempts = await self.store.list_attempts(tid)
            attempt_dicts: List[Dict[str, Any]] = []
            for att in attempts:
                res = await self.store.get_result_by_attempt(att.attempt_id)
                res_dict: Optional[Dict[str, Any]] = None
                if res is not None:
                    outcome_str = (
                        "success"
                        if res.task_status in {TaskStatus.READY_FOR_REVIEW, TaskStatus.ACCEPTED}
                        else ("partial" if res.task_status == TaskStatus.NEEDS_CONTEXT else "failure")
                    )
                    res_dict = {
                        "id": res.result_id,
                        "result_id": res.result_id,
                        "attempt_id": res.attempt_id,
                        "exit_code": res.exit_code,
                        "simulated": res.simulated,
                        "outcome": outcome_str,
                        "task_status": res.task_status.value,
                        "revision": res.revision,
                        "summary": res.summary,
                        "patch_commit_sha": res.patch_commit_sha,
                        "patch_artifact_id": res.patch_artifact_id,
                        "changed_files": list(res.changed_files),
                        "checks": [c.model_dump(mode="json") for c in res.checks_executed],
                        "failures": [f.model_dump(mode="json") for f in res.failures],
                        "review": res.review.model_dump(mode="json") if res.review else None,
                    }
                attempt_dicts.append(
                    {
                        "id": att.attempt_id,
                        "attempt_id": att.attempt_id,
                        "task_id": att.task_id,
                        "ordinal": att.ordinal,
                        "executor_id": att.executor_id,
                        "provider": att.provider,
                        "model": att.model,
                        "provider_model_json": json.dumps({"model": att.model, "provider": att.provider}, sort_keys=True),
                        "provider_session": att.provider_session,
                        "process_status": att.process_status.value,
                        "exit_code": att.exit_code,
                        "started_at": att.started_at.isoformat() if att.started_at else None,
                        "finished_at": att.finished_at.isoformat() if att.finished_at else None,
                        "result": res_dict,
                    }
                )
            t_spec: TaskSpec = t["spec"]
            out.append(
                {
                    "id": tid,
                    "task_id": tid,
                    "run_id": run_id,
                    "spec": t_spec.model_dump(mode="json"),
                    "status": t["status"],
                    "revision": int(t["revision"]),
                    "dependencies": list(t.get("dependencies", ())),
                    "current_attempt": attempt_dicts[-1] if attempt_dicts else None,
                    "attempts": attempt_dicts,
                    "created_at": t["created_at"],
                    "updated_at": t["updated_at"],
                }
            )
        return out

    async def get_run_detail(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve complete RunDetailResponse snapshot for a run."""
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            return None
        spec: RunSpec = run_rec["spec"]
        tasks = await self.list_run_tasks(run_id)
        b_status = await self.budget_governor.get_status(run_id)

        return {
            "id": run_id,
            "run_id": run_id,
            "project_id": run_rec["project_id"],
            "objective": spec.objective,
            "mode": spec.orchestration_mode,
            "status": run_rec["status"],
            "revision": int(run_rec["revision"]),
            "base_sha": run_rec["base_sha"],
            "spec": spec.model_dump(mode="json"),
            "tasks": tasks,
            "budget": {
                "max_usd": b_status.max_usd,
                "max_tokens_in": b_status.max_tokens_in,
                "max_tokens_out": b_status.max_tokens_out,
                "max_wall_seconds": b_status.max_wall_seconds,
                "alert_threshold_pct": b_status.alert_threshold_pct,
                "current_usd": b_status.current_usd,
                "current_tokens_in": b_status.current_tokens_in,
                "current_tokens_out": b_status.current_tokens_out,
                "status": b_status.status,
            },
            "created_at": run_rec["created_at"],
            "updated_at": run_rec["updated_at"],
        }

    async def discard_run_runtime(
        self,
        run_id: str,
        *,
        force: bool = False,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Explicitly discard temporary worktrees for a run only after verifying artifact retention (RF15 / RT11).
        Never deletes persisted SQLite records or retained evidence artifacts.
        """
        run_rec = await self.store.get_run(run_id)
        if run_rec is None:
            raise StorageIntegrityError(f"Run '{run_id}' does not exist")

        r_status = RunStatus(run_rec["status"])
        if r_status not in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED} and not force:
            raise ContractViolation(
                "invalid_run_state",
                f"Cannot discard runtime for active run '{run_id}' in status '{r_status.value}'",
            )

        run_spec: RunSpec = run_rec["spec"]
        git_ws = self._get_git_workspace(run_spec.repo_root)

        # Verify integrity of all persisted artifacts before allowing runtime cleanup
        artifacts = await self.store.get_artifacts(run_id)
        verified_artifacts: List[str] = []
        for art in artifacts:
            art_path = git_ws.repo_root / art.relative_path
            if art_path.exists():
                actual_sha = hashlib.sha256(art_path.read_bytes()).hexdigest()
                if actual_sha != art.sha256:
                    raise ContractViolation(
                        "artifact_tampered",
                        f"Retained artifact '{art.artifact_id}' at '{art.relative_path}' failed SHA-256 verification",
                    )
                verified_artifacts.append(art.artifact_id)

        cleaned_worktrees: List[str] = []
        preserved_worktrees: List[str] = []
        candidate_records: Dict[str, WorkspaceRecord] = {}
        persisted_attempt_ids: set[str] = set()

        async with self.store._connect() as db:
            ws_rows = await (
                await db.execute(
                    """
                    SELECT w.id, w.attempt_id, w.canonical_path, w.base_sha, w.branch, w.status,
                           a.task_id
                    FROM workspaces w
                    JOIN attempts a ON a.id = w.attempt_id
                    LEFT JOIN tasks t ON t.id = a.task_id
                    WHERE COALESCE(a.run_id, t.run_id) = ?
                    ORDER BY a.ordinal ASC, w.id ASC
                    """,
                    (run_id,),
                )
            ).fetchall()
            for row in ws_rows:
                att_id = str(row["attempt_id"])
                persisted_attempt_ids.add(att_id)
                candidate_records[att_id] = WorkspaceRecord(
                    workspace_id=str(row["id"]),
                    attempt_id=att_id,
                    run_id=run_id,
                    task_id=str(row["task_id"]),
                    canonical_path=Path(row["canonical_path"]),
                    base_sha=str(row["base_sha"]),
                    branch=str(row["branch"]),
                    status=row["status"],
                )

        tasks = await self.store.list_tasks(run_id)
        for t in tasks:
            attempts = await self.store.list_attempts(t["id"])
            for att in attempts:
                persisted_attempt_ids.add(att.attempt_id)
                mem_rec = git_ws._workspaces.get(att.attempt_id)
                if mem_rec is not None and att.attempt_id not in candidate_records:
                    candidate_records[att.attempt_id] = mem_rec

        for att_id, mem_rec in list(git_ws._workspaces.items()):
            if mem_rec.run_id == run_id and att_id not in candidate_records:
                candidate_records[att_id] = mem_rec

        for att_id, ws_rec in candidate_records.items():
            git_ws._workspaces[att_id] = ws_rec
            if ws_rec.canonical_path.exists():
                try:
                    git_ws.cleanup_worktree(ws_rec, force_discard=force, delete_branch=False)
                    if att_id in persisted_attempt_ids:
                        await git_ws.save_workspace_record(ws_rec)
                    cleaned_worktrees.append(att_id)
                except GitWorkspaceError:
                    if att_id in persisted_attempt_ids:
                        await git_ws.save_workspace_record(ws_rec)
                    preserved_worktrees.append(att_id)
            elif ws_rec.status != "cleaned" and att_id in persisted_attempt_ids:
                ws_rec.status = "cleaned"
                await git_ws.save_workspace_record(ws_rec)

        return {
            "run_id": run_id,
            "status": "discarded",
            "retained_artifacts_count": len(artifacts),
            "verified_artifacts": verified_artifacts,
            "cleaned_worktrees": cleaned_worktrees,
            "preserved_worktrees": preserved_worktrees,
        }


__all__ = [
    "CheckRunner",
    "RunService",
    "TaskExecutionOutcome",
]
