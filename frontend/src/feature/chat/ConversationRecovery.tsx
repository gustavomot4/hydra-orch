import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useControlPlaneClient } from '@/hook/useControlPlaneClient';
import { DiffViewer } from '@/feature/artifact/DiffViewer';

interface PreservedAttempt {
  attempt_id: string;
  title: string;
  files: string[];
  diff?: string;
}

export function ConversationRecovery({
  conversationId,
  turnId,
  allowResume,
  resume,
}: {
  conversationId: string;
  turnId: string;
  allowResume: boolean;
  resume: (attempt: string) => void;
}) {
  const client = useControlPlaneClient();
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState<{ attempt_id: string; path: string } | null>(null);
  const endpoint = `/v1/control-plane/conversations/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turnId)}/recovery`;
  const key = ['control-plane', 'conversation-recovery', conversationId, turnId];
  const attempts = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => client.request<{ attempts: PreservedAttempt[] }>(endpoint, { signal }),
    enabled: open,
    retry: false,
  });
  const diff = useQuery({
    queryKey: [...key, selected],
    queryFn: ({ signal }) =>
      client.request<{ attempts: PreservedAttempt[] }>(
        `${endpoint}?${new URLSearchParams(selected!)}`,
        { signal },
      ),
    enabled: open && Boolean(selected),
    retry: false,
  });
  return (
    <details className="chat-recovery" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>Arquivos preservados</summary>
      {open && attempts.isPending && <p role="status">Procurando alterações na cópia…</p>}
      {attempts.isError && <p role="alert">{attempts.error.message}</p>}
      {attempts.data?.attempts.length === 0 && (
        <p>
          Não há alterações disponíveis para recuperar nesta tentativa. Os registros da execução
          continuam acessíveis.
        </p>
      )}
      {attempts.data?.attempts.map((entry) => (
        <section key={entry.attempt_id} className="chat-recovery-attempt">
          <h3>{entry.title}</h3>
          <ul>
            {entry.files.map((file) => (
              <li key={file}>
                <button
                  type="button"
                  className="chat-text-button"
                  aria-pressed={selected?.attempt_id === entry.attempt_id && selected.path === file}
                  onClick={() => setSelected({ attempt_id: entry.attempt_id, path: file })}
                >
                  {file}
                </button>
              </li>
            ))}
          </ul>
          {selected?.attempt_id === entry.attempt_id && diff.isPending && (
            <p role="status">Carregando comparação…</p>
          )}
          {selected?.attempt_id === entry.attempt_id && diff.isError && (
            <p role="alert">{diff.error.message}</p>
          )}
          {selected?.attempt_id === entry.attempt_id && diff.data?.attempts[0]?.diff && (
            <DiffViewer diffText={diff.data.attempts[0].diff} filePath={selected.path} />
          )}
          <p className="text-sm text-[var(--text-muted)]">
            Arquivos parciais. A validação pode estar incompleta.
          </p>
          {allowResume && (
            <button type="button" className="chat-save" onClick={() => resume(entry.attempt_id)}>
              Retomar na cópia
            </button>
          )}
        </section>
      ))}
    </details>
  );
}
