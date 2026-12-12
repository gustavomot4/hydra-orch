"""Read only model and effort from this subprocess's own Codex session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import UUID

from hydra_orch.core.model_selection import known_effort, observed_identity


class CodexTurnMetadata:
    def __init__(self, environment, route):
        self.home = Path(environment.get('CODEX_HOME') or Path.home() / '.codex')
        self.route = route
        self.started = datetime.now(timezone.utc)
        self.thread_id: str | None = None
        self.path: Path | None = None
        self.offset = 0
        self.identity = None

    def set_thread(self, value):
        try:
            identifier = str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            return
        if not self.thread_id:
            self.thread_id = identifier

    def read(self):
        if not self.thread_id:
            return None
        sessions = self.home / 'sessions'
        try:
            if not self.path:
                # Fresh sessions appear shortly after thread.started. A resumed
                # session may be stored under its original calendar date.
                today = self.started.astimezone().date()
                for days in range(3):
                    date = today - timedelta(days=days)
                    search = sessions / date.strftime('%Y/%m/%d')
                    found = next(search.glob(f'rollout-*-{self.thread_id}.jsonl'), None)
                    if found and found.is_file() and found.resolve().is_relative_to(sessions.resolve()):
                        self.path = found
                        break
                if not self.path:
                    return None
            if not self.path.resolve().is_relative_to(sessions.resolve()):
                return None
            size = self.path.stat().st_size
            if size <= self.offset:
                return self.identity
            with self.path.open('rb') as log:
                read_from = max(self.offset, size - 1024 * 1024)
                log.seek(read_from)
                contents = log.read(1024 * 1024)
            lines = contents.split(b'\n')
            self.offset = read_from + len(contents) - len(lines[-1])
            for line in lines[:-1]:
                if b'"turn_context"' not in line:
                    continue
                try:
                    event = json.loads(line)
                    instant = datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00'))
                    if event['type'] != 'turn_context' or instant < self.started:
                        continue
                    context = event['payload']
                    identity = observed_identity(context.get('model'), 'codex.session', self.route)
                except (AttributeError, ValueError, TypeError, KeyError):
                    continue
                if identity:
                    effort = known_effort(context.get('effort') or context.get('reasoning_effort'))
                    if effort:
                        identity['effort'] = effort
                    self.identity = identity
        except OSError:
            return self.identity
        return self.identity
