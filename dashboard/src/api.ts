import type { AgentsResponse, HealthResponse } from './types';

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function fetchJson<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      headers: { Accept: 'application/json' },
      cache: 'no-store',
    });
  } catch {
    throw new ApiError('The API did not respond. Is the backend server running?', 0);
  }

  if (!response.ok) {
    let detail = '';
    try {
      const body = (await response.json()) as { detail?: unknown; database?: { error?: unknown } };
      if (typeof body.database?.error === 'string') {
        detail = body.database.error;
      } else if (typeof body.detail === 'string') {
        detail = body.detail;
      }
    } catch {
      // The body was not JSON; keep the HTTP status line only.
    }
    const suffix = detail ? ` — ${detail}` : '';
    throw new ApiError(`${response.status} ${response.statusText}${suffix}`, response.status);
  }

  return (await response.json()) as T;
}

export async function fetchLiveStatus(): Promise<{
  health: HealthResponse;
  agents: AgentsResponse;
}> {
  const [health, agents] = await Promise.all([
    fetchJson<HealthResponse>('/api/health'),
    fetchJson<AgentsResponse>('/api/agents'),
  ]);
  return { health, agents };
}
