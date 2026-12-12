import { useId } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ChevronDown, FolderOpen, Gauge, SlidersHorizontal } from 'lucide-react';
import { useControlPlaneClient } from '@/hook/useControlPlaneClient';
import { ChatDialog } from './ChatDialog';
import { ModelIdentity } from './ModelIdentity';
import { ConversationRoutePicker } from './ConversationRoutePicker';
import { ConversationWorkflow } from './ConversationWorkflow';
import {
  accessLabels,
  effortLabel,
  defaultRoute,
  routeSelection,
  type AccessMode,
  type CatalogModel,
  type ConversationAgent,
  type ConversationOptions,
} from './conversationTypes';

export type SettingsSection = 'model' | 'effort' | 'access' | 'advanced';

const titles = {
  model: 'Modelo e conexão',
  effort: 'Nível de esforço',
  access: 'Acesso à pasta',
  advanced: 'Opções avançadas',
};

export function ConversationControls({
  options,
  onOpen,
  disabled = false,
}: {
  options: ConversationOptions;
  onOpen: (section: SettingsSection) => void;
  disabled?: boolean;
}) {
  const { route, access_mode } = options;
  const agent = route.executor === 'codex' ? 'Codex' : 'Claude Code';
  const model =
    route.connection_mode === 'omniroute' ? (
      `OmniRoute · ${route.target_ref || 'Escolher rota'}`
    ) : route.target_ref ? (
      <ModelIdentity route={route} />
    ) : (
      `${agent} · Padrão da conta`
    );
  const effort = route.connection_mode === 'omniroute' ? 'Da rota' : effortLabel(route.effort);
  return (
    <div className="chat-footer-controls chat-request-controls" role="group" aria-label="Configuração do pedido">
      <button
        className="chat-choice chat-model-trigger"
        type="button"
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => onOpen('model')}
      >
        <span className="sr-only">Modelo </span>
        <span>{model}</span>
        <ChevronDown size={14} aria-hidden="true" />
      </button>
      <button
        className="chat-choice"
        type="button"
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => onOpen('effort')}
      >
        <Gauge size={16} aria-hidden="true" />
        <span>Esforço {effort.toLowerCase()}</span>
      </button>
      <button
        className="chat-choice"
        type="button"
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => onOpen('access')}
      >
        <FolderOpen size={16} aria-hidden="true" />
        <span>{accessLabels[access_mode]}</span>
      </button>
      <button
        className="chat-text-button chat-advanced-trigger"
        type="button"
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => onOpen('advanced')}
      >
        <SlidersHorizontal size={15} aria-hidden="true" />
        <span>Avançado</span>
      </button>
    </div>
  );
}

export function ConversationSettings({
  section,
  options,
  onChange,
  onSection,
  path,
  agents,
  ready,
  onReadyChange,
  saving,
  onSave,
  onClose,
  saveLabel,
  error,
  rememberDirect,
  onRememberDirect,
}: {
  section: SettingsSection;
  options: ConversationOptions;
  onChange: (options: ConversationOptions) => void;
  onSection: (section: SettingsSection) => void;
  path?: string;
  agents?: ConversationAgent[];
  ready: boolean;
  onReadyChange: (value: boolean) => void;
  saving: boolean;
  onSave: () => void;
  onClose: () => void;
  saveLabel: string;
  error?: string | null;
  rememberDirect?: boolean;
  onRememberDirect?: (value: boolean) => void;
}) {
  const group = useId();
  const client = useControlPlaneClient();
  const { route, access_mode } = options;
  const modelQuery = useQuery({
    queryKey: ['conversation-route-catalog', route.executor, 'direct'],
    queryFn: () =>
      client.request<{ direct_models: CatalogModel[] }>(
        `/v1/control-plane/omniroute/combos?executor=${route.executor}&connection_mode=direct&include_models=false`,
      ),
    enabled:
      section === 'effort' && route.connection_mode === 'direct' && Boolean(route.target_ref),
    staleTime: 30000,
    retry: false,
  });
  const levels =
    modelQuery.data?.direct_models.find((m) => m.id === route.target_ref)?.effort_levels ?? [];
  const inOmni = route.connection_mode === 'omniroute';
  const direct = access_mode === 'direct-write';
  const invalidAccess =
    direct && (route.executor !== 'codex' || options.execution_mode === 'swarm');
  const needsRoute = section === 'model' && inOmni && !ready;

  const setAccess = (access: AccessMode) =>
    onChange({
      ...options,
      access_mode: access,
      execution_mode:
        access === 'direct-write' && options.execution_mode === 'swarm'
          ? 'auto'
          : options.execution_mode,
    });

  return (
    <ChatDialog
      title={titles[section]}
      open
      onOpenChange={(open) => {
        if (!open && !saving) onClose();
      }}
    >
      {section === 'model' && (
        <>
          <fieldset className="chat-agent-options" disabled={saving}>
            <legend>Agente</legend>
            {(
              agents ?? [
                { id: 'codex', name: 'Codex', available: true },
                { id: 'claude', name: 'Claude Code', available: true },
              ]
            ).map((agent) => (
              <label key={agent.id}>
                <input
                  type="radio"
                  name={group}
                  checked={route.executor === agent.id}
                  disabled={!agent.available && route.executor !== agent.id}
                  onChange={() =>
                    onChange({
                      ...options,
                      route: inOmni ? { ...route, executor: agent.id } : defaultRoute(agent.id),
                      auto_route: false,
                      access_mode: direct && agent.id !== 'codex' ? 'workspace-write' : access_mode,
                    })
                  }
                />
                {agent.name}
                {!agent.available ? ' · Não instalado' : ''}
              </label>
            ))}
          </fieldset>
          <ConversationRoutePicker
            value={route}
            disabled={saving}
            onReadyChange={onReadyChange}
            onChange={(next) =>
              onChange({
                ...options,
                route: routeSelection(next),
                auto_route: next.target_ref !== route.target_ref ? false : options.auto_route,
              })
            }
          />
        </>
      )}
      {section === 'effort' &&
        (inOmni ? (
          <p>
            O OmniRoute define o esforço desta rota. O chat mostra o nível quando o provedor o
            informa.
          </p>
        ) : !route.target_ref ? (
          <p>
            O agente usa o esforço padrão da conta.{' '}
            <button
              type="button"
              className="chat-text-button underline"
              onClick={() => onSection('model')}
            >
              Escolher um modelo
            </button>
          </p>
        ) : modelQuery.isError ? (
          <p role="alert">
            O catálogo de esforços está indisponível.{' '}
            <button
              type="button"
              className="chat-text-button underline"
              onClick={() => void modelQuery.refetch()}
            >
              Tentar de novo
            </button>
          </p>
        ) : modelQuery.isPending ? (
          <p role="status">Carregando níveis de esforço…</p>
        ) : levels.length > 0 || route.effort ? (
          <fieldset className="chat-setting-list" disabled={saving}>
            <legend className="sr-only">Esforço solicitado</legend>
            {['', ...levels].map((level) => (
              <label key={level} className="chat-setting-option">
                <input
                  type="radio"
                  name={group}
                  checked={(route.effort ?? '') === level}
                  onChange={() =>
                    onChange({
                      ...options,
                      route: { ...route, effort: level || undefined },
                      auto_route: level ? false : options.auto_route,
                    })
                  }
                />
                <span>{level ? effortLabel(level) : 'Padrão do modelo'}</span>
              </label>
            ))}
          </fieldset>
        ) : (
          <p>Este modelo usa o esforço padrão da conta.</p>
        ))}
      {section === 'access' && (
        <fieldset disabled={saving} className="chat-setting-list">
          <legend className="sr-only">Como o agente pode editar</legend>
          {path && (
            <p className="chat-setting-path">
              <FolderOpen size={16} aria-hidden="true" />
              {path}
            </p>
          )}
          {(
            [
              ['read-only', 'Investiga o projeto e propõe um plano.'],
              [
                'workspace-write',
                'O agente edita uma cópia. Você aceita as alterações quando quiser.',
              ],
              [
                'direct-write',
                route.executor === 'codex'
                  ? 'Acesso total à pasta selecionada. Os arquivos aparecem enquanto o Codex trabalha.'
                  : 'Disponível com o Codex. O Claude Code edita em uma cópia.',
              ],
            ] as const
          ).map(([access, detail]) => (
            <label key={access} className="chat-setting-option">
              <input
                type="radio"
                name={group}
                checked={access === access_mode}
                disabled={access === 'direct-write' && route.executor !== 'codex'}
                onChange={() => setAccess(access)}
              />
              <span>
                <strong>{accessLabels[access]}</strong>
                <small>{detail}</small>
              </span>
            </label>
          ))}
          {direct && onRememberDirect && (
            <label className="chat-setting-option">
              <input
                type="checkbox"
                checked={rememberDirect}
                onChange={(event) => onRememberDirect(event.target.checked)}
              />
              <span>Usar Editar direto nos novos chats desta pasta</span>
            </label>
          )}
        </fieldset>
      )}
      {section === 'advanced' && (
        <ConversationWorkflow
          mode={options.execution_mode}
          automatic={options.auto_route}
          direct={direct}
          onChange={(mode, automatic) =>
            onChange({
              ...options,
              execution_mode: mode,
              auto_route: automatic,
              route: automatic ? { ...route, effort: undefined } : route,
            })
          }
          disabled={saving}
        />
      )}
      {error && (
        <p role="alert" className="chat-error">
          {error}
        </p>
      )}
      {invalidAccess && <p role="status">Escolha Revisar antes para usar essa configuração.</p>}
      <div className="chat-setting-actions">
        <button
          type="button"
          className="chat-save"
          disabled={saving || needsRoute || invalidAccess}
          onClick={onSave}
        >
          {saving ? 'Salvando…' : saveLabel}
        </button>
      </div>
    </ChatDialog>
  );
}
