"""Response models for the HTTP API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from shorts_factory.capabilities import CapabilitiesReport, SystemSnapshot
from shorts_factory.orchestrator.core import RegisteredAgentInfo
from shorts_factory.orchestrator.store import TaskRecord
from shorts_factory.youtube_auth import OAuthTokenSummary, YouTubePreflight


class DatabaseInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connected: bool
    schema_version: int | None
    expected_schema_version: int
    error: str | None = None


class AgentsSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registered_count: int
    planned_count: int
    registered: list[str]


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "error"]
    service: str
    version: str
    environment: str
    timestamp: str
    database: DatabaseInfo
    system: SystemSnapshot
    capabilities: CapabilitiesReport
    agents: AgentsSummary


class StageInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order: int
    key: str
    title: str
    agent_name: str
    description: str
    depends_on: list[str]
    registered: bool


class AgentsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registered_count: int
    planned_count: int
    registered: list[RegisteredAgentInfo]
    stages: list[StageInfo]


class LicenseInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    spdx_id: str | None
    license_type: str
    url: str | None
    commercial_use_allowed: bool
    derivatives_allowed: bool
    attribution_required: bool
    share_alike_required: bool
    notes: str | None


class RightsReasonInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class RightsCheckInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    source_id: int
    podcast_id: int | None
    allowed: bool
    reasons: list[RightsReasonInfo]
    evidence: dict[str, Any]
    policy_version: str
    checked_by: str
    checked_at: str


class SourceSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    platform: str
    url: str
    site_url: str | None
    external_id: str | None
    description: str | None
    language: str
    license: LicenseInfo | None
    rights_status: str
    rights_evidence_url: str | None
    rights_notes: str | None
    rights_verified_at: str | None
    active: bool
    discovery_evidence: dict[str, Any]
    created_at: str
    updated_at: str


class SourceDetail(SourceSummary):
    model_config = ConfigDict(extra="forbid")

    rights_checks: list[RightsCheckInfo]


class SourcesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    sources: list[SourceSummary]


class RightsChecksResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    checks: list[RightsCheckInfo]


class PodcastSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    source_id: int
    source_name: str
    title: str
    external_id: str
    webpage_url: str
    media_url: str | None
    duration_ms: int | None
    published_at: str | None
    language: str
    status: str
    content_sha256: str | None
    local_audio_path: str | None
    downloaded_at: str | None
    transcript_id: int | None
    transcript_status: str | None
    transcript_segment_count: int | None
    transcript_word_count: int | None
    created_at: str
    updated_at: str


class PodcastDetail(PodcastSummary):
    model_config = ConfigDict(extra="forbid")

    description: str | None
    thumbnail_url: str | None
    metadata: dict[str, Any]


class PodcastsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    podcasts: list[PodcastSummary]


class TranscriptWordInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_index: int
    start_ms: int
    end_ms: int
    word: str
    probability: float | None


class TranscriptSegmentInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_index: int
    start_ms: int
    end_ms: int
    text: str
    avg_logprob: float | None
    no_speech_prob: float | None
    words: list[TranscriptWordInfo]


class TranscriptResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    podcast_id: int
    podcast_title: str
    source_id: int
    source_name: str
    source_url: str
    license: LicenseInfo | None
    transcript_id: int
    status: str
    model: str
    language: str
    language_probability: float | None
    duration_ms: int | None
    segment_count: int
    word_count: int
    started_at: str | None
    completed_at: str | None
    error: str | None
    metrics: dict[str, Any]
    segments: list[TranscriptSegmentInfo]


class TasksResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    tasks: list[TaskRecord]


class ClipScoreInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    clip_id: int
    total_score: float
    hook_score: float
    emotion_score: float
    clarity_score: float
    novelty_score: float
    retention_score: float
    rationale: str
    model: str
    prompt_version: str
    features: dict[str, Any]
    is_current: bool
    created_at: str


class RenderInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    clip_id: int
    version: int
    status: str
    output_path: str | None
    thumbnail_path: str | None
    width: int
    height: int
    fps: int
    duration_ms: int | None
    video_codec: str | None
    audio_codec: str | None
    file_size_bytes: int | None
    subtitle_style: str | None
    edit_plan: dict[str, Any]
    qc_status: str
    qc_report: dict[str, Any] | None
    metrics: dict[str, Any]
    error: str | None
    started_at: str | None
    completed_at: str | None
    created_at: str
    updated_at: str
    file_url: str | None = None
    thumbnail_url: str | None = None


class RenderDetail(RenderInfo):
    model_config = ConfigDict(extra="forbid")

    clip_title: str | None = None
    podcast_id: int | None = None
    podcast_title: str | None = None
    clip_status: str | None = None


class ClipInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    podcast_id: int
    transcript_id: int
    start_ms: int
    end_ms: int
    duration_ms: int
    text: str
    hook: str | None
    title: str | None
    status: str
    dedupe_hash: str
    score: ClipScoreInfo | None = None
    latest_render_id: int | None = None
    latest_render_status: str | None = None
    latest_qc_status: str | None = None
    render_count: int = 0
    created_at: str
    updated_at: str


class ClipDetail(ClipInfo):
    model_config = ConfigDict(extra="forbid")

    renders: list[RenderInfo] = []


class ClipsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    clips: list[ClipInfo]


class RendersResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    renders: list[RenderInfo]


class SeoMetadataInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    clip_id: int
    render_id: int | None
    title: str
    description: str
    tags: list[str]
    hashtags: list[str]
    category_id: str
    privacy_status: str
    seo_model: str
    prompt_version: str
    rationale: str
    source_text_sha256: str | None
    created_at: str
    updated_at: str


class SeoTaskResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: TaskRecord | None
    metadata: SeoMetadataInfo | None
    blockers: list[str] = []
    message: str | None = None


class PublicationInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    clip_id: int
    render_id: int
    platform: str
    status: str
    title: str
    description: str
    tags: list[str]
    hashtags: list[str]
    category_id: str | None
    privacy_status: str
    made_for_kids: bool
    youtube_video_id: str | None
    youtube_url: str | None
    scheduled_at: str | None
    published_at: str | None
    error: str | None
    seo_model: str | None
    seo_prompt_version: str | None
    upload_session_uri: str | None
    upload_bytes_sent: int
    upload_response: dict[str, Any]
    analytics_synced_at: str | None
    created_at: str
    updated_at: str


class PublicationsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    publications: list[PublicationInfo]
    oauth_ready: bool
    blockers: list[str] = []


class PublishTaskResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: TaskRecord | None
    publication: PublicationInfo | None = None
    oauth_ready: bool
    blockers: list[str] = []
    message: str | None = None


class YouTubeOAuthCallbackResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connected: bool
    token: OAuthTokenSummary
    preflight: YouTubePreflight


class YouTubeStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preflight: YouTubePreflight
    token: OAuthTokenSummary


class AnalyticsSnapshotInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    publication_id: int
    captured_at: str
    source: str
    views: int
    likes: int
    comments: int
    shares: int
    subscribers_gained: int
    watch_time_minutes: float | None
    average_view_duration_seconds: float | None
    average_view_percentage: float | None
    impressions: int | None
    click_through_rate: float | None


class AnalyticsSnapshotsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    snapshots: list[AnalyticsSnapshotInfo]


class AnalyticsInsightInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    period_start: str
    period_end: str
    insight_type: str
    summary: str
    recommendations: list[Any]
    metrics: dict[str, Any]
    model: str | None
    prompt_version: str | None
    created_at: str


class AnalyticsInsightsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
    insights: list[AnalyticsInsightInfo]


class AnalyticsSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    published_video_count: int
    snapshot_count: int
    insight_count: int
    publication_status_counts: dict[str, int]
    active_weight_adjustment: dict[str, Any] | None
    real_data_available: bool
    message: str


class AnalyticsSyncResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    message: str
    task: TaskRecord | None = None
    blockers: list[str] = []
    published_video_count: int
    snapshots_created: int = 0
    scoring_adjustment: dict[str, Any] | None = None


class SchedulerStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    running: bool
    scheduler_enabled: bool
    started_at: str | None
    stopped_at: str | None
    last_tick_at: str | None
    worker_poll_seconds: float
    pipeline_interval_seconds: float
    analytics_interval_seconds: float
    jobs: list[dict[str, Any]]
    durable_task_counts: dict[str, int]


class SchedulerTickResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    tick_at: str
    pipeline: dict[str, Any]
    analytics: dict[str, Any]
    executed_tasks: list[dict[str, Any]]
    failed_tasks: list[dict[str, Any]]
