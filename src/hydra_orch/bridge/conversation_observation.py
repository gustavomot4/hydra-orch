"""Convert documented CLI events into a small display-safe conversation stream."""
from __future__ import annotations

import asyncio
import re

from hydra_orch.bridge.codex_turn_metadata import CodexTurnMetadata
from hydra_orch.core.model_selection import cli_reported_model, known_effort, observed_identity
from hydra_orch.core.redaction import redact_text


def clean(value, limit=1600):
    if not isinstance(value, str):
        return ''
    return redact_text(value)[:limit].strip()


def obj(value):
    return value if isinstance(value, dict) else {}


class ConversationObservation:
    def __init__(self, executor: str, route: dict, upstream: dict, environment=None):
        self.executor = executor
        self.route = route
        self.upstream = upstream
        self.identity = None
        self.session = (CodexTurnMetadata(environment or {}, route)
                        if executor == 'codex' and route.get('connection_mode', 'direct') == 'direct' else None)
        self.session_identity = None
        self.claude_tools: dict[str, dict] = {}

    def model(self, frame=None):
        upstream = self.upstream.get('latest')
        identity = None
        if upstream:
            identity = observed_identity(upstream[0], 'omniroute.responses', self.route)
            effort = known_effort(upstream[1])
        elif self.session_identity:
            identity = self.session_identity.copy()
            effort = identity.get('effort')
        elif frame and not frame.get('parent_tool_use_id') and not frame.get('parent_thread_id'):
            identity = observed_identity(cli_reported_model(self.executor, frame), 'cli', self.route)
            message = obj(frame.get('message')) or obj(obj(frame.get('event')).get('message'))
            effort = known_effort(frame.get('reasoning_effort') or message.get('reasoning_effort')
                                  or obj(frame.get('reasoning')).get('effort'))
        if not identity:
            return None
        if effort:
            identity['effort'] = effort
        if self.identity and all(self.identity.get(key) == identity[key] for key in ('model', 'source')):
            if 'effort' not in identity and self.identity.get('effort') and not upstream:
                identity['effort'] = self.identity['effort']
        if identity != self.identity:
            self.identity = identity
            return 'execution.model', identity
        return None

    async def refresh_model(self):
        if self.session and self.session.thread_id:
            self.session_identity = await asyncio.to_thread(self.session.read)
        return self.model()

    @staticmethod
    def _tasks(raw):
        if not isinstance(raw, list):
            return None
        tasks = []
        for step in raw[:30]:
            item = obj(step)
            title = clean(item.get('text') or item.get('content') or item.get('step'), 280)
            status = item.get('status')
            if title:
                state = {
                    'completed': 'completed',
                    'in_progress': 'active',
                    'pending': 'pending',
                }.get(str(status), 'completed' if item.get('completed') is True else 'pending')
                tasks.append({'title': title, 'state': state})
        return 'agent.tasks', {'tasks': tasks}

    def events(self, frame, *, messages=False):
        if not isinstance(frame, dict):
            return []
        if self.session and frame.get('type') == 'thread.started':
            self.session.set_thread(frame.get('thread_id'))
        identity = self.model(frame)
        events = [identity] if identity else []
        kind = frame.get('type')
        if self.executor == 'codex' and kind in {'item.started', 'item.updated', 'item.completed'}:
            item = obj(frame.get('item'))
            tag = item.get('type')
            if tag == 'todo_list':
                plan = self._tasks(item.get('items'))
                return events + ([plan] if plan else [])
            if tag == 'reasoning' and kind == 'item.completed':
                # Codex exec exposes its published reasoning summary as this item.
                summary = clean(item.get('text'))
                return events + ([('agent.summary', {'text': summary})] if summary else [])
            if tag == 'agent_message' and kind == 'item.completed' and (messages or item.get('phase') == 'commentary'):
                message = clean(item.get('text'))
                return events + ([('agent.update', {'text': message})] if message else [])
            if kind in {'item.started', 'item.completed'} and tag in {
                'command_execution', 'file_change', 'mcp_tool_call', 'web_search', 'tool_call',
            }:
                payload = self._codex_tool(item)
                if tag != 'tool_call' or kind == 'item.completed':
                    events.append(('tool.started' if kind == 'item.started' else 'tool.completed', payload))
        elif self.executor == 'claude':
            events.extend(self._claude(frame, messages))
        return events

    @staticmethod
    def _codex_tool(item):
        tag = item['type']
        payload = {'tool': tag, 'call_id': clean(item.get('id'), 160)}
        if isinstance(item.get('exit_code'), int):
            payload['exit_code'] = item['exit_code']
        if item.get('status') in ('failed', 'declined'):
            payload['failed'] = True
        if tag == 'file_change':
            changes = item.get('changes')
            if isinstance(changes, list):
                payload['paths'] = [path for change in changes[:40]
                                    if (path := clean(obj(change).get('path'), 400))]
        elif tag == 'command_execution':
            command = clean(item.get('command'), 1200)
            payload['detail'] = command
            read = re.search(r"""(?:^|["\s])(?:Get-Content|cat)\s+(?:(?:-LiteralPath|-Path|--)\s+)?(?:'([^']+)'|"([^"]+)"|([^\s|;&"]+))""",
                             command, re.IGNORECASE)
            if read and not re.search(r'[|;&<>]', command[read.end():]):
                payload.update(action='read', paths=[next(value for value in read.groups() if value)])
        elif tag == 'web_search':
            payload['detail'] = clean(item.get('query'), 300)
        elif tag in {'mcp_tool_call', 'tool_call'}:
            payload['tool'] = clean(item.get('tool'), 100) or tag
        return payload

    def _claude(self, frame, messages):
        kind = frame.get('type')
        if kind == 'assistant':
            blocks = obj(frame.get('message')).get('content')
            if not isinstance(blocks, list):
                return
            for raw in blocks[:100]:
                block = obj(raw)
                if block.get('type') == 'text' and messages:
                    text = clean(block.get('text'))
                    if text:
                        yield 'agent.update', {'text': text}
                if block.get('type') != 'tool_use' or len(self.claude_tools) >= 256:
                    continue
                tool, call = clean(block.get('name'), 100), clean(block.get('id'), 160)
                if not call or call in self.claude_tools:
                    continue
                args = obj(block.get('input'))
                payload = {'tool': tool, 'call_id': call}
                path = clean(args.get('file_path') or args.get('path') or args.get('url'), 400)
                if path:
                    payload['paths'] = [path]
                if tool == 'Bash':
                    payload['detail'] = clean(args.get('command'), 1200)
                if tool == 'Read':
                    payload['action'] = 'read'
                elif tool in {'Write', 'Edit', 'MultiEdit'}:
                    payload['action'] = 'edit'
                elif tool in {'Grep', 'Glob', 'WebSearch'}:
                    payload['action'] = 'search'
                    payload['detail'] = clean(args.get('pattern') or args.get('query'), 400)
                if tool == 'TodoWrite':
                    plan = self._tasks(args.get('todos'))
                    if plan:
                        yield plan
                self.claude_tools[call] = payload
                yield 'tool.started', payload
        elif kind == 'user':
            results = obj(frame.get('message')).get('content')
            if not isinstance(results, list):
                return
            for raw in results[:100]:
                block = obj(raw)
                if block.get('type') == 'tool_result':
                    base = self.claude_tools.pop(clean(block.get('tool_use_id'), 160), None)
                    if base:
                        yield 'tool.completed', {**base, 'failed': block.get('is_error') is True}
