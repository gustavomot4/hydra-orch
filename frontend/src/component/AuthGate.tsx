import { FormEvent, useState, useEffect, useCallback } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Eye, EyeOff, KeyRound, Lock, ShieldCheck } from 'lucide-react';
import { HydraSculpture } from '@/component/HydraSculpture';
import { createControlPlaneClient } from '@/hook/useControlPlaneClient';
import { useAuthStore } from '@/store/authStore';
import { ControlPlaneApiError } from '@/type/controlPlane';

const BOOTSTRAP_NONCE_STORAGE_KEY = 'hydra_desktop_bootstrap_nonce';

function consumeBootstrapNonce(): string {
  if (typeof window === 'undefined') {
    return '';
  }
  const rawHash = window.location.hash.replace(/^#/, '');
  if (rawHash) {
    const params = new URLSearchParams(rawHash);
    const fromHash = params.get('bootstrap_nonce')?.trim() ?? '';
    if (fromHash) {
      params.delete('bootstrap_nonce');
      const nextHash = params.toString();
      window.history.replaceState(
        null,
        '',
        `${window.location.pathname}${window.location.search}${nextHash ? `#${nextHash}` : ''}`,
      );
      try {
        window.sessionStorage.setItem(BOOTSTRAP_NONCE_STORAGE_KEY, fromHash);
      } catch {
        // Ignore storage quota errors and return in-memory nonce directly.
      }
      return fromHash;
    }
  }
  try {
    return window.sessionStorage.getItem(BOOTSTRAP_NONCE_STORAGE_KEY)?.trim() ?? '';
  } catch {
    return '';
  }
}

let attemptedDesktopSession = false;

export function AuthGate() {
  const queryClient = useQueryClient();
  const authError = useAuthStore((s) => s.authError);
  const status = useAuthStore((s) => s.status);
  const setAuthenticating = useAuthStore((s) => s.setAuthenticating);
  const authenticate = useAuthStore((s) => s.authenticate);
  const setAuthError = useAuthStore((s) => s.setAuthError);

  const [tokenInput, setTokenInput] = useState('');
  const [showToken, setShowToken] = useState(false);
  const [manual, setManual] = useState(false);
  const desktop = Boolean(document.querySelector('meta[name="hydra-desktop"]'));

  const isSubmitting = status === 'authenticating';
  const connectDesktop = useCallback(async () => {
    setAuthenticating();
    try {
      const nonce = consumeBootstrapNonce();
      const response = await fetch('/v1/launcher/session', {
        method: 'POST',
        headers: {
          'X-Hydra-Desktop': '1',
          'Content-Type': 'application/json',
          ...(nonce ? { 'X-Hydra-Bootstrap-Nonce': nonce } : {}),
        },
        body: JSON.stringify(nonce ? { nonce } : {}),
      });
      if (!response.ok)
        throw new Error('Clique em "Abrir Hydra" na janela do executável para autenticar esta aba.');
      try {
        window.sessionStorage.removeItem(BOOTSTRAP_NONCE_STORAGE_KEY);
      } catch {
        // Ignore sessionStorage cleanup error.
      }
      const session = (await response.json()) as { token: string };
      const bootstrap = await createControlPlaneClient(session.token).getBootstrap();
      queryClient.setQueryData(['control-plane', 'bootstrap', 'authenticated'], bootstrap);
      authenticate(session.token, 'operator');
    } catch (err) {
      setAuthError(
        err instanceof Error ? err.message : 'Não foi possível conectar ao Hydra. Tente novamente.',
      );
    }
  }, [authenticate, queryClient, setAuthError, setAuthenticating]);
  useEffect(() => {
    if (desktop && !attemptedDesktopSession) {
      attemptedDesktopSession = true;
      void connectDesktop();
    }
  }, [desktop, connectDesktop]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = tokenInput.trim();
    if (!trimmed) {
      setAuthError('Informe um token Bearer local válido para continuar.');
      return;
    }

    setAuthenticating();
    const probeClient = createControlPlaneClient(trimmed);
    try {
      const bootstrap = await probeClient.getBootstrap();
      queryClient.setQueryData(['control-plane', 'bootstrap', 'authenticated'], bootstrap);
      authenticate(trimmed, 'operator');
      setTokenInput('');
    } catch (err) {
      if (err instanceof ControlPlaneApiError) {
        if (err.status === 401 || err.status === 403) {
          setAuthError('Token Bearer recusado pelo Control Plane (HTTP 401).');
        } else {
          setAuthError(err.payload.message || `Erro ao validar token (${err.status}).`);
        }
      } else {
        setAuthError(
          'Não foi possível conectar ao servidor Control Plane (/v1/control-plane/bootstrap).',
        );
      }
    }
  }

  const heroShowcase = (
    <div className="auth-gate-visual">
      <HydraSculpture variant="hero" priority />
      <p className="auth-gate-caption">
        Orquestração resiliente de agentes: quando uma rota se rompe, novas frentes assumem sem
        perder o histórico.
      </p>
    </div>
  );

  if (desktop && !manual)
    return (
      <main className="auth-gate-page">
        <div className="auth-gate-grid">
          {heroShowcase}
          <section className="w-full space-y-4 rounded-2xl border border-[var(--border)] bg-[var(--bg-surface)] p-6">
            <h1 className="text-2xl font-semibold text-[var(--text-primary)]">Hydra</h1>
            <p className="text-sm text-[var(--text-muted)]">
              Seu espaço de trabalho neste computador.
            </p>
            {authError && (
              <p role="alert" className="text-sm text-[var(--status-error)]">
                {authError}
              </p>
            )}
            <button
              className="min-h-11 w-full rounded-lg bg-[var(--btn-primary-bg)] px-4 py-2 font-semibold text-[var(--btn-primary-text)] disabled:opacity-60"
              disabled={isSubmitting}
              onClick={() => void connectDesktop()}
            >
              {isSubmitting ? 'Conectando…' : 'Entrar no Hydra'}
            </button>
            <button
              className="min-h-11 text-sm text-[var(--text-muted)] underline"
              onClick={() => setManual(true)}
            >
              Conexão avançada
            </button>
          </section>
        </div>
      </main>
    );
  return (
    <main className="auth-gate-page">
      <div className="auth-gate-grid">
        {heroShowcase}
        <section
          aria-labelledby="auth-gate-title"
          className="w-full rounded-2xl border border-[var(--border)] bg-[var(--bg-surface)] p-6"
        >
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl border border-[var(--border)] bg-[var(--bg-rail)]">
              <Lock aria-hidden="true" className="h-5 w-5 text-[var(--accent)]" />
            </div>
            <div>
              <h1 id="auth-gate-title" className="text-base font-semibold text-[var(--text-primary)]">
                Hydra Control Plane
              </h1>
              <p className="text-xs text-[var(--text-muted)]">
                Autenticação local via token Bearer
              </p>
            </div>
          </div>

          <p className="mt-4 text-xs leading-relaxed text-[var(--text-muted)]">
            Insira o token configurado em{' '}
            <span className="font-mono text-[var(--text-primary)]">HYDRA_API_TOKEN</span>. O token é
            mantido apenas no{' '}
            <span className="font-mono text-[var(--text-primary)]">sessionStorage</span> desta aba e
            nunca é gravado na URL.
          </p>

          <form onSubmit={handleSubmit} className="mt-5 space-y-4" noValidate>
            <div>
              <label
                htmlFor="hydra-bearer-token-input"
                className="mb-1.5 block text-xs font-medium text-[var(--text-primary)]"
              >
                Token Bearer
              </label>
              <div className="relative flex items-center">
                <KeyRound
                  aria-hidden="true"
                  className="pointer-events-none absolute left-3 h-4 w-4 text-[var(--text-muted)]"
                />
                <input
                  id="hydra-bearer-token-input"
                  name="bearerToken"
                  type={showToken ? 'text' : 'password'}
                  value={tokenInput}
                  onChange={(e) => setTokenInput(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="Cole o token local do Hydra..."
                  disabled={isSubmitting}
                  className="min-h-11 w-full rounded-lg border border-[var(--border)] bg-[var(--bg-main)] py-2.5 pl-9 pr-11 font-mono text-xs text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:border-[var(--accent)] focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
                />
                <button
                  type="button"
                  onClick={() => setShowToken((prev) => !prev)}
                  aria-label={showToken ? 'Ocultar token' : 'Mostrar token'}
                  className="absolute right-1.5 flex min-h-9 min-w-9 items-center justify-center rounded p-1 text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px]"
                >
                  {showToken ? (
                    <EyeOff aria-hidden="true" className="h-4 w-4" />
                  ) : (
                    <Eye aria-hidden="true" className="h-4 w-4" />
                  )}
                </button>
              </div>
            </div>

            {authError ? (
              <div
                role="alert"
                className="rounded-lg border border-[var(--status-error)] bg-[var(--bg-main)] px-3 py-2 text-xs text-[var(--status-error)]"
              >
                {authError}
              </div>
            ) : null}

            <button
              type="submit"
              disabled={isSubmitting}
              className="flex min-h-11 w-full items-center justify-center gap-2 rounded-lg bg-[var(--btn-primary-bg)] px-4 py-2.5 text-sm font-semibold text-[var(--btn-primary-text)] transition-colors hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-60"
            >
              <ShieldCheck aria-hidden="true" className="h-4 w-4" />
              <span>{isSubmitting ? 'Validando token...' : 'Conectar ao Control Plane'}</span>
            </button>
          </form>
        </section>
      </div>
    </main>
  );
}
