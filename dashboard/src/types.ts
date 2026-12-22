export interface ToolStatus {
  available: boolean;
  version: string | null;
  error: string | null;
}

export interface OllamaStatus {
  available: boolean;
  base_url: string;
  configured_model: string;
  version: string | null;
  model_installed: boolean;
  error: string | null;
}

export interface YouTubeStatus {
  client_secrets_file: string;
  client_secrets_present: boolean;
  token_file: string;
  token_present: boolean;
}

export interface CapabilitiesReport {
  ready: boolean;
  blockers: string[];
  ffmpeg: ToolStatus;
  ffprobe: ToolStatus;
  ollama: OllamaStatus;
  faster_whisper: ToolStatus;
  opencv: ToolStatus;
  yt_dlp: ToolStatus;
  google_api_client: ToolStatus;
  youtube: YouTubeStatus;
}

export interface SystemSnapshot {
  platform: string;
  python_version: string;
  cpu_logical: number | null;
  memory_total_mb: number;
  memory_available_mb: number;
}

export interface DatabaseInfo {
  connected: boolean;
  schema_version: number | null;
  expected_schema_version: number;
  error: string | null;
}

export interface AgentsSummary {
  registered_count: number;
  planned_count: number;
  registered: string[];
}

export interface HealthResponse {
  status: 'ok' | 'error';
  service: string;
  version: string;
  environment: string;
  timestamp: string;
  database: DatabaseInfo;
  system: SystemSnapshot;
  capabilities: CapabilitiesReport;
  agents: AgentsSummary;
}

export interface RegisteredAgentInfo {
  name: string;
  title: string;
  description: string;
  stage: string;
}

export interface StageInfo {
  order: number;
  key: string;
  title: string;
  agent_name: string;
  description: string;
  depends_on: string[];
  registered: boolean;
}

export interface AgentsResponse {
  registered_count: number;
  planned_count: number;
  registered: RegisteredAgentInfo[];
  stages: StageInfo[];
}
