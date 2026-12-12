import { ReactNode, useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router-dom';
import { Send, FolderOpen } from 'lucide-react';
import { HydraSculpture } from '@/component/HydraSculpture';
import { ChatChoice, ChatDialog } from '@/feature/chat/ChatDialog';
import '@/feature/chat/conversation.css';
import { clearComposerDraft, OrchestrationMode } from '@/feature/composer/composerTypes';
import { rememberPrompt } from '@/feature/composer/promptHistory';
import {
  ConversationAgent,
  ConversationOptions,
  accessLabels,
  clearPendingSend,
  pendingSendKey,
  defaultRoute,
  conversationSendError,
  routeSelection,
} from '@/feature/chat/conversationTypes';
import {
  ConversationControls,
  ConversationSettings,
  SettingsSection,
} from '@/feature/chat/ConversationSettings';
import { ControlPlaneApiError } from '@/type/controlPlane';
import { useRouteCatalogWarmup } from '@/feature/chat/useRouteCatalogWarmup';
import { useControlPlaneClient } from '@/hook/useControlPlaneClient';
import { useWorkspaceHierarchy } from '@/hook/useWorkspaceHierarchy';
import { useLayoutStore } from '@/store/layoutStore';

export interface ComposerSlotProps {
  draft: string;
  onDraftChange: (value: string) => void;
  mode: OrchestrationMode;
  onModeChange: (mode: OrchestrationMode) => void;
  selectedProjectId: string;
  onSubmit: () => void;
  isSubmitting: boolean;
  toolbar: ReactNode;
}
export interface NovoChatPageProps {
  renderComposer?: (props: ComposerSlotProps) => ReactNode;
  attachmentIds?: string[];
  attachmentsReady?: boolean;
  onStarted?: () => void;
}
const fieldClass =
  'min-h-11 w-full rounded-lg border border-[#666] bg-[#1C1C1C] px-3 py-2 text-sm text-[#E8E8E8]';

export function NovoChatPage({
  renderComposer,
  attachmentIds = [],
  attachmentsReady = true,
  onStarted,
}: NovoChatPageProps) {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { projects, isLoading } = useWorkspaceHierarchy();
  const selectedProjectId = useLayoutStore((s) => s.selectedProjectId);
  const selectedHostId = useLayoutStore((s) => s.selectedHostId);
  const selectHierarchy = useLayoutStore((s) => s.selectHierarchy);
  const openTab = useLayoutStore((s) => s.openTab);
  const [draft, setDraft] = useState('');
  const [settingsByProject, setSettingsByProject] = useState<Record<string, ConversationOptions>>(
    {},
  );
  const [editing, setEditing] = useState<ConversationOptions | null>(null);
  const [section, setSection] = useState<SettingsSection>('model');
  const [routeReady, setRouteReady] = useState(true);
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [rememberDirect, setRememberDirect] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [folder, setFolder] = useState('');
  const [folderError, setFolderError] = useState<string | null>(null);
  const [folderOpen, setFolderOpen] = useState(false);
  const [pickingFolder, setPickingFolder] = useState(false);
  const desktop = Boolean(document.querySelector('meta[name="hydra-desktop"]'));
  const inFlight = useRef(false);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const errorRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLDivElement>(null);
  const activeProject = selectedProjectId
    ? projects.find((p) => p.id === selectedProjectId)
    : projects[0];
  const agents = useQuery({
    queryKey: ['control-plane', 'conversation-agents'],
    queryFn: () => client.request<ConversationAgent[]>('/v1/control-plane/conversation-agents'),
    retry: false,
  });
  const available = agents.data?.filter((agent) => agent.available) ?? [];
  const projectKey = activeProject?.id ?? '';
  const savedSettings = readProjectOptions(projectKey);
  const settings = settingsByProject[projectKey] ??
    savedSettings ?? {
      route: defaultRoute(
        available.find((a) => a.id === 'codex')?.id ?? available[0]?.id ?? 'codex',
      ),
      access_mode: 'workspace-write',
      execution_mode: 'auto',
      auto_route: false,
    };
  const { route, access_mode: accessMode, execution_mode: executionMode } = settings;
  const effectiveExecutor = route.executor;
  const mode: OrchestrationMode = executionMode === 'swarm' ? 'swarm' : 'persistent';
  useRouteCatalogWarmup(route);

  function openSettings(target: SettingsSection, message: string | null = null) {
    setEditing(settings);
    setRouteReady(route.connection_mode === 'direct');
    setSettingsError(message);
    setRememberDirect(savedSettings?.access_mode === 'direct-write');
    setSection(target);
  }

  function applySettings() {
    if (!editing) return;
    setSettingsByProject((previous) => ({ ...previous, [projectKey]: editing }));
    const stored =
      editing.access_mode === 'direct-write' && !rememberDirect
        ? { ...editing, access_mode: 'workspace-write' }
        : editing;
    if (projectKey) {
      try {
        localStorage.setItem(projectOptionsKey(projectKey), JSON.stringify(stored));
      } catch {
        /* The current chat still uses the selected options. */
      }
    }
    setError(null);
    setEditing(null);
  }

  useEffect(() => {
    document.title = 'Novo chat · Hydra';
  }, []);
  useEffect(() => {
    if (error) errorRef.current?.focus({ preventScroll: true });
  }, [error]);
  const create = useMutation({
    mutationFn: async () => {
      if (!activeProject) throw new Error('Selecione ou cadastre a pasta do projeto.');
      if (!draft.trim()) throw new Error('Escreva sua mensagem antes de enviar.');
      if (route.connection_mode === 'omniroute') {
        const selected = routeSelection(route);
        const described = await client.request<{ compatibility: string; reason: string }>(
          '/v1/control-plane/conversation-routes/describe',
          { method: 'POST', body: selected },
        );
        if (described.compatibility !== 'verified') {
          const message = 'Valide a rota do OmniRoute antes de enviar. Seu pedido está salvo.';
          openSettings('model', message);
          throw new Error(message);
        }
      }
      if (!attachmentsReady)
        throw new Error('Aguarde o envio dos anexos ou remova os que falharam.');
      const payload = {
        project_id: activeProject.id,
        executor: effectiveExecutor,
        content: draft.trim(),
        access_mode: accessMode,
        draft_session_id: `draft-${activeProject.id}`,
        attachment_ids: attachmentIds,
        execution_mode: executionMode,
        auto_route: settings.auto_route,
        ...(route.connection_mode !== 'direct' || route.target_ref
          ? { route: routeSelection(route) }
          : {}),
      };
      const accepted = await client.request<{ conversation_id: string }>(
        '/v1/control-plane/conversations',
        {
          method: 'POST',
          body: { ...payload, idempotency_key: pendingSendKey(`new:${activeProject.id}`, payload) },
        },
      );
      return { ...accepted, projectId: payload.project_id, content: payload.content };
    },
    retry: false,
    onSuccess: ({ conversation_id, projectId, content }) => {
      if (useLayoutStore.getState().promptHistoryEnabled) {
        rememberPrompt(`draft-${projectId}`, content);
        rememberPrompt(conversation_id, content);
      }
      const route = `/chat/${encodeURIComponent(conversation_id)}`;
      clearPendingSend(`new:${projectId}`);
      clearComposerDraft(`draft-${projectId}`);
      void queryClient.invalidateQueries({ queryKey: ['control-plane', 'conversations'] });
      openTab({
        id: `tab:chat:${conversation_id}`,
        kind: 'chat',
        title: content.slice(0, 90),
        route,
        runId: conversation_id,
        projectId,
        hostId: selectedHostId,
        closable: true,
      });
      setDraft('');
      onStarted?.();
      navigate(route);
    },
    onError: (err) => {
      const message = conversationSendError(err, attachmentIds.length > 0);
      if (
        err instanceof ControlPlaneApiError &&
        route.connection_mode === 'omniroute' &&
        [
          'route_unverified',
          'gateway_unavailable',
          'combo_not_found',
          'model_not_found',
          'route_changed',
        ].includes(err.payload.code)
      ) {
        openSettings('model', message);
      }
      setError(message);
    },
    onSettled: () => {
      inFlight.current = false;
    },
  });
  const register = useMutation({
    onMutate: () => setFolderError(null),
    mutationFn: async (selectedFolder: string | undefined) => {
      const chosen = (selectedFolder ?? folder).trim().replace(/^"(.*)"$/, '$1');
      const normalize = (value: string) =>
        /^[a-z]:[\\/]/i.test(value)
          ? value.replace(/\\/g, '/').replace(/\/$/, '').toLowerCase()
          : value.replace(/\/$/, '');
      const existing = projects.find((p) => normalize(p.canonical_root) === normalize(chosen));
      if (existing) return existing;
      return client.request<{ id: string }>('/v1/control-plane/projects', {
        method: 'POST',
        body: {
          canonical_root: chosen,
          allow_plain_folder: true,
          name: chosen.split(/[\\/]/).filter(Boolean).pop() || 'Meu projeto',
        },
      });
    },
    onSuccess: (project) => {
      selectHierarchy({ projectId: project.id, runId: null, sessionId: null });
      void queryClient.invalidateQueries({ queryKey: ['control-plane', 'projects'] });
      setFolder('');
      setFolderOpen(false);
      setError(null);
    },
    onError: (err) => {
      setFolderError(err instanceof Error ? err.message : 'Não foi possível cadastrar a pasta.');
      setFolderOpen(true);
    },
  });
  const chooseFolder = async () => {
    setPickingFolder(true);
    setFolderError(null);
    try {
      const selected = await client.request<{ path: string | null }>('/v1/launcher/pick-folder', {
        method: 'POST',
      });
      if (selected.path) {
        setFolder(selected.path);
        register.mutate(selected.path);
      }
    } catch (err) {
      setFolderError(
        err instanceof Error
          ? err.message
          : 'Não foi possível abrir o seletor. Informe o caminho da pasta.',
      );
      setFolderOpen(true);
    } finally {
      setPickingFolder(false);
    }
  };
  const addFolder = () => {
    if (desktop) void chooseFolder();
    else setFolderOpen(true);
  };
  const submit = () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setError(null);
    create.mutate();
  };
  const toolbar = (
    <ConversationControls options={settings} onOpen={openSettings} disabled={create.isPending} />
  );
  return (
    <div className="chat-new" data-testid="novo-chat-page">
      <div className="chat-new-hero">
        <HydraSculpture
          variant={executionMode === 'swarm' ? 'swarm' : 'core'}
          className="chat-new-sculpture"
          alt={
            executionMode === 'swarm'
              ? 'Totem 3D da Hydra dividindo o pedido em três cabeças para coordenação em enxame'
              : 'Busto 3D da Hydra em obsidiana com o núcleo de agentes em cobre'
          }
        />
        <div className="chat-new-heading">
          <h1 ref={headingRef} tabIndex={-1}>
            O que vamos fazer?
          </h1>
          {executionMode === 'swarm' && (
            <p className="chat-swarm-caption">
              Coordenação ativa: o pedido se divide em tarefas isoladas com revisão.
            </p>
          )}
        </div>
      </div>
      <div className="chat-context">
        <FolderOpen size={16} aria-hidden="true" />
        <ChatChoice
          label="Pasta"
          value={activeProject?.id ?? ''}
          options={projects.map((p) => ({ id: p.id, name: p.name, detail: p.canonical_root }))}
          onChange={(id) => selectHierarchy({ projectId: id, runId: null, sessionId: null })}
          onAdd={addFolder}
        />
        <button
          type="button"
          className="chat-text-button"
          onClick={addFolder}
          disabled={pickingFolder || register.isPending}
        >
          {pickingFolder
            ? 'Escolha a pasta na janela do Windows…'
            : register.isPending
              ? 'Adicionando pasta…'
              : 'Adicionar pasta'}
        </button>
      </div>
      {isLoading && !projects.length && (
        <p role="status" className="chat-activity">
          Carregando pastas…
        </p>
      )}
      {agents.isError && (
        <p role="alert" className="chat-activity">
          Não foi possível consultar os agentes.{' '}
          <button className="chat-text-button" onClick={() => void agents.refetch()}>
            Tentar novamente
          </button>
        </p>
      )}
      {agents.data && !available.length && (
        <p role="alert" className="chat-activity">
          Nenhum agente instalado disponível.{' '}
          <Link className="underline" to="/terminal">
            Abrir terminal
          </Link>{' '}
          para configurar Codex ou Claude Code.
        </p>
      )}
      {route.connection_mode === 'direct' &&
        agents.data?.find((a) => a.id === effectiveExecutor)?.authenticated === false && (
          <p role="status" className="chat-activity">
            Conecte sua conta do {effectiveExecutor === 'codex' ? 'Codex' : 'Claude'} para enviar.{' '}
            <Link className="underline" to="/terminal">
              Abrir terminal
            </Link>{' '}
            para executar{' '}
            <code>{effectiveExecutor === 'codex' ? 'codex login' : 'claude auth login'}</code>.
          </p>
        )}
      <ChatDialog
        title="Adicionar pasta"
        open={folderOpen}
        onOpenChange={(open) => {
          setFolderOpen(open);
          if (!open) setFolderError(null);
        }}
        description="Escolha a pasta do projeto ou informe o caminho neste computador."
      >
        {folderError && (
          <p role="alert" className="chat-error">
            {folderError}
          </p>
        )}
        <form
          className="mt-2 flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            register.mutate(undefined);
          }}
        >
          {desktop && (
            <button
              type="button"
              disabled={pickingFolder || register.isPending}
              className="min-h-11 rounded-lg border border-[#666] px-3"
              onClick={() => void chooseFolder()}
            >
              {pickingFolder ? 'Escolhendo pasta…' : 'Selecionar pasta'}
            </button>
          )}
          <div className="min-w-0 flex-[1_1_15rem]">
            <label htmlFor="chat-folder" className="mb-1 block">
              Caminho da pasta neste computador
            </label>
            <input
              id="chat-folder"
              className={fieldClass}
              autoComplete="off"
              value={folder}
              onChange={(e) => setFolder(e.target.value)}
              placeholder="C:\\projetos\\meu-projeto"
            />
          </div>
          <button
            className="min-h-11 rounded-lg border border-[#666] px-3"
            disabled={!folder.trim() || register.isPending}
          >
            Usar esta pasta
          </button>
        </form>
      </ChatDialog>
      {editing && (
        <ConversationSettings
          section={section}
          options={editing}
          onChange={setEditing}
          onSection={setSection}
          agents={agents.data}
          path={activeProject?.canonical_root}
          ready={routeReady}
          onReadyChange={setRouteReady}
          saving={create.isPending}
          saveLabel="Concluir configuração"
          onSave={applySettings}
          onClose={() => setEditing(null)}
          error={settingsError}
          rememberDirect={rememberDirect}
          onRememberDirect={setRememberDirect}
        />
      )}
      <div ref={composerRef} className="chat-composer" data-testid="novo-chat-composer-slot">
        {renderComposer ? (
          renderComposer({
            draft,
            onDraftChange: setDraft,
            mode,
            onModeChange: (value) => {
              if (value === 'swarm' && accessMode === 'direct-write') return;
              setSettingsByProject((previous) => ({
                ...previous,
                [projectKey]: {
                  ...settings,
                  execution_mode: value === 'swarm' ? 'swarm' : 'single',
                },
              }));
            },
            selectedProjectId: activeProject?.id ?? '',
            onSubmit: submit,
            isSubmitting: create.isPending,
            toolbar,
          })
        ) : (
          <form
            className="rounded-2xl border border-[#666] bg-[#202020] p-3"
            onSubmit={(e) => {
              e.preventDefault();
              submit();
            }}
          >
            <label htmlFor="novo-chat-prompt-input" className="mb-2 block text-sm text-[#D1D1D1]">
              Sua mensagem
            </label>
            <textarea
              id="novo-chat-prompt-input"
              className={`${fieldClass} min-h-28 resize-y`}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              placeholder="Ex.: leia o README e explique como iniciar este projeto."
            />
            <div className="mt-3 flex flex-wrap justify-between gap-2">
              {toolbar}
              <button
                className="inline-flex min-h-11 items-center gap-2 rounded-lg bg-[#E8E8E8] px-4 text-[#181818] disabled:opacity-60"
                disabled={create.isPending || !draft.trim() || !activeProject}
                aria-busy={create.isPending}
              >
                <Send aria-hidden="true" size={16} />
                {create.isPending ? 'Enviando…' : 'Enviar'}
              </button>
            </div>
          </form>
        )}
      </div>
      {error && (
        <div
          ref={errorRef}
          tabIndex={-1}
          role="alert"
          className="mt-3 rounded-lg border border-[#FCA5A5] p-3 text-sm text-[#FCA5A5]"
        >
          {error}
        </div>
      )}
      {!attachmentsReady && (
        <p role="status" className="mt-2 text-sm text-[#D1D1D1]">
          Aguarde os anexos ou remova os que falharam antes de enviar.
        </p>
      )}
    </div>
  );
}

function projectOptionsKey(id: string) {
  return `hydra:project-chat:${id}`;
}

function readProjectOptions(id: string): ConversationOptions | undefined {
  if (!id) return;
  try {
    const value: ConversationOptions | null = JSON.parse(
      localStorage.getItem(projectOptionsKey(id)) ?? 'null',
    );
    if (
      value &&
      Object.hasOwn(accessLabels, value.access_mode) &&
      ['auto', 'single', 'swarm'].includes(value.execution_mode) &&
      ['codex', 'claude'].includes(value.route.executor) &&
      ['direct', 'omniroute'].includes(value.route.connection_mode) &&
      ['model', 'combo'].includes(value.route.target_kind) &&
      typeof value.route.target_ref === 'string' &&
      typeof value.auto_route === 'boolean'
    ) {
      return { ...value, route: routeSelection(value.route) };
    }
  } catch {
    /* First use or unavailable storage. */
  }
}
