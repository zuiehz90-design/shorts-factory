import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchLiveStatus } from './api';
import type {
  AgentsResponse,
  CapabilitiesReport,
  HealthResponse,
  StageInfo,
  ToolStatus,
} from './types';

type Tone = 'ok' | 'warn' | 'bad';
type LoadState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; health: HealthResponse; agents: AgentsResponse };

interface CapabilityView {
  key: string;
  code: string;
  label: string;
  role: string;
  tone: Tone;
  status: string;
  detail: string;
}

function PlayMark() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="M8 5.4v13.2L19 12z" fill="currentColor" />
    </svg>
  );
}

function RefreshIcon({ spinning }: { spinning: boolean }) {
  return (
    <svg
      className={spinning ? 'spin' : undefined}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M20 11a8 8 0 1 0-2.34 5.66" />
      <path d="M20 4v7h-7" />
    </svg>
  );
}

function formatGb(megabytes: number): string {
  return (megabytes / 1024).toFixed(1);
}

function baseName(path: string): string {
  return path.split('/').pop() ?? path;
}

function toolView(
  key: string,
  code: string,
  label: string,
  role: string,
  tool: ToolStatus,
): CapabilityView {
  return {
    key,
    code,
    label,
    role,
    tone: tool.available ? 'ok' : 'bad',
    status: tool.available ? 'Available' : 'Unavailable',
    detail: tool.available
      ? tool.version
        ? `v${tool.version}`
        : 'Detected on this machine'
      : (tool.error ?? 'Not available'),
  };
}

function buildCapabilityViews(capabilities: CapabilitiesReport): CapabilityView[] {
  const { ollama, youtube } = capabilities;

  let ollamaView: CapabilityView;
  if (ollama.available && ollama.model_installed) {
    ollamaView = {
      key: 'ollama',
      code: 'OL',
      label: 'Ollama',
      role: 'Local LLM for agents',
      tone: 'ok',
      status: 'Model ready',
      detail: `v${ollama.version ?? 'unknown'} · ${ollama.configured_model}`,
    };
  } else if (ollama.available) {
    ollamaView = {
      key: 'ollama',
      code: 'OL',
      label: 'Ollama',
      role: 'Local LLM for agents',
      tone: 'warn',
      status: 'Model missing',
      detail: `${ollama.configured_model} is not installed at ${ollama.base_url}`,
    };
  } else {
    ollamaView = {
      key: 'ollama',
      code: 'OL',
      label: 'Ollama',
      role: 'Local LLM for agents',
      tone: 'bad',
      status: 'Unreachable',
      detail: `${ollama.error ?? 'No response.'} Expected at ${ollama.base_url}`,
    };
  }

  const hasSecrets = youtube.client_secrets_present;
  const hasToken = youtube.token_present;
  const missingFiles = [
    hasSecrets ? null : baseName(youtube.client_secrets_file),
    hasToken ? null : baseName(youtube.token_file),
  ].filter((name): name is string => name !== null);

  let youtubeView: CapabilityView;
  if (hasSecrets && hasToken) {
    youtubeView = {
      key: 'youtube',
      code: 'YT',
      label: 'YouTube OAuth',
      role: 'Official Data API v3',
      tone: 'ok',
      status: 'Configured',
      detail: 'Client secrets and token files found',
    };
  } else if (hasSecrets || hasToken) {
    youtubeView = {
      key: 'youtube',
      code: 'YT',
      label: 'YouTube OAuth',
      role: 'Official Data API v3',
      tone: 'warn',
      status: 'Incomplete',
      detail: `Missing ${missingFiles.join(' and ')}`,
    };
  } else {
    youtubeView = {
      key: 'youtube',
      code: 'YT',
      label: 'YouTube OAuth',
      role: 'Official Data API v3',
      tone: 'bad',
      status: 'Not configured',
      detail: `Missing ${missingFiles.join(' and ')}`,
    };
  }

  return [
    toolView('ffmpeg', 'FF', 'FFmpeg', 'Rendering and audio', capabilities.ffmpeg),
    toolView('ffprobe', 'FP', 'FFprobe', 'Media inspection', capabilities.ffprobe),
    toolView(
      'faster-whisper',
      'WH',
      'Faster-Whisper',
      'Speech-to-text',
      capabilities.faster_whisper,
    ),
    toolView('opencv', 'CV', 'OpenCV', 'Smart crop and analysis', capabilities.opencv),
    toolView('yt-dlp', 'YD', 'yt-dlp', 'Approved audio download', capabilities.yt_dlp),
    toolView(
      'google-api',
      'GA',
      'Google API client',
      'YouTube API library',
      capabilities.google_api_client,
    ),
    ollamaView,
    youtubeView,
  ];
}

function StatCard({
  code,
  label,
  value,
  note,
  tone,
  meter,
}: {
  code: string;
  label: string;
  value: string;
  note: string;
  tone?: Tone;
  meter?: number;
}) {
  const safeMeter = meter === undefined ? null : Math.min(100, Math.max(0, meter));
  return (
    <article className="stat-card">
      <div className="stat-top">
        <span className="stat-label">{label}</span>
        <span className={`stat-code${tone ? ` tone-${tone}` : ''}`} aria-hidden="true">
          {code}
        </span>
      </div>
      <div>
        <div className="stat-value">{value}</div>
        <div className="stat-note">{note}</div>
        {safeMeter !== null && (
          <div className="meter" aria-hidden="true">
            <div className="meter-fill" style={{ width: `${safeMeter}%` }} />
          </div>
        )}
      </div>
    </article>
  );
}

function CapabilityTile({ item }: { item: CapabilityView }) {
  return (
    <article className="cap-item">
      <div className={`cap-code tone-${item.tone}`} aria-hidden="true">
        {item.code}
      </div>
      <div className="cap-main">
        <div className="cap-name-row">
          <span className="cap-name">{item.label}</span>
          <span className={`cap-status tone-${item.tone}`}>{item.status}</span>
        </div>
        <span className="cap-role">{item.role}</span>
        <p className="cap-detail">{item.detail}</p>
      </div>
    </article>
  );
}

function StageRow({ stage }: { stage: StageInfo }) {
  return (
    <li className={`stage${stage.registered ? ' is-registered' : ''}`}>
      <div className="stage-index" aria-hidden="true">
        {String(stage.order).padStart(2, '0')}
      </div>
      <div className="stage-body">
        <h3>
          {stage.title}
          <span className="stage-agent">{stage.agent_name}</span>
        </h3>
        <p>{stage.description}</p>
      </div>
      <div className="stage-side">
        <span className={`badge${stage.registered ? ' registered' : ''}`}>
          {stage.registered ? 'Registered' : 'Not implemented'}
        </span>
        <span className="stage-dep">
          {stage.depends_on.length > 0 ? `after ${stage.depends_on.join(', ')}` : 'entry stage'}
        </span>
      </div>
    </li>
  );
}

function Dashboard({
  health,
  agents,
}: {
  health: HealthResponse;
  agents: AgentsResponse;
}) {
  const { database, system, capabilities, agents: agentSummary } = health;
  const capabilityViews = buildCapabilityViews(capabilities);
  const clearCount = capabilityViews.filter((item) => item.tone === 'ok').length;
  const ready = capabilities.ready;
  const memoryPercent =
    system.memory_total_mb > 0
      ? (system.memory_available_mb / system.memory_total_mb) * 100
      : 0;
  const lowMemory = memoryPercent < 15;
  const lastChecked = new Date(health.timestamp).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
  const dbHealthy = database.connected && database.error === null;

  return (
    <>
      <div className="status-line">
        <span>Last probe {lastChecked}</span>
        <span aria-hidden="true">·</span>
        <span>{health.environment}</span>
        <span aria-hidden="true">·</span>
        <span>Auto-refresh 30s</span>
      </div>

      <div className="top-grid">
        <section
          className={`panel readiness-panel ${ready ? 'is-ready' : 'is-blocked'}`}
          aria-labelledby="readiness-title"
        >
          <div>
            <p className="eyebrow">Runtime readiness</p>
            <span className={`readiness-status ${ready ? 'is-ok' : 'is-bad'}`}>
              <span className="status-orb" aria-hidden="true" />
              {ready ? 'Ready' : 'Not ready'}
            </span>
            <h2 id="readiness-title">
              {ready
                ? 'All required runtime pieces are available.'
                : 'A few pieces are still missing.'}
            </h2>
            <p className="lede">
              {ready
                ? 'FFmpeg, the Python pipeline libraries, Ollama with the configured model and YouTube OAuth files passed the latest live probe.'
                : 'The API and database are running, but the pipeline cannot operate end to end until these live blockers are cleared.'}
            </p>
          </div>

          {ready ? (
            <div className="cleared-state">
              <span className="check-mark" aria-hidden="true">
                ✓
              </span>
              <div>
                <strong>Runtime checks passed</strong>
                <p>Agent implementations are tracked separately below.</p>
              </div>
            </div>
          ) : (
            <div>
              <p className="blockers-label">
                {`${capabilities.blockers.length} live blocker${
                  capabilities.blockers.length === 1 ? '' : 's'
                }`}
              </p>
              <ul className="blocker-list">
                {capabilities.blockers.map((blocker, index) => (
                  <li key={blocker}>
                    <span className="blocker-index">{String(index + 1).padStart(2, '0')}</span>
                    <span>{blocker}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>

        <div className="stat-stack">
          <StatCard
            code="AG"
            label="Registered agents"
            value={`${agentSummary.registered_count} / ${agentSummary.planned_count}`}
            note={
              agentSummary.registered_count === 0
                ? 'none registered yet'
                : agentSummary.registered.join(', ')
            }
          />
          <StatCard
            code="DB"
            label="Database"
            value={dbHealthy ? `SQLite · schema v${database.schema_version}` : 'Unavailable'}
            note={
              dbHealthy
                ? 'connected · WAL · foreign keys on'
                : (database.error ?? 'Connection failed')
            }
            tone={dbHealthy ? 'ok' : 'bad'}
          />
          <StatCard
            code="RAM"
            label="Memory available"
            value={`${formatGb(system.memory_available_mb)} / ${formatGb(system.memory_total_mb)} GB`}
            note="system-wide, sampled during this probe"
            tone={lowMemory ? 'warn' : 'ok'}
            meter={memoryPercent}
          />
        </div>
      </div>

      <section className="panel" aria-labelledby="capabilities-title">
        <div className="panel-head">
          <div>
            <h2 id="capabilities-title" className="panel-title">
              Runtime capabilities
            </h2>
            <p className="panel-desc">
              Read-only probes of the tools this laptop actually exposes.
            </p>
          </div>
          <div className="panel-meta">
            <span>
              {clearCount} / {capabilityViews.length} clear
            </span>
          </div>
        </div>
        <div className="cap-grid">
          {capabilityViews.map((item) => (
            <CapabilityTile key={item.key} item={item} />
          ))}
        </div>
      </section>

      <section className="panel" aria-labelledby="pipeline-title">
        <div className="panel-head">
          <div>
            <h2 id="pipeline-title" className="panel-title">
              Pipeline stages
            </h2>
            <p className="panel-desc">
              {agentSummary.registered_count === 0
                ? 'No agents are implemented yet. The orchestrator, task queue and schema are ready for them.'
                : 'Stages marked registered have a live agent implementation in this API process.'}
            </p>
          </div>
          <div
            className="agent-dots"
            aria-label={`${agentSummary.registered_count} of ${agentSummary.planned_count} agents registered`}
          >
            {agents.stages.map((stage) => (
              <span
                key={stage.key}
                className={`agent-dot${stage.registered ? ' is-on' : ''}`}
                title={`${stage.title}: ${stage.registered ? 'registered' : 'not implemented'}`}
              />
            ))}
          </div>
        </div>
        <ol className="pipeline">
          {agents.stages.map((stage) => (
            <StageRow key={stage.key} stage={stage} />
          ))}
        </ol>
        <p className="pipeline-footnote">
          Deterministic gates planned around these stages: rights verification before
          transcription, quality control before SEO and publishing.
        </p>
      </section>

      <dl className="system-strip">
        <div className="system-item">
          <dt>Platform</dt>
          <dd>{system.platform}</dd>
        </div>
        <div className="system-item">
          <dt>Python</dt>
          <dd>{system.python_version}</dd>
        </div>
        <div className="system-item">
          <dt>Logical CPUs</dt>
          <dd>{system.cpu_logical ?? 'unknown'}</dd>
        </div>
        <div className="system-item">
          <dt>API</dt>
          <dd>
            {health.service} v{health.version}
          </dd>
        </div>
      </dl>
    </>
  );
}

function LoadingPanel() {
  return (
    <section className="panel center-panel" role="status" aria-live="polite">
      <div className="spinner" aria-hidden="true" />
      <p className="eyebrow">Live probe</p>
      <h2>Checking the local runtime…</h2>
      <p className="lede center-lede">
        Reading SQLite, FFmpeg, Python packages, Ollama and the agent registry.
      </p>
    </section>
  );
}

function ErrorPanel({
  message,
  onRetry,
  refreshing,
}: {
  message: string;
  onRetry: () => void;
  refreshing: boolean;
}) {
  return (
    <section className="panel center-panel error-panel" role="alert">
      <div className="error-mark" aria-hidden="true">
        !
      </div>
      <p className="eyebrow">Backend unreachable</p>
      <h2>Live status could not be loaded.</h2>
      <p className="lede center-lede">{message}</p>
      <p className="hint">Start the API from the project root, then try again:</p>
      <code className="command">{'.\\venv\\Scripts\\python.exe -m shorts_factory serve'}</code>
      <button className="btn btn-primary" type="button" onClick={onRetry} disabled={refreshing}>
        <RefreshIcon spinning={refreshing} />
        {refreshing ? 'Retrying…' : 'Try again'}
      </button>
    </section>
  );
}

export default function App() {
  const [state, setState] = useState<LoadState>({ status: 'loading' });
  const [refreshing, setRefreshing] = useState(false);
  const requestId = useRef(0);

  const load = useCallback(async (background = false) => {
    const currentRequest = ++requestId.current;
    if (!background) {
      setState((previous) => (previous.status === 'ready' ? previous : { status: 'loading' }));
    }
    setRefreshing(true);
    try {
      const { health, agents } = await fetchLiveStatus();
      if (currentRequest !== requestId.current) return;
      setState({ status: 'ready', health, agents });
    } catch (error) {
      if (currentRequest !== requestId.current) return;
      setState({
        status: 'error',
        message: error instanceof Error ? error.message : 'Unknown error',
      });
    } finally {
      if (currentRequest === requestId.current) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load(true);
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [load]);

  const headerStatus =
    state.status === 'ready'
      ? state.health.status === 'ok'
        ? { tone: 'ok' as const, label: 'API online' }
        : { tone: 'bad' as const, label: 'API error' }
      : state.status === 'error'
        ? { tone: 'bad' as const, label: 'API offline' }
        : { tone: 'idle' as const, label: 'Connecting' };

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <div className="brand-mark">
            <PlayMark />
          </div>
          <div>
            <h1>Shorts Factory</h1>
            <p>Local podcast clip pipeline</p>
          </div>
        </div>
        <div className="topbar-actions">
          <span className={`pill pill-${headerStatus.tone}`}>
            <span className="pill-dot" aria-hidden="true" />
            {headerStatus.label}
          </span>
          {state.status === 'ready' && (
            <span className="api-version">API v{state.health.version}</span>
          )}
          <button
            type="button"
            className="btn"
            onClick={() => void load()}
            disabled={refreshing}
            aria-label="Refresh live status"
          >
            <RefreshIcon spinning={refreshing} />
            {refreshing ? 'Checking…' : 'Refresh'}
          </button>
        </div>
      </header>

      <main>
        {state.status === 'loading' && <LoadingPanel />}
        {state.status === 'error' && (
          <ErrorPanel
            message={state.message}
            onRetry={() => void load()}
            refreshing={refreshing}
          />
        )}
        {state.status === 'ready' && <Dashboard health={state.health} agents={state.agents} />}
      </main>

      <footer className="footer-note">
        <span>Shorts Factory · local-only control panel</span>
        <span>Live data from /api/health and /api/agents</span>
      </footer>
    </div>
  );
}
