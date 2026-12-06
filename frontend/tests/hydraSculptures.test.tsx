import { QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AuthGate } from '@/component/AuthGate';
import { HydraSculpture } from '@/component/HydraSculpture';
import { AgentWorkspacePage } from '@/feature/canvas/AgentWorkspacePage';
import { QuotaAccountsPage } from '@/feature/quota/QuotaAccountsPage';
import { createHydraQueryClient } from '@/hook/queryClient';
import { NovoChatPage } from '@/page/NovoChatPage';
import { useAuthStore } from '@/store/authStore';
import { useLayoutStore } from '@/store/layoutStore';

function renderWithProviders(ui: React.ReactNode, initialEntry = '/') {
  const qc = createHydraQueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter
        initialEntries={[initialEntry]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        {ui}
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  useLayoutStore.getState().resetLayout();
});

describe('3D Hydra sculptures across existing screens', () => {
  it('renders the hero 3D sculpture on AuthGate with intrinsic dimensions and descriptive alt', () => {
    useAuthStore.getState().logout();
    renderWithProviders(<AuthGate />);

    const hero = screen.getByTestId('hydra-sculpture-hero');
    const img = hero.querySelector('img');
    expect(img).not.toBeNull();
    expect(img).toHaveAttribute('width', '960');
    expect(img).toHaveAttribute('height', '540');
    expect(img?.getAttribute('alt')).toContain('Hydra');
  });

  it('switches NovoChatPage header sculpture from core to swarm when coordination is enabled', async () => {
    const user = userEvent.setup();
    useAuthStore.getState().authenticate('test-token', 'operator');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/conversation-agents')) {
          return new Response(
            JSON.stringify([
              { id: 'codex', name: 'Codex', available: true, authenticated: true },
              { id: 'claude', name: 'Claude Code', available: true, authenticated: true },
            ]),
            { status: 200 },
          );
        }
        if (
          url.includes('/areas') ||
          url.includes('/workspaces') ||
          url.includes('/projects') ||
          url.includes('/sessions')
        ) {
          return new Response(JSON.stringify([]), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }),
    );

    renderWithProviders(<NovoChatPage />);
    expect(screen.getByTestId('hydra-sculpture-core')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Opções da conversa' }));
    await user.click(screen.getByRole('radio', { name: 'Coordenar tarefas com agentes' }));
    await user.click(screen.getByRole('button', { name: 'Concluir configuração' }));

    expect(screen.getByTestId('hydra-sculpture-swarm')).toBeInTheDocument();
    expect(screen.getByText(/Coordenação ativa/)).toBeInTheDocument();
  });

  it('renders core sculpture on empty AgentWorkspacePage and failover sculpture on error', async () => {
    useAuthStore.getState().authenticate('test-token', 'operator');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (
          url.includes('/areas') ||
          url.includes('/workspaces') ||
          url.includes('/projects') ||
          url.includes('/sessions')
        ) {
          return new Response(JSON.stringify([]), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
      }),
    );

    const { unmount } = renderWithProviders(<AgentWorkspacePage />, '/agentes');
    expect(await screen.findByText('Uma mesa para seus agentes')).toBeInTheDocument();
    expect(screen.getByTestId('hydra-sculpture-core')).toBeInTheDocument();
    unmount();

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (
          url.includes('/areas') ||
          url.includes('/workspaces') ||
          url.includes('/projects') ||
          url.includes('/sessions')
        ) {
          return new Response(JSON.stringify([]), { status: 200 });
        }
        return new Response(JSON.stringify({ message: 'offline' }), { status: 503 });
      }),
    );
    renderWithProviders(<AgentWorkspacePage />, '/agentes');
    expect(await screen.findByText('Não foi possível abrir o trabalho')).toBeInTheDocument();
    expect(screen.getByTestId('hydra-sculpture-failover')).toBeInTheDocument();
  });

  it('shows the failover 3D banner on QuotaAccountsPage when gateway or quota fails', async () => {
    useAuthStore.getState().authenticate('test-token', 'operator');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/omniroute/inventory')) {
          return new Response(
            JSON.stringify({
              connection_mode: 'optional',
              direct_mode_supported: true,
              available: false,
              models: [],
              accounts: [],
              quota: { status: 'observed', claude_pro: { status: 'observed', remaining_percent: 0, resets_in_seconds: 1200 } },
              next_account_overrides: {},
            }),
            { status: 200 },
          );
        }
        return new Response(
          JSON.stringify({
            status: 'observed',
            claude_pro: { status: 'observed', remaining_percent: 0, resets_in_seconds: 1200 },
          }),
          { status: 200 },
        );
      }),
    );

    renderWithProviders(<QuotaAccountsPage />, '/consumo');
    expect(await screen.findByTestId('quota-failover-banner')).toBeInTheDocument();
    expect(screen.getByTestId('hydra-sculpture-failover')).toBeInTheDocument();
  });

  it('disables pointer tilt inline transforms when reducedMotion is enabled', () => {
    useLayoutStore.getState().setReducedMotion(true);
    renderWithProviders(<HydraSculpture variant="core" />);

    const wrapper = screen.getByTestId('hydra-sculpture-core');
    fireEvent.pointerMove(wrapper, { clientX: 80, clientY: 20 });
    expect(wrapper.getAttribute('style')).toBeNull();
  });
});
