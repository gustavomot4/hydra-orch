import { effortLabel, type ConversationRoute, type ReportedModel } from './conversationTypes';
import openai from './brand/openai.png';
import anthropic from './brand/anthropic.svg';
import alibabaCloud from './brand/alibabacloud.svg';
import deepseek from './brand/deepseek.svg';
import meta from './brand/meta.svg';
import mistral from './brand/mistralai.svg';
import google from './brand/google.png';
import spacexsi from './brand/spacexsi.svg';

const companies: Record<string, { name: string; mark?: string }> = {
  openai: { name: 'OpenAI', mark: openai },
  anthropic: { name: 'Anthropic', mark: anthropic },
  google: { name: 'Google', mark: google },
  alibaba: { name: 'Alibaba Cloud', mark: alibabaCloud },
  deepseek: { name: 'DeepSeek', mark: deepseek },
  meta: { name: 'Meta', mark: meta },
  mistral: { name: 'Mistral AI', mark: mistral },
  xai: { name: 'SpaceX Super Intelligence', mark: spacexsi },
};

function modelCompany(value: string, executor?: ConversationRoute['executor']) {
  const leaf = value.toLowerCase().split('/').pop() ?? '';
  if (/^(gpt-|o[1-9](?:-|$)|codex-)/.test(leaf)) return 'openai';
  if (
    leaf.startsWith('claude-') ||
    (executor === 'claude' && ['sonnet', 'opus', 'haiku'].includes(leaf))
  )
    return 'anthropic';
  if (leaf.startsWith('gemini-')) return 'google';
  if (leaf.startsWith('deepseek-')) return 'deepseek';
  if (/^qwen[0-9.-]/.test(leaf)) return 'alibaba';
  if (/^llama[0-9.-]/.test(leaf)) return 'meta';
  if (leaf.startsWith('grok-')) return 'xai';
  if (/^(mistral|codestral|devstral)-/.test(leaf)) return 'mistral';
  return null;
}

function selectedIdentity(route?: ConversationRoute | null): ReportedModel | null {
  if (!route?.target_ref || route.target_kind === 'combo') return null;
  return {
    model: route.target_ref,
    company: modelCompany(
      route.target_ref,
      route.connection_mode === 'direct' ? route.executor : undefined,
    ),
    source: 'selection',
  };
}

export function ModelIdentity({
  identity,
  route,
  pending = false,
  label,
}: {
  identity?: ReportedModel | null;
  route?: ConversationRoute | null;
  pending?: boolean;
  label?: string;
}) {
  const displayed = identity ?? selectedIdentity(route);
  if (!displayed) {
    return (
      <span className="text-[var(--text-muted)]">
        {pending ? 'Aguardando o modelo' : 'Modelo não informado'}
      </span>
    );
  }
  const companyId = displayed.company || modelCompany(displayed.model);
  const company = companyId ? companies[companyId] : undefined;
  return (
    <span className="inline-flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 break-words [overflow-wrap:anywhere]">
      {company?.mark && (
        <img
          src={company.mark}
          alt=""
          className="h-[1.125em] w-[1.125em] shrink-0 object-contain"
        />
      )}
      <span className="font-semibold">{label ?? displayed.model}</span>
      {company && <span className="text-[var(--text-muted)]">{company.name}</span>}
    </span>
  );
}

export function EffortMetadata({
  identity,
  route,
}: {
  identity?: ReportedModel | null;
  route?: ConversationRoute | null;
}) {
  const requested = route?.effort;
  if (identity?.effort) {
    return (
      <span>
        Esforço {effortLabel(identity.effort).toLowerCase()}
        {requested && requested !== identity.effort
          ? ` · solicitado ${effortLabel(requested).toLowerCase()}`
          : ''}
      </span>
    );
  }
  return (
    <span>
      {requested ? `Esforço solicitado · ${effortLabel(requested)}` : 'Esforço não informado'}
    </span>
  );
}
