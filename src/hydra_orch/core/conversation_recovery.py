"""Inspect and restore a failed worker's patch within its owning conversation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from hydra_orch.core.folder_workspace import has_link_on_rel_path, validate_sync_rel_path
from hydra_orch.core.git_workspace import GitWorkspaceError, GitWorkspaceService, is_link_or_junction, win_long_path
from hydra_orch.core.redaction import redact_text
from hydra_orch.model import ContractViolation, ProcessStatus


async def preserved_attempts(store, conversation_id, turn_id):
    async with store._connect() as db:
        row = await (await db.execute(
            """SELECT t.coordination_json, c.workspace_path, c.project_id
               FROM conversation_turns t JOIN conversations c ON c.id=t.conversation_id
               WHERE t.id=? AND t.conversation_id=? AND t.state IN ('failed','cancelled')""",
            (turn_id, conversation_id),
        )).fetchone()
    run_id = json.loads(row['coordination_json']).get('run_id') if row else None
    if not run_id or not row['workspace_path']:
        return []
    run = await store.get_run(run_id)
    if not run or run['spec'].project_id != row['project_id']:
        return []
    cwd = Path(row['workspace_path'])
    if is_link_or_junction(cwd) or cwd.resolve() != Path(run['spec'].repo_root).resolve():
        return []
    candidates = []
    for task in run['spec'].tasks:
        attempts = await store.list_attempts(task.task_id)
        if not attempts:
            continue
        attempt = attempts[-1]
        if attempt.run_id == run_id and attempt.workspace_path and attempt.process_status not in {
            ProcessStatus.QUEUED, ProcessStatus.RUNNING,
        }:
            candidates.append((cwd, task, attempt))
    return candidates


def inspect_attempt(runtime_dir, turn_id, candidate, *, path=None, target=None):
    cwd, task, attempt = candidate
    root = runtime_dir / 'c' / hashlib.sha256(turn_id.encode()).hexdigest()[:10]
    source = Path(attempt.workspace_path)
    if not source.is_dir() or is_link_or_junction(source) or not source.resolve().is_relative_to(root.resolve() / 'worktree'):
        return None
    ws = GitWorkspaceService(repo_root=cwd, runtime_dir=root)
    from hydra_orch.core.conversation_coordinator import FORBIDDEN, source_path
    try:
        scope = ws.validate_worktree_scope(source, attempt.base_sha, task.allowed_paths, FORBIDDEN)
    except GitWorkspaceError:
        return None
    if not scope.valid or not scope.changed_files:
        return None
    files = list(scope.changed_files)
    sizes = []
    if len(files) > 250:
        return None
    for name in files:
        try:
            rel = validate_sync_rel_path(source_path(name))
        except (ValueError, ContractViolation):
            return None
        if has_link_on_rel_path(source, rel) or (target and has_link_on_rel_path(target, rel)):
            return None
        obj = ws._run_git(['ls-tree', attempt.base_sha, '--', f':(literal){name}'], cwd=source).stdout
        if obj and not obj.startswith(('100644 ', '100755 ')):
            return None
        file = win_long_path(source / rel)
        if file.exists() and not file.is_file():
            return None
        if file.is_file():
            sizes.append(file.stat().st_size)
    if sum(sizes) > 32 * 1024 * 1024:
        return None
    if path is not None and path not in files:
        raise ContractViolation('resource_not_found', 'O arquivo não pertence à tentativa preservada.')
    record = {'attempt_id': attempt.attempt_id, 'title': task.objective.splitlines()[0],
              'state': attempt.process_status.value, 'files': files}
    if path is None and target is None:
        return record
    paths = files if path is None else [path]
    patch = workspace_patch(ws, source, attempt.base_sha, paths)
    if path is not None:
        return {**record, 'path': path, 'diff': redact_text(patch.decode('utf-8', errors='replace'))[:100_000]}
    if target is not None and patch and target.resolve() == cwd.resolve():
        apply_copy_patch(ws, target, patch)
        return record
    return None


def workspace_patch(ws, source: Path, base_sha: str, paths: list[str]) -> bytes:
    """Build a Git patch without staging changes in either workspace."""
    if not paths:
        return b''
    tracked = ws._run_git_bytes(
        ['diff', '--binary', '--no-ext-diff', '--no-textconv', '--no-renames', base_sha, '--',
         *(f':(literal){name}' for name in paths)], cwd=source, check=True,
    ).stdout
    new = ws._run_git_bytes(['ls-files', '--others', '--exclude-standard', '-z'], cwd=source, check=True).stdout
    untracked = {name.decode('utf-8', errors='replace') for name in new.split(b'\0') if name}
    patches = [tracked]
    for name in paths:
        if name not in untracked:
            continue
        patch = ws._run_git_bytes(
            ['diff', '--no-index', '--binary', '--no-ext-diff', '--no-textconv', '--', os.devnull, name], cwd=source,
        )
        if patch.returncode != 1:
            raise ContractViolation('recovery_unavailable', 'Não foi possível preparar os arquivos preservados.')
        patches.append(patch.stdout)
    return b''.join(patches)


def apply_copy_patch(ws, target: Path, patch: bytes, *, reverse=False) -> None:
    mode = ['--reverse'] if reverse else []
    if not patch:
        return
    args = ['apply', '--binary', *mode]
    if len(patch) > 32 * 1024 * 1024 or ws._run_git_bytes(
        [*args, '--check', '-'], cwd=target, input_bytes=patch,
    ).returncode:
        raise ContractViolation('recovery_conflict', 'As alterações conflitam com o estado da cópia. Revise os arquivos antes de continuar.')
    if ws._run_git_bytes([*args, '-'], cwd=target, input_bytes=patch).returncode:
        raise ContractViolation('recovery_conflict', 'A cópia mudou durante a operação. Os registros foram preservados.')
