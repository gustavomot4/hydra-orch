import { useEffect, useState } from 'react';
import { AlertCircle, ChevronDown, Clock3, Terminal } from 'lucide-react';
import { useControlPlaneClient } from '@/hook/useControlPlaneClient';
import type { ConversationActivityEvent, ConversationTurn } from './conversationTypes';

import { activityLabel } from './activityLabel';

function visibleActivity(events: ConversationActivityEvent[]) {
  const latestCall = new Map<string, number>();
  const key = (e: ConversationActivityEvent) =>
    `${e.payload.stage ?? ''}/${e.payload.task_id ?? ''}/${e.payload.attempt ?? ''}/${e.payload.call_id}`;
  for (const e of events)
    if (e.payload.call_id && e.type.startsWith('tool.')) latestCall.set(key(e), e.seq);
  return events.filter(
    (e) =>
      e.type !== 'worker.deadline' &&
      (!e.type.startsWith('tool.') || !e.payload.call_id || latestCall.get(key(e)) === e.seq),
  );
}

function elapsed(seconds: number) {
  const safe = Math.max(0, Math.floor(seconds));
  return safe >= 60
    ? `${Math.floor(safe / 60)} min ${String(safe % 60).padStart(2, '0')} s`
    : `${safe} s`;
}

export function ConversationActivity({
  conversationId,
  turn,
  events,
  onExtend,
}: {
  conversationId: string;
  turn: ConversationTurn;
  events: ConversationActivityEvent[];
  onExtend: () => void;
}) {
  const client = useControlPlaneClient();
  const [now, setNow] = useState(() => Date.now() / 1000);
  const [extending, setExtending] = useState<string | null>(null);
  const [used, setUsed] = useState<Record<string, number>>({});
  const [error, setError] = useState<string | null>(null);
  const active = turn.state === 'running';
  useEffect(() => {
    if (!active) return;
    const tick = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(tick);
  }, [active]);
  const activities = visibleActivity(events);
  const latest = activities
    .filter((e) => !['agent.update', 'agent.summary'].includes(e.type))
    .at(-1);
  const update = activities.filter((e) => e.type === 'agent.update').at(-1);
  const coordination = turn.coordination;
  const deadlines = Object.entries(coordination?.deadlines ?? {}).filter(
    ([id]) =>
      active &&
      (id === 'single' ||
        ['starting', 'running', 'repairing'].includes(coordination?.tasks?.[id]?.state ?? '')),
  );

  async function extend(task: string, startedAt: number) {
    if (extending) return;
    setExtending(task);
    setError(null);
    try {
      await client.request(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turn.id)}/extend`,
        { method: 'POST', body: task === 'single' ? {} : { task_id: task } },
      );
      setUsed((previous) => ({ ...previous, [task]: startedAt }));
      onExtend();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Não foi possível dar mais tempo.');
    } finally {
      setExtending(null);
    }
  }

  return (
    <>
      {update?.payload.text && active && <p className="chat-agent-update">{update.payload.text}</p>}
      {(activities.length > 0 || active) && (
        <details className="chat-live" data-testid="conversation-activity">
          <summary>
            <Terminal size={16} aria-hidden="true" />
            <span data-testid="agent-latest-activity">
              {latest
                ? activityLabel(latest)
                : active
                  ? turn.coordination?.run_id
                    ? 'Preparando a tarefa…'
                    : 'Aguardando a primeira atividade…'
                  : 'Atualizações do agente'}
            </span>
            <span className="chat-live-toggle">
              Atividade <ChevronDown size={15} aria-hidden="true" />
            </span>
          </summary>
          {activities.length ? (
            <ol className="chat-live-events" aria-label="Atividades registradas">
              {activities.map((event) => (
                <li key={event.seq}>
                  {(event.payload.task_title ||
                    event.payload.stage === 'planning' ||
                    event.payload.stage === 'review') && (
                    <small>
                      {event.payload.task_title ??
                        (event.payload.stage === 'planning' ? 'Planejamento' : 'Revisão')}
                    </small>
                  )}
                  {event.type === 'agent.summary' && <small>Resumo do raciocínio</small>}
                  <p>{activityLabel(event)}</p>
                  {event.payload.detail && <pre>{event.payload.detail}</pre>}
                </li>
              ))}
            </ol>
          ) : (
            <p className="chat-activity">O agente ainda não enviou eventos.</p>
          )}
        </details>
      )}
      {deadlines.map(([task, deadline]) => (
        <div className="chat-deadline" key={task}>
          <Clock3 size={15} aria-hidden="true" />
          <span>
            {task !== 'single' && <strong>{coordination?.tasks?.[task]?.title} · </strong>}
            {elapsed(now - deadline.started_at)} de{' '}
            {elapsed(deadline.deadline_at - deadline.started_at)}
            {deadline.near_limit && deadline.can_extend && (
              <span className="chat-time-notice"> · Perto do limite</span>
            )}
            {deadline.extension_source && <span> · Tempo extra concedido</span>}
          </span>
          {deadline.can_extend && used[task] !== deadline.started_at && (
            <button
              type="button"
              className="chat-text-button"
              disabled={Boolean(extending)}
              onClick={() => void extend(task, deadline.started_at)}
            >
              {extending === task ? 'Estendendo…' : 'Dar mais tempo'}
            </button>
          )}
        </div>
      ))}
      {error && (
        <p className="chat-error" role="alert">
          <AlertCircle size={16} aria-hidden="true" />
          {error}
        </p>
      )}
    </>
  );
}
