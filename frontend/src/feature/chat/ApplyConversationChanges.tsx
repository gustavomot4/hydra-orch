import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useControlPlaneClient } from '@/hook/useControlPlaneClient';
import { ControlPlaneApiError } from '@/type/controlPlane';
import { ChatDialog } from './ChatDialog';

interface ApplyResult {
  status: 'applied' | 'noop';
  applied_files: string[];
  deleted_files: string[];
}

export function ApplyConversationChanges({
  conversationId,
  projectName,
  inline = false,
}: {
  conversationId: string;
  projectName?: string;
  inline?: boolean;
}) {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const changeKey = ['control-plane', 'conversation-changes', conversationId];
  const changes = useQuery({
    queryKey: changeKey,
    queryFn: ({ signal }) =>
      client.request<{
        agent_added: string[];
        agent_modified: string[];
        agent_deleted: string[];
        conflicts: string[];
      }>(`/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/changes`, {
        signal,
      }),
    enabled: inline,
    retry: false,
  });
  const pending =
    changes.data &&
    changes.data.agent_added.length +
      changes.data.agent_modified.length +
      changes.data.agent_deleted.length;
  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({
        queryKey: ['control-plane', 'conversation', conversationId],
      }),
      queryClient.invalidateQueries({ queryKey: changeKey }),
    ]);
  };
  const discard = useMutation({
    mutationFn: () =>
      client.request<{ discarded_files: string[] }>(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/discard`,
        { method: 'POST' },
      ),
    onSuccess: async () => {
      await refresh();
      setConfirmDiscard(false);
    },
  });
  const apply = useMutation({
    mutationFn: (force: boolean) =>
      client.request<ApplyResult>(
        `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/apply`,
        {
          method: 'POST',
          body: { force },
        },
      ),
    onSuccess: refresh,
  });
  const conflicts =
    apply.error instanceof ControlPlaneApiError &&
    apply.error.payload.code === 'workspace_sync_conflict'
      ? apply.error.payload.conflicts
      : changes.data?.conflicts;
  const count = apply.data ? apply.data.applied_files.length + apply.data.deleted_files.length : 0;

  return (
    <div className="my-2 space-y-2">
      {(!inline || pending !== 0) && (
        <button
          type="button"
          className="chat-text-button chat-primary-action"
          disabled={
            apply.isPending ||
            discard.isPending ||
            Boolean(inline && (changes.isPending || changes.isError || conflicts?.length))
          }
          onClick={() => apply.mutate(false)}
        >
          {apply.isPending ? 'Aplicando…' : inline ? 'Aceitar tudo' : 'Aplicar ao projeto'}
        </button>
      )}
      {inline && changes.isSuccess && !apply.isSuccess && (
        <p role="status">
          {pending
            ? `${pending} ${pending === 1 ? 'arquivo pendente' : 'arquivos pendentes'}`
            : 'Nenhuma alteração pendente'}
        </p>
      )}
      {inline && Boolean(pending) && (
        <button
          type="button"
          className="chat-text-button underline"
          disabled={apply.isPending || discard.isPending}
          onClick={() => {
            discard.reset();
            setConfirmDiscard(true);
          }}
        >
          Descartar alterações
        </button>
      )}
      {discard.isSuccess && <p role="status">Alterações descartadas da cópia.</p>}
      {confirmDiscard && (
        <ChatDialog
          title="Descartar alterações da cópia?"
          open
          onOpenChange={(open) => {
            if (!open && !discard.isPending) setConfirmDiscard(false);
          }}
          description={`Essa ação restaura ${pending ?? 0} arquivo(s) na cópia desta conversa.`}
        >
          {discard.isError && <p role="alert">{discard.error.message}</p>}
          <div className="chat-setting-actions">
            <button
              type="button"
              className="chat-text-button"
              disabled={discard.isPending}
              onClick={() => setConfirmDiscard(false)}
            >
              Manter alterações
            </button>
            <button
              type="button"
              className="chat-save"
              disabled={discard.isPending}
              onClick={() => discard.mutate()}
            >
              {discard.isPending ? 'Descartando…' : 'Descartar alterações'}
            </button>
          </div>
        </ChatDialog>
      )}
      {inline && changes.isError && <p role="alert">{changes.error.message}</p>}
      {projectName && <p className="text-sm text-[var(--text-muted)]">Destino: {projectName}</p>}
      {apply.isSuccess && (
        <p role="status">
          {count
            ? `Alterações aplicadas ao projeto original (${count} ${count === 1 ? 'arquivo' : 'arquivos'}).`
            : 'O projeto já está atualizado.'}
        </p>
      )}
      {apply.isError && <p role="alert">{apply.error.message}</p>}
      {inline && Boolean(conflicts?.length) && (
        <p role="status">Há alterações locais em conflito. Abra Revisar arquivos.</p>
      )}
      {!inline && Boolean(conflicts?.length) && (
        <>
          <ul className="list-disc break-words pl-6">
            {conflicts?.map((file) => (
              <li key={file}>{file}</li>
            ))}
          </ul>
          <p>A aplicação forçada substitui as mudanças locais nesses arquivos.</p>
          <button type="button" className="chat-text-button" onClick={() => apply.mutate(true)}>
            Sobrescrever conflitos e aplicar
          </button>
        </>
      )}
    </div>
  );
}
