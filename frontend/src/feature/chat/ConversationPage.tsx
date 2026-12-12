import { CoordinationPanel } from './CoordinationPanel';
import { EffortMetadata, ModelIdentity } from './ModelIdentity';
import {
  ConversationControls,
  ConversationSettings,
  SettingsSection,
} from './ConversationSettings';
import { ConversationActivity } from './ConversationActivity';
import { ConversationRecovery } from './ConversationRecovery';
import { ApplyConversationChanges } from './ApplyConversationChanges';
import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { createParser } from 'eventsource-parser';
import { Link } from 'react-router-dom';
import { Square, ChevronDown, Network } from 'lucide-react';
import { MarkdownSafeView } from '@/feature/artifact/MarkdownSafeView';
import './conversation.css';
import { PromptComposer } from '@/feature/composer';
import { rememberPrompt } from '@/feature/composer/promptHistory';
import { contextualSuggestion } from '@/feature/composer/contextualSuggestion';
import { useRouteCatalogWarmup } from './useRouteCatalogWarmup';
import { AttachmentDropzone, AttachmentItemView } from '@/feature/attachment';
import { DictationControl } from '@/feature/dictation';
import { clearComposerDraft, SLASH_COMMANDS } from '@/feature/composer/composerTypes';
import { useControlPlaneClient } from '@/hook/useControlPlaneClient';
import { useAuthStore } from '@/store/authStore';
import { useLayoutStore } from '@/store/layoutStore';
import { ControlPlaneApiError } from '@/type/controlPlane';
import {
  clearPendingSend,
  ConversationSnapshot,
  pendingMessage,
  pendingSendKey,
  ConversationOptions,
  defaultRoute,
  conversationSendError,
  routeSelection,
} from './conversationTypes';

const labels: Record<string, string> = {
  queued: 'Aguardando envio',
  running: 'Agente trabalhando…',
  stopping: 'Interrompendo…',
  completed: 'Resposta concluída',
  failed: 'Não foi possível concluir',
  cancelled: 'Interrompido',
};
// In an existing chat, workflow changes require the header's revisioned save.
const conversationCommands = SLASH_COMMANDS.filter((item) => item.command !== '/swarm');

export function ConversationPage({ conversationId }: { conversationId: string }) {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();
  const token = useAuthStore((s) => s.token);
  const lock = useAuthStore((s) => s.lock);
  const queryKey = ['control-plane', 'conversation', conversationId];
  const snapshot = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      client.request<ConversationSnapshot>(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}`,
        { signal },
      ),
    refetchInterval: 2500,
    retry: false,
  });
  const [draft, setDraft] = useState('');
  const [attachments, setAttachments] = useState<AttachmentItemView[]>([]);
  const [sending, setSending] = useState(false);
  const [cancelling, setCancelling] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [optionsDraft, setOptionsDraft] = useState<ConversationOptions | null>(null);
  const [section, setSection] = useState<SettingsSection>('model');
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [routeReady, setRouteReady] = useState(true);
  const [savingRoute, setSavingRoute] = useState(false);
  const sendingRef = useRef(false);
  const cursorRef = useRef(0);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const errorRef = useRef<HTMLDivElement>(null);
  const pageRef = useRef<HTMLDivElement>(null);
  const transcriptRef = useRef<HTMLDivElement>(null);
  const followOutputRef = useRef(true);
  const [historyAboveEnd, setHistoryAboveEnd] = useState(false);
  const renderedSeqRef = useRef<number | null>(null);
  const data = snapshot.data;
  useRouteCatalogWarmup(data?.route);
  const dataId = data?.id;
  const dataTitle = data?.title;
  const lastSeq = data?.last_seq;
  cursorRef.current = lastSeq ?? 0;

  useEffect(() => {
    if (dataId && dataTitle !== undefined) {
      document.title = `${dataTitle} · Hydra`;
      const layout = useLayoutStore.getState();
      const matching = Object.values(layout.tabs).filter(
        (t) => t.runId === dataId && t.title !== dataTitle,
      );
      if (matching.length)
        useLayoutStore.setState({
          tabs: Object.fromEntries(
            Object.entries(layout.tabs).map(([id, tab]) => [
              id,
              tab.runId === dataId ? { ...tab, title: dataTitle } : tab,
            ]),
          ),
        });
    }
  }, [dataId, dataTitle]);
  useEffect(() => {
    if (error) errorRef.current?.focus({ preventScroll: true });
  }, [error]);
  useEffect(() => {
    const container = transcriptRef.current;
    if (!container) return;
    const onScroll = () => {
      followOutputRef.current =
        container.scrollHeight - container.scrollTop - container.clientHeight < 160;
      setHistoryAboveEnd(!followOutputRef.current);
    };
    container.addEventListener('scroll', onScroll, { passive: true });
    return () => container.removeEventListener('scroll', onScroll);
  }, [dataId]);
  useEffect(() => {
    const transcript = transcriptRef.current;
    if (
      transcript &&
      lastSeq !== undefined &&
      renderedSeqRef.current !== lastSeq &&
      followOutputRef.current
    ) {
      transcript.scrollTop = transcript.scrollHeight;
    }
    if (lastSeq !== undefined) renderedSeqRef.current = lastSeq;
  }, [lastSeq]);
  useEffect(() => {
    const controller = new AbortController();
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    const refresh = () => {
      if (!refreshTimer)
        refreshTimer = setTimeout(() => {
          refreshTimer = undefined;
          void queryClient.invalidateQueries(
            {
              queryKey: ['control-plane', 'conversation', conversationId],
            },
            { cancelRefetch: false },
          );
        }, 100);
    };
    async function connect() {
      while (!controller.signal.aborted) {
        try {
          const response = await fetch(
            `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/events`,
            {
              headers: {
                Authorization: `Bearer ${token}`,
                'Last-Event-ID': String(cursorRef.current),
              },
              signal: controller.signal,
            },
          );
          if (response.status === 401) {
            lock('Conecte-se novamente para continuar a conversa.');
            return;
          }
          if (!response.ok || !response.body) throw new Error('stream');
          setConnected(true);
          refresh();
          const reader = response.body.getReader();
          const decoder = new TextDecoder();
          const parser = createParser((event) => {
            if (event.type === 'event') refresh();
          });
          try {
            while (!controller.signal.aborted) {
              const { done, value } = await reader.read();
              if (done) break;
              parser.feed(decoder.decode(value, { stream: true }));
            }
          } finally {
            reader.releaseLock();
          }
        } catch {
          /* The durable snapshot remains visible during reconnect. */
        }
        if (!controller.signal.aborted) {
          setConnected(false);
          await new Promise<void>((resolve) => {
            const finish = () => {
              clearTimeout(timer);
              controller.signal.removeEventListener('abort', finish);
              resolve();
            };
            const timer = setTimeout(finish, 1000);
            controller.signal.addEventListener('abort', finish, { once: true });
          });
        }
      }
    }
    void connect();
    return () => {
      controller.abort();
      if (refreshTimer) clearTimeout(refreshTimer);
    };
  }, [conversationId, token, queryClient, lock]);

  async function send(job?: { plan: true } | { attempt: string }) {
    if (sendingRef.current || !data || (!job && !draft.trim())) return;
    const content = job
      ? 'plan' in job
        ? 'Execute o plano aprovado acima. Faça as alterações e rode as verificações do plano.'
        : 'Retome a tarefa interrompida usando os arquivos recuperados. Revise o estado atual e conclua as verificações.'
      : draft.trim();
    const files = job ? [] : attachments;
    const slot = job ? `${conversationId}:${'plan' in job ? 'plan' : job.attempt}` : conversationId;
    sendingRef.current = true;
    setSending(true);
    setError(null);
    const payload = {
      content,
      expected_last_seq: data.last_seq,
      draft_session_id: conversationId,
      ...(job && ('plan' in job ? { execute_plan: true } : { recover_attempt_id: job.attempt })),
      attachment_ids: files.map((a) => a.attachment_id).filter(Boolean),
      ...(data.route_revision !== undefined
        ? { expected_route_revision: data.route_revision }
        : {}),
    };
    try {
      if (files.some((a) => !['local_ready', 'transferred'].includes(a.status)))
        throw new Error('Aguarde os anexos ou remova os que falharam.');
      const accepted = await client.request<{ turn_id: string; seq: number }>(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/messages`,
        { method: 'POST', body: pendingMessage(slot, payload) },
      );
      if (useLayoutStore.getState().promptHistoryEnabled)
        rememberPrompt(conversationId, payload.content);
      followOutputRef.current = true;
      if (!job) {
        setDraft('');
        setAttachments([]);
        clearComposerDraft(conversationId);
      }
      clearPendingSend(slot);
      // A persisted send is usable immediately. An overlapping background read
      // must neither keep the composer disabled nor hide the accepted message.
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData<ConversationSnapshot>(queryKey, (previous) => {
        if (!previous || previous.turns.some((t) => t.id === accepted.turn_id)) return previous;
        return {
          ...previous,
          last_seq: Math.max(previous.last_seq, accepted.seq),
          turns: [
            ...previous.turns,
            {
              id: accepted.turn_id,
              ordinal: previous.turns.length + 1,
              content: payload.content,
              response: '',
              state: 'queued',
              error: null,
              diff: '',
              attachments: files.map((a) => ({
                filename: a.filename,
                attachment_id: a.attachment_id!,
              })),
              access_mode: job ? 'workspace-write' : previous.access_mode,
              route: previous.route,
              route_revision: previous.route_revision,
              execution_mode: previous.execution_mode === 'swarm' && !job ? 'swarm' : 'single',
            },
          ],
        };
      });
      void snapshot.refetch({ cancelRefetch: false });
      requestAnimationFrame(() => pageRef.current?.querySelector('textarea')?.focus());
    } catch (err) {
      if (err instanceof ControlPlaneApiError && err.status === 409) clearPendingSend(slot);
      setError(conversationSendError(err, files.length > 0));
      void snapshot.refetch();
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  }

  async function cancel(turnId: string) {
    setCancelling(turnId);
    setError(null);
    try {
      await client.request(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turnId)}/cancel`,
        { method: 'POST' },
      );
      await snapshot.refetch();
      requestAnimationFrame(() => pageRef.current?.querySelector('textarea')?.focus());
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Não foi possível interromper. Tente novamente.',
      );
    } finally {
      setCancelling(null);
    }
  }

  const options: ConversationOptions | null = data
    ? {
        route: data.route ?? defaultRoute(data.executor === 'claude' ? 'claude' : 'codex'),
        access_mode: data.access_mode,
        execution_mode: data.execution_mode ?? 'single',
        auto_route: data.auto_route ?? false,
      }
    : null;
  function openSettings(target: SettingsSection) {
    if (!options) return;
    setOptionsDraft(options);
    setRouteReady(options.route.connection_mode === 'direct');
    setSettingsError(null);
    setSection(target);
  }

  async function saveRoute() {
    if (!data || !optionsDraft || (section === 'model' && !routeReady) || savingRoute) return;
    setSavingRoute(true);
    setSettingsError(null);
    const body = {
      ...optionsDraft,
      route: routeSelection(optionsDraft.route),
      expected_revision: data.route_revision ?? 0,
    };
    try {
      await client.request(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/route`,
        {
          method: 'PATCH',
          body: { ...body, idempotency_key: pendingSendKey(`route:${conversationId}`, body) },
        },
      );
      clearPendingSend(`route:${conversationId}`);
      await snapshot.refetch();
      setOptionsDraft(null);
    } catch (err) {
      setSettingsError(
        err instanceof Error ? err.message : 'Não foi possível mudar a configuração.',
      );
      void snapshot.refetch();
    } finally {
      setSavingRoute(false);
    }
  }

  if (!data)
    return (
      <div className="p-6">
        <h1 className="mb-3 text-xl font-semibold">Conversa</h1>
        {snapshot.isError ? (
          <div role="alert">
            Não foi possível abrir a conversa.{' '}
            <button className="min-h-11 underline" onClick={() => void snapshot.refetch()}>
              Tentar novamente
            </button>
          </div>
        ) : (
          <p role="status">Carregando conversa…</p>
        )}
      </div>
    );
  const hasPendingTurn = data.turns.some((turn) => turn.state === 'queued');
  const active = data.turns.find((t) => t.state === 'running' || t.state === 'stopping');
  const latestDiff = data.turns.findLast(
    (t) => t.diff && (t.access_mode ?? data.access_mode) === 'workspace-write',
  )?.id;
  const latestTurn = data.turns.at(-1)?.id;
  const idle = !active && !hasPendingTurn && !sending;

  return (
    <div ref={pageRef} className="conversation-page" data-testid="conversation-page">
      <header className="conversation-header">
        <div>
          {data.project_name && <p>{data.project_name}</p>}
          <h1 ref={headingRef} tabIndex={-1}>
            {data.title}
          </h1>
        </div>
        <Link
          className="chat-text-button"
          to={`/agentes?chat=${encodeURIComponent(conversationId)}`}
        >
          <Network size={16} aria-hidden="true" />
          Ver agentes
        </Link>
      </header>
      <div ref={transcriptRef} className="chat-transcript" data-testid="chat-transcript">
        <div className="chat-transcript-inner">
          {!connected && (
            <p role="status" className="mt-2 text-sm text-[#D1D1D1]">
              Reconectando… Suas mensagens estão salvas.
            </p>
          )}
          {data.legacy_run_id && (
            <Link
              className="mt-2 inline-block min-h-11 py-2 underline"
              to={`/chat/${data.legacy_run_id}`}
            >
              Ver execução anterior
            </Link>
          )}
          <section aria-label="Mensagens da conversa">
            {data.turns.map((turn) => {
              const effectiveRoute = turn.effective_route ?? turn.route;
              const access = turn.access_mode ?? data.access_mode;
              const events = data.tools.filter((event) => event.turn_id === turn.id);
              const timeout =
                turn.state === 'failed' &&
                (/timeout/.test(turn.context_checkpoint?.failure_code ?? '') ||
                  /limite de [0-9]+ segundos|tempo esgotado/i.test(turn.error ?? ''));
              return (
                <section
                  key={turn.id}
                  data-testid={`conversation-turn-${turn.ordinal}`}
                  className="chat-turn"
                >
                  <div className="chat-user">
                    <h2 className="mb-1 text-sm font-semibold text-[#D1D1D1]">Você</h2>
                    <p className="whitespace-pre-wrap break-words">{turn.content}</p>
                    {turn.attachments.map((a) => (
                      <p className="mt-2 break-words text-sm text-[#D1D1D1]" key={a.attachment_id}>
                        Anexo: {a.filename}
                      </p>
                    ))}
                  </div>
                  <div className="chat-assistant">
                    <div className="chat-turn-model">
                      <h2>
                        <ModelIdentity
                          identity={turn.identity}
                          route={effectiveRoute}
                          pending={turn.state === 'running' || turn.state === 'queued'}
                        />
                      </h2>
                      <span>
                        <EffortMetadata identity={turn.identity} route={effectiveRoute} />
                      </span>
                    </div>
                    <details className="chat-route-detail">
                      <summary>
                        {effectiveRoute?.connection_mode === 'omniroute'
                          ? `OmniRoute · ${effectiveRoute.target_ref}`
                          : (effectiveRoute?.executor ?? data.executor) === 'codex'
                            ? 'Codex direto'
                            : 'Claude Code direto'}
                      </summary>
                      <p>
                        {turn.identity
                          ? turn.identity.source.startsWith('omniroute')
                            ? 'Modelo informado pelo OmniRoute'
                            : 'Modelo registrado pelo agente'
                          : effectiveRoute?.target_kind === 'model' && effectiveRoute.target_ref
                            ? 'Modelo selecionado para este pedido. O agente ainda não informou o modelo executado.'
                            : 'A rota ainda não informou o modelo executado.'}
                      </p>
                      {turn.context_checkpoint?.route_reason && (
                        <p>{turn.context_checkpoint.route_reason}</p>
                      )}
                      {turn.context_checkpoint?.execution?.identities &&
                        turn.context_checkpoint.execution.identities.length > 1 && (
                          <ul aria-label="Modelos informados durante o pedido">
                            {turn.context_checkpoint.execution.identities.map((identity, index) => (
                              <li key={`${identity.model}-${index}`}>
                                <ModelIdentity identity={identity} />
                              </li>
                            ))}
                          </ul>
                        )}
                    </details>
                    <CoordinationPanel turn={turn} />
                    <ConversationActivity
                      conversationId={conversationId}
                      turn={turn}
                      events={events}
                      onExtend={() => void snapshot.refetch({ cancelRefetch: false })}
                    />
                    {turn.response && (
                      <div data-testid="agent-response">
                        <MarkdownSafeView markdown={turn.response} bare />
                      </div>
                    )}
                    <div className="mt-3 flex flex-wrap items-center gap-3">
                      <p role="status" className="text-sm text-[#D1D1D1]">
                        {timeout ? 'Tempo esgotado' : labels[turn.state]}
                      </p>
                      {['queued', 'running', 'stopping'].includes(turn.state) && (
                        <button
                          className="inline-flex min-h-11 items-center gap-2 rounded-lg border border-[#666] px-3 text-sm"
                          disabled={turn.state === 'stopping' || cancelling === turn.id}
                          onClick={() => void cancel(turn.id)}
                        >
                          <Square size={14} aria-hidden="true" />
                          {turn.state === 'queued'
                            ? 'Cancelar envio'
                            : turn.state === 'stopping'
                              ? 'Interrompendo…'
                              : 'Parar'}
                        </button>
                      )}
                    </div>
                    {turn.error && (
                      <p
                        role="alert"
                        className="mt-2 whitespace-pre-wrap break-words text-sm text-[#FCA5A5]"
                      >
                        {turn.error}
                      </p>
                    )}
                    {turn.coordination?.run_id && ['failed', 'cancelled'].includes(turn.state) && (
                      <ConversationRecovery
                        conversationId={conversationId}
                        turnId={turn.id}
                        allowResume={idle && turn.id === latestTurn}
                        resume={(attempt) => void send({ attempt })}
                      />
                    )}
                    {turn.id === latestTurn &&
                      idle &&
                      turn.state === 'completed' &&
                      access === 'read-only' &&
                      turn.response &&
                      (turn.coordination?.plan ||
                        turn.coordination?.native_tasks?.length ||
                        /planej|plano|proponha/i.test(turn.content)) && (
                        <button
                          type="button"
                          className="chat-save mt-3"
                          onClick={() => void send({ plan: true })}
                        >
                          Executar plano
                        </button>
                      )}
                    {turn.diff && access === 'workspace-write' && (
                      <section className="chat-result" aria-label="Alterações da conversa">
                        <h3>Alterações na cópia</h3>
                        {turn.state !== 'completed' && (
                          <p className="chat-activity">Esta execução deixou alterações parciais.</p>
                        )}
                        {turn.id === latestDiff && !active && !hasPendingTurn && (
                          <div className="flex flex-wrap items-center gap-2">
                            <ApplyConversationChanges conversationId={conversationId} inline />
                            <Link
                              className="chat-text-button"
                              to={`/workspace?chat=${encodeURIComponent(conversationId)}`}
                            >
                              Revisar arquivos
                            </Link>
                            <button
                              type="button"
                              className="chat-text-button"
                              onClick={() => pageRef.current?.querySelector('textarea')?.focus()}
                            >
                              Pedir ajustes
                            </button>
                          </div>
                        )}
                        <details>
                          <summary>Ver comparação</summary>
                          <pre>{turn.diff}</pre>
                        </details>
                      </section>
                    )}
                    {access === 'direct-write' && (
                      <p className="chat-access-caption">
                        Edição direta na pasta {data.project_name ?? 'selecionada'}.
                      </p>
                    )}
                  </div>
                </section>
              );
            })}
          </section>
        </div>
      </div>
      <div className="chat-dock">
        {historyAboveEnd && (
          <div className="chat-dock-inner flex justify-end">
            <button
              type="button"
              className="chat-text-button"
              onClick={() => {
                const transcript = transcriptRef.current;
                if (!transcript) return;
                followOutputRef.current = true;
                transcript.scrollTop = transcript.scrollHeight;
                setHistoryAboveEnd(false);
                pageRef.current?.querySelector('textarea')?.focus({ preventScroll: true });
              }}
            >
              <ChevronDown size={16} aria-hidden="true" />
              Ir para a última mensagem
            </button>
          </div>
        )}
        <div className="chat-dock-inner chat-composer">
          {active && (
            <p className="mb-3 text-sm text-[#D1D1D1]">
              Você pode enviar outra mensagem. Ela será respondida em seguida.
            </p>
          )}
          <AttachmentDropzone
            sessionId={conversationId}
            workspaceId={data.project_id}
            hostId="local"
            attachments={attachments}
            onAttachmentsChange={setAttachments}
            compact
          >
            {(attachControl) => (
              <PromptComposer
                draft={draft}
                onDraftChange={setDraft}
                sessionKey={conversationId}
                completion={contextualSuggestion(data)}
                hideModeSelector
                toolbarStart={
                  <>
                    {data.route_revision !== undefined && options && (
                      <ConversationControls
                        options={options}
                        onOpen={openSettings}
                        disabled={sending}
                      />
                    )}
                    {attachControl}
                  </>
                }
                slashCommands={conversationCommands}
                textareaAriaLabel="Sua mensagem"
                placeholder="Continue a conversa…"
                onSubmit={() => void send()}
                isSubmitting={sending}
                submitLabel="Enviar"
                renderAttachControl={null}
                renderDictationControl={
                  <details className="text-sm text-[#D1D1D1]">
                    <summary className="flex min-h-8 cursor-pointer items-center px-2 [@media(pointer:coarse)]:min-h-[44px]">
                      Ditado por voz
                    </summary>
                    <DictationControl
                      onInsertTranscript={(text) =>
                        setDraft((current) =>
                          current.trim() ? `${current.trimEnd()} ${text.trim()}` : text.trim(),
                        )
                      }
                    />
                  </details>
                }
              />
            )}
          </AttachmentDropzone>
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
        </div>
      </div>
      {optionsDraft && (
        <ConversationSettings
          section={section}
          options={optionsDraft}
          onChange={setOptionsDraft}
          onSection={setSection}
          path={data.project_root}
          ready={routeReady}
          onReadyChange={setRouteReady}
          saving={savingRoute}
          onSave={() => void saveRoute()}
          onClose={() => setOptionsDraft(null)}
          saveLabel="Usar nos próximos envios"
          error={settingsError}
        />
      )}
    </div>
  );
}
