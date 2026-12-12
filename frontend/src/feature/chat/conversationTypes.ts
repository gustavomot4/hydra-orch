import { ControlPlaneApiError } from '@/type/controlPlane';

export function conversationSendError(error: unknown, hasAttachments: boolean): string {
  if (error instanceof ControlPlaneApiError) {
    if (error.payload.code === 'endpoint_not_found') {
      return 'O backend aberto ainda não tem o fluxo de conversa. Reinicie o backend e tente novamente. Sua mensagem foi preservada.';
    }
    if (hasAttachments && error.payload.code === 'resource_not_found') {
      return 'Um anexo ou a pasta selecionada não foi encontrado. Confira a pasta ou anexe o arquivo novamente. Sua mensagem foi preservada.';
    }
  }
  return error instanceof Error ? error.message : 'Não foi possível enviar. Tente novamente.';
}

export interface ConversationAgent {
  id: 'codex' | 'claude';
  name: string;
  available: boolean;
  authenticated?: boolean;
}

export type AccessMode = 'read-only' | 'workspace-write' | 'direct-write';
export type ExecutionMode = 'auto' | 'single' | 'swarm';

export const accessLabels: Record<AccessMode, string> = {
  'read-only': 'Só planejar',
  'workspace-write': 'Revisar antes',
  'direct-write': 'Editar direto',
};

export const effortLabels: Record<string, string> = {
  minimal: 'Mínimo',
  low: 'Baixo',
  medium: 'Médio',
  high: 'Alto',
  xhigh: 'Muito alto',
  max: 'Máximo',
  ultra: 'Ultra',
  persistent: 'Persistente',
  ultracode: 'Ultracode',
};

export function effortLabel(effort?: string | null) {
  return effort ? (effortLabels[effort] ?? effort) : 'Padrão';
}

export interface ConversationOptions {
  route: ConversationRoute;
  execution_mode: ExecutionMode;
  access_mode: AccessMode;
  auto_route: boolean;
}

export interface CatalogModel {
  id: string;
  name: string;
  effort_levels?: string[];
}

export interface ConversationRoute {
  executor: 'codex' | 'claude';
  connection_mode: 'direct' | 'omniroute';
  target_kind: 'model' | 'combo';
  target_ref: string;
  effort?: string | null;
}

export interface ReportedModel {
  model: string;
  company: string | null;
  source: string;
  effort?: string;
}

export function defaultRoute(executor: 'codex' | 'claude' = 'codex'): ConversationRoute {
  return { executor, connection_mode: 'direct', target_kind: 'model', target_ref: '' };
}

export function routeSelection(value: ConversationRoute): ConversationRoute {
  const { executor, connection_mode, target_kind, target_ref, effort } = value;
  return { executor, connection_mode, target_kind, target_ref, ...(effort ? { effort } : {}) };
}

export interface CoordinationCheck {
  check_id: string;
  command: string[];
  cwd?: string | null;
  exit_code: number;
  duration_seconds: number;
  output?: string;
}

export interface CoordinationTask {
  id: string;
  title: string;
  paths: string[];
  operation?: 'edit' | 'validate';
}

export interface CoordinationProgress {
  title: string;
  state: string;
  operation?: 'edit' | 'validate';
  reason?: string;
  review?: string;
  summary?: string;
  checks?: CoordinationCheck[];
  route?: ConversationRoute;
  identity?: ReportedModel | null;
  attempts?: {
    id: string;
    ordinal: number;
    identity: ReportedModel | null;
    route: ConversationRoute;
    state: string;
  }[];
}

export interface ConversationTurn {
  id: string;
  ordinal: number;
  content: string;
  response: string;
  state: 'queued' | 'running' | 'stopping' | 'completed' | 'failed' | 'cancelled';
  error: string | null;
  diff: string;
  attachments: { filename: string; attachment_id: string }[];
  access_mode?: AccessMode;
  created_at?: string;
  route?: ConversationRoute;
  effective_route?: ConversationRoute | null;
  context_checkpoint?: {
    route_reason?: string;
    failure_code?: string | null;
    execution?: { identities?: ReportedModel[] };
  };
  identity?: ReportedModel | null;
  route_revision?: number;
  execution_mode?: 'single' | 'swarm';
  coordination?: {
    plan?: { objective: string; tasks: CoordinationTask[] };
    run_id?: string | null;
    phase?: string;
    tasks?: Record<string, CoordinationProgress>;
    native_tasks?: { title: string; state: 'completed' | 'active' | 'pending' }[];
    deadlines?: Record<string, ConversationDeadline>;
  };
}

export interface ConversationDeadline {
  started_at: number;
  deadline_at: number;
  can_extend: boolean;
  near_limit: boolean;
  extension_source?: 'operator' | 'progress' | null;
}

export interface ConversationActivityEvent {
  seq: number;
  turn_id: string;
  type: string;
  payload: {
    tool?: string;
    detail?: string;
    text?: string;
    action?: 'read' | 'edit' | 'search';
    paths?: string[];
    task_title?: string;
    task_id?: string;
    stage?: string;
    call_id?: string;
    attempt?: number;
    exit_code?: number;
    failed?: boolean;
    message?: string;
    files?: string[];
  };
}

export interface ConversationSnapshot {
  id: string;
  title: string;
  project_id: string;
  project_name?: string;
  project_root?: string;
  executor: string;
  access_mode: AccessMode;
  last_seq: number;
  legacy_run_id?: string | null;
  turns: ConversationTurn[];
  route?: ConversationRoute;
  route_revision?: number;
  execution_mode?: ExecutionMode;
  auto_route?: boolean;
  tools: ConversationActivityEvent[];
  agents?: {
    id: string;
    parent_id: string;
    turn_id: string;
    title: string;
    state: string;
    executor: string;
    model: string;
    summary: string;
    source: 'cli';
    identity?: ReportedModel | null;
  }[];
}

// A network retry or a remount must retain the identity of the same send.
export function pendingSendKey(scope: string, payload: unknown): string {
  const slot = `hydra:pending-send:${scope}`;
  const signature = JSON.stringify(payload);
  try {
    const saved = JSON.parse(localStorage.getItem(slot) || 'null');
    if (saved?.signature === signature) return saved.key;
  } catch {
    /* Storage may be disabled. */
  }
  const key = `chat-${crypto.randomUUID()}`;
  try {
    localStorage.setItem(slot, JSON.stringify({ signature, key }));
  } catch {
    /* Optional persistence. */
  }
  return key;
}

export function pendingMessage(
  scope: string,
  payload: { expected_last_seq: number; [key: string]: unknown },
) {
  const { expected_last_seq, ...content } = payload;
  const key = pendingSendKey(scope, content);
  const slot = `hydra:pending-sequence:${scope}`;
  try {
    const saved = JSON.parse(localStorage.getItem(slot) || 'null');
    if (saved?.key === key)
      return { ...payload, expected_last_seq: saved.sequence, idempotency_key: key };
    localStorage.setItem(slot, JSON.stringify({ key, sequence: expected_last_seq }));
  } catch {
    /* Optional persistence. */
  }
  return { ...payload, idempotency_key: key };
}

export function clearPendingSend(scope: string) {
  try {
    localStorage.removeItem(`hydra:pending-send:${scope}`);
    localStorage.removeItem(`hydra:pending-sequence:${scope}`);
  } catch {
    /* Optional persistence. */
  }
}
