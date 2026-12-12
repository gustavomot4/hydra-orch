import { useId } from 'react';
import { ExecutionMode } from './conversationTypes';
export type { ExecutionMode } from './conversationTypes';

export function ConversationWorkflow({
  mode,
  automatic,
  onChange,
  disabled = false,
  direct = false,
}: {
  mode: ExecutionMode;
  automatic: boolean;
  onChange: (mode: ExecutionMode, automatic: boolean) => void;
  disabled?: boolean;
  direct?: boolean;
}) {
  const group = useId();
  return (
    <fieldset disabled={disabled} className="my-3 space-y-2 text-sm text-[#D1D1D1]">
      <legend className="mb-1 font-semibold text-[#E8E8E8]">Coordenação</legend>
      {(
        [
          ['auto', 'Automático'],
          ['single', 'Um agente'],
          ['swarm', 'Equipe de agentes'],
        ] as const
      ).map(([option, label]) => (
        <label key={option} className="flex min-h-11 cursor-pointer items-center gap-3">
          <input
            type="radio"
            name={group}
            className="h-6 w-6"
            checked={mode === option}
            disabled={direct && option === 'swarm'}
            onChange={() => onChange(option, automatic)}
          />
          {label}
        </label>
      ))}
      <p>
        {direct
          ? 'Editar direto usa um agente por pedido.'
          : 'No automático, o Hydra usa uma equipe quando o pedido indica tarefas independentes.'}
      </p>
      <label className="flex min-h-11 cursor-pointer items-center gap-3">
        <input
          type="checkbox"
          className="h-6 w-6 shrink-0"
          checked={automatic}
          onChange={(event) => onChange(mode, event.target.checked)}
        />
        Escolher modelo automaticamente
      </label>
      {automatic && (
        <p>O Hydra avalia as capacidades e a cota conhecida dentro da conexão selecionada.</p>
      )}
    </fieldset>
  );
}
