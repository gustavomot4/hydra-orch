import asyncio
from datetime import timedelta
import json
from uuid import uuid4

import pytest

from hydra_orch.bridge.conversation_observation import ConversationObservation
from hydra_orch.bridge.worker_deadline import WorkerDeadline


@pytest.mark.asyncio
async def test_observation_uses_current_codex_model_and_effort_from_own_thread(tmp_path):
    observer = ConversationObservation('codex', {'target_ref': 'gpt-example'}, {}, {'CODEX_HOME': str(tmp_path)})
    thread = str(uuid4())
    folder = tmp_path / 'sessions' / observer.session.started.astimezone().strftime('%Y/%m/%d')
    folder.mkdir(parents=True)
    log = folder / f'rollout-test-{thread}.jsonl'
    log.write_text(json.dumps({
        'type': 'turn_context', 'timestamp': (observer.session.started - timedelta(seconds=1)).isoformat(),
        'payload': {'model': 'gpt-old', 'effort': 'low'},
    }) + '\n', encoding='utf-8')
    observer.events({'type': 'thread.started', 'thread_id': thread})
    assert await observer.refresh_model() is None
    with log.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({
            'type': 'turn_context', 'timestamp': observer.session.started.isoformat(),
            'payload': {'model': 'gpt-example', 'effort': 'max', 'instructions': 'session-private'},
        }) + '\n')
    assert await observer.refresh_model() == ('execution.model', {
        'model': 'gpt-example', 'company': 'openai', 'source': 'codex.session', 'effort': 'max',
    })
    assert await observer.refresh_model() is None


def test_gateway_combo_and_claude_internal_thinking_are_not_reported_as_model_activity():
    combo = {'connection_mode': 'omniroute', 'target_ref': 'combo-dev', 'target_kind': 'combo'}
    observed = {'latest': ('combo-dev', 'high')}
    observer = ConversationObservation('codex', combo, observed)
    assert observer.model() is None
    observed['latest'] = ('gpt-example', 'medium')
    assert observer.model()[1]['effort'] == 'medium'
    claude = ConversationObservation('claude', {}, {})
    assert claude.events({'type': 'stream_event', 'event': {
        'type': 'content_block_delta', 'delta': {'type': 'thinking_delta', 'thinking': 'internal'},
    }}) == []


@pytest.mark.asyncio
async def test_worker_deadline_allows_one_visible_extension():
    events = []

    async def emit(kind, data):
        events.append((kind, data))

    clock = WorkerDeadline(emit)
    released = asyncio.Event()
    work = asyncio.create_task(released.wait())
    end = asyncio.create_task(clock.wait(work, 1))
    try:
        await asyncio.sleep(.01)
        assert clock.extend()
        assert not clock.extend()
        await asyncio.sleep(.01)
        released.set()
        assert await end
        assert events[-1][1]['extension_source'] == 'operator'
        assert events[-1][1]['deadline_at'] - events[-1][1]['started_at'] == 1.5
        assert not events[-1][1]['can_extend']
    finally:
        released.set()
        await asyncio.gather(end, work, return_exceptions=True)
