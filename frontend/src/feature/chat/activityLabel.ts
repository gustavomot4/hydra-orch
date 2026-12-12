import type { ConversationActivityEvent } from './conversationTypes';

export function activityLabel(event: ConversationActivityEvent) {
  const p = event.payload;
  if (event.type === 'coordinator.phase') return p.message ?? 'Preparando o pedido';
  if (event.type === 'conversation.recovered')
    return `Recuperou ${p.files?.length ?? 0} arquivos da cópia`;
  if (event.type === 'agent.update' || event.type === 'agent.summary') return p.text ?? '';
  const live = event.type === 'tool.started';
  if (event.type === 'tool.permission_denied') return 'A ferramenta exige permissão';
  const target = p.paths?.join(', ');
  if (p.failed || (p.exit_code !== undefined && p.exit_code !== 0))
    return `Falha em ${target || p.tool || 'ferramenta'}`;
  if (p.action === 'read') return `${live ? 'Lendo' : 'Leu'} ${target || 'arquivo'}`;
  if (p.action === 'edit' || p.tool === 'file_change')
    return `${live ? 'Editando' : 'Editou'} ${target || 'arquivos'}`;
  if (p.action === 'search' || p.tool === 'web_search')
    return live ? 'Pesquisando' : 'Pesquisa concluída';
  if (p.tool === 'command_execution' || p.tool === 'Bash')
    return live ? 'Executando comando' : 'Executou comando';
  return p.tool ? `${live ? 'Usando' : 'Usou'} ${p.tool}` : 'Atividade do agente';
}
