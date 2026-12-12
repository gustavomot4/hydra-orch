import { CoordinationProgress, CoordinationTask, ConversationTurn } from './conversationTypes';

export function taskState(
  task: CoordinationTask,
  progress: CoordinationProgress | undefined,
  turnState?: ConversationTurn['state'],
) {
  const validation = (progress?.operation ?? task.operation) === 'validate';
  let state = progress?.state ?? 'planned';
  const working = ['starting', 'running', 'repairing', 'reviewing'].includes(state);
  if (working && ['failed', 'cancelled'].includes(turnState ?? ''))
    state = 'stopped';
  if (working && turnState === 'stopping') state = 'stopping';
  if (working && turnState === 'completed') state = 'unknown';
  const labels: Record<string, string> = {
    planned: 'Não iniciada',
    starting: 'Iniciando',
    running: validation ? 'Verificando' : 'Trabalhando',
    repairing: 'Corrigindo os checks',
    accepted: validation ? 'Validada' : 'Revisão aprovada',
    completed: 'Concluída',
    failed: 'Falhou',
    rejected: 'Revisão recusada',
    ready_for_review: 'Aguardando revisão',
    reviewing: 'Em revisão',
    stopped: 'Interrompida',
    stopping: 'Interrompendo',
    unknown: 'Sem conclusão registrada',
    cancelled: 'Cancelada',
  };
  const tone = ['accepted', 'completed'].includes(state)
    ? 'success'
    : ['failed', 'rejected'].includes(state)
      ? 'error'
      : ['starting', 'running', 'repairing', 'reviewing'].includes(state)
        ? 'info'
        : 'muted';
  const symbol = tone === 'success' ? '✓' : tone === 'error' ? '!' : tone === 'info' ? '⋯' : '◌';
  const timeout = state === 'failed' && /tempo esgotado|limite de \d+ segundos/i.test(progress?.summary ?? '');
  return { state, label: timeout ? 'Tempo esgotado' : labels[state] ?? 'Estado não informado', tone, symbol, validation };
}

export function checkDuration(seconds: number) {
  if (!Number.isFinite(seconds) || seconds < 0) return 'Duração não informada';
  return `${seconds.toLocaleString('pt-BR', { maximumFractionDigits: 1 })} s`;
}
