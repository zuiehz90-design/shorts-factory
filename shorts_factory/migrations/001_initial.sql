-- Shorts Factory initial schema.
--
-- Conventions:
--   * SQLite STRICT tables; invalid types and enum-like states are rejected.
--   * All timestamps are UTC ISO-8601 strings: YYYY-MM-DDTHH:MM:SS.mmmZ.
--   * All JSON columns are validated with SQLite's built-in JSON functions.
--   * Durations and offsets are in milliseconds unless the column says otherwise.
--   * Analytics CTR is a ratio in [0, 1]; view percentage is in [0, 100].

-- ---------------------------------------------------------------------------
-- Rights and sources
-- ---------------------------------------------------------------------------

CREATE TABLE licenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    spdx_id TEXT UNIQUE,
    license_type TEXT NOT NULL CHECK (
        license_type IN (
            'public_domain',
            'creative_commons',
            'explicit_permission',
            'standard_youtube',
            'other'
        )
    ),
    url TEXT,
    commercial_use_allowed INTEGER NOT NULL CHECK (commercial_use_allowed IN (0, 1)),
    derivatives_allowed INTEGER NOT NULL CHECK (derivatives_allowed IN (0, 1)),
    attribution_required INTEGER NOT NULL CHECK (attribution_required IN (0, 1)),
    share_alike_required INTEGER NOT NULL DEFAULT 0 CHECK (share_alike_required IN (0, 1)),
    attribution_text TEXT,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (
        platform IN ('youtube', 'rss', 'podcast_website', 'archive', 'other')
    ),
    url TEXT NOT NULL,
    external_id TEXT,
    description TEXT,
    language TEXT NOT NULL DEFAULT 'en',
    license_id INTEGER REFERENCES licenses (id) ON DELETE RESTRICT,
    rights_status TEXT NOT NULL DEFAULT 'pending' CHECK (
        rights_status IN ('pending', 'verified', 'rejected', 'expired')
    ),
    rights_evidence_url TEXT,
    rights_notes TEXT,
    rights_verified_at TEXT,
    rights_expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (platform, url)
) STRICT;

CREATE INDEX idx_sources_rights_status ON sources (rights_status, active);

-- One row per podcast episode (the unit that gets downloaded and transcribed).
CREATE TABLE podcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    webpage_url TEXT NOT NULL,
    media_url TEXT,
    local_audio_path TEXT,
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms > 0),
    published_at TEXT,
    thumbnail_url TEXT,
    language TEXT NOT NULL DEFAULT 'en',
    content_sha256 TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'discovered' CHECK (
        status IN (
            'discovered',
            'approved',
            'downloaded',
            'transcribed',
            'processing',
            'clips_ready',
            'published',
            'rejected',
            'failed'
        )
    ),
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(metadata_json) AND json_type(metadata_json) = 'object'
    ),
    discovered_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    downloaded_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (source_id, external_id)
) STRICT;

CREATE INDEX idx_podcasts_status ON podcasts (status, published_at);

-- ---------------------------------------------------------------------------
-- Transcripts (Faster-Whisper, with word-level timestamps for captions)
-- ---------------------------------------------------------------------------

CREATE TABLE transcripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    podcast_id INTEGER NOT NULL UNIQUE REFERENCES podcasts (id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'processing', 'completed', 'failed')
    ),
    model TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en',
    language_probability REAL CHECK (
        language_probability IS NULL OR (language_probability >= 0 AND language_probability <= 1)
    ),
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms > 0),
    segment_count INTEGER NOT NULL DEFAULT 0 CHECK (segment_count >= 0),
    word_count INTEGER NOT NULL DEFAULT 0 CHECK (word_count >= 0),
    error TEXT,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE transcript_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transcript_id INTEGER NOT NULL REFERENCES transcripts (id) ON DELETE CASCADE,
    segment_index INTEGER NOT NULL CHECK (segment_index >= 0),
    start_ms INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK (end_ms >= start_ms),
    text TEXT NOT NULL,
    avg_logprob REAL,
    no_speech_prob REAL CHECK (
        no_speech_prob IS NULL OR (no_speech_prob >= 0 AND no_speech_prob <= 1)
    ),
    UNIQUE (transcript_id, segment_index)
) STRICT;

CREATE TABLE transcript_words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id INTEGER NOT NULL REFERENCES transcript_segments (id) ON DELETE CASCADE,
    word_index INTEGER NOT NULL CHECK (word_index >= 0),
    start_ms INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK (end_ms >= start_ms),
    word TEXT NOT NULL,
    probability REAL CHECK (probability IS NULL OR (probability >= 0 AND probability <= 1)),
    UNIQUE (segment_id, word_index)
) STRICT;

-- ---------------------------------------------------------------------------
-- Clips, viral scores, renders, publications, analytics
-- ---------------------------------------------------------------------------

CREATE TABLE clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    podcast_id INTEGER NOT NULL REFERENCES podcasts (id) ON DELETE CASCADE,
    transcript_id INTEGER NOT NULL REFERENCES transcripts (id) ON DELETE CASCADE,
    start_ms INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK (end_ms > start_ms),
    duration_ms INTEGER NOT NULL CHECK (
        duration_ms = end_ms - start_ms AND duration_ms BETWEEN 20000 AND 60000
    ),
    text TEXT NOT NULL,
    hook TEXT,
    title TEXT,
    status TEXT NOT NULL DEFAULT 'candidate' CHECK (
        status IN (
            'candidate',
            'selected',
            'rejected',
            'editing',
            'rendered',
            'qc_passed',
            'ready',
            'published',
            'failed',
            'archived'
        )
    ),
    dedupe_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (podcast_id, start_ms, end_ms)
) STRICT;

CREATE INDEX idx_clips_podcast_status ON clips (podcast_id, status);

-- Score history is kept; exactly one row per clip may be current.
CREATE TABLE clip_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER NOT NULL REFERENCES clips (id) ON DELETE CASCADE,
    total_score REAL NOT NULL CHECK (total_score >= 0 AND total_score <= 100),
    hook_score REAL NOT NULL CHECK (hook_score >= 0 AND hook_score <= 100),
    emotion_score REAL NOT NULL CHECK (emotion_score >= 0 AND emotion_score <= 100),
    clarity_score REAL NOT NULL CHECK (clarity_score >= 0 AND clarity_score <= 100),
    novelty_score REAL NOT NULL CHECK (novelty_score >= 0 AND novelty_score <= 100),
    retention_score REAL NOT NULL CHECK (retention_score >= 0 AND retention_score <= 100),
    rationale TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE UNIQUE INDEX idx_clip_scores_one_current
    ON clip_scores (clip_id) WHERE is_current = 1;
CREATE INDEX idx_clip_scores_clip_created ON clip_scores (clip_id, created_at DESC);

CREATE TABLE renders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER NOT NULL REFERENCES clips (id) ON DELETE CASCADE,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'rendering', 'completed', 'failed', 'rejected')
    ),
    output_path TEXT,
    thumbnail_path TEXT,
    width INTEGER NOT NULL DEFAULT 1080 CHECK (width > 0),
    height INTEGER NOT NULL DEFAULT 1920 CHECK (height > 0),
    fps INTEGER NOT NULL DEFAULT 30 CHECK (fps > 0),
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms > 0),
    video_codec TEXT,
    audio_codec TEXT,
    file_size_bytes INTEGER CHECK (file_size_bytes IS NULL OR file_size_bytes >= 0),
    subtitle_style TEXT,
    edit_plan_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(edit_plan_json) AND json_type(edit_plan_json) = 'object'
    ),
    qc_status TEXT NOT NULL DEFAULT 'pending' CHECK (
        qc_status IN ('pending', 'passed', 'failed')
    ),
    qc_report_json TEXT CHECK (
        qc_report_json IS NULL OR (json_valid(qc_report_json) AND json_type(qc_report_json) = 'object')
    ),
    error TEXT,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (clip_id, version)
) STRICT;

CREATE INDEX idx_renders_status ON renders (status, qc_status);

CREATE TABLE publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER NOT NULL REFERENCES clips (id) ON DELETE CASCADE,
    render_id INTEGER NOT NULL REFERENCES renders (id) ON DELETE RESTRICT,
    platform TEXT NOT NULL DEFAULT 'youtube' CHECK (platform = 'youtube'),
    channel_id TEXT,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (
        status IN (
            'draft',
            'ready',
            'scheduled',
            'uploading',
            'processing',
            'published',
            'failed',
            'rejected'
        )
    ),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(tags_json) AND json_type(tags_json) = 'array'
    ),
    hashtags_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(hashtags_json) AND json_type(hashtags_json) = 'array'
    ),
    category_id TEXT,
    privacy_status TEXT NOT NULL DEFAULT 'private' CHECK (
        privacy_status IN ('private', 'unlisted', 'public')
    ),
    made_for_kids INTEGER NOT NULL DEFAULT 0 CHECK (made_for_kids IN (0, 1)),
    youtube_video_id TEXT UNIQUE,
    youtube_url TEXT,
    scheduled_at TEXT,
    published_at TEXT,
    error TEXT,
    seo_model TEXT,
    seo_prompt_version TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (render_id, platform)
) STRICT;

CREATE INDEX idx_publications_status ON publications (status, scheduled_at);

CREATE TABLE analytics_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id INTEGER NOT NULL REFERENCES publications (id) ON DELETE CASCADE,
    captured_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'youtube_data_api' CHECK (
        source IN ('youtube_data_api', 'youtube_analytics_api', 'manual')
    ),
    views INTEGER NOT NULL DEFAULT 0 CHECK (views >= 0),
    likes INTEGER NOT NULL DEFAULT 0 CHECK (likes >= 0),
    comments INTEGER NOT NULL DEFAULT 0 CHECK (comments >= 0),
    shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0),
    subscribers_gained INTEGER NOT NULL DEFAULT 0,
    watch_time_minutes REAL CHECK (watch_time_minutes IS NULL OR watch_time_minutes >= 0),
    average_view_duration_seconds REAL CHECK (
        average_view_duration_seconds IS NULL OR average_view_duration_seconds >= 0
    ),
    average_view_percentage REAL CHECK (
        average_view_percentage IS NULL
        OR (average_view_percentage >= 0 AND average_view_percentage <= 100)
    ),
    impressions INTEGER CHECK (impressions IS NULL OR impressions >= 0),
    click_through_rate REAL CHECK (
        click_through_rate IS NULL OR (click_through_rate >= 0 AND click_through_rate <= 1)
    ),
    UNIQUE (publication_id, source, captured_at)
) STRICT;

CREATE INDEX idx_analytics_snapshots_pub_time
    ON analytics_snapshots (publication_id, captured_at DESC);

-- Durable feedback from the Analytics agent to future scoring/seo prompts.
CREATE TABLE analytics_insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    insight_type TEXT NOT NULL CHECK (
        insight_type IN (
            'scoring_calibration',
            'topic_trend',
            'hook_style',
            'format_recommendation',
            'source_recommendation',
            'other'
        )
    ),
    summary TEXT NOT NULL,
    recommendations_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(recommendations_json) AND json_type(recommendations_json) = 'array'
    ),
    metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(metrics_json) AND json_type(metrics_json) = 'object'
    ),
    model TEXT,
    prompt_version TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (period_end >= period_start)
) STRICT;

-- ---------------------------------------------------------------------------
-- Durable orchestration (pipeline runs, task queue, retries, deduplication)
-- ---------------------------------------------------------------------------

CREATE TABLE pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pipeline_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'running', 'waiting', 'succeeded', 'failed', 'cancelled')
    ),
    target_type TEXT,
    target_id INTEGER,
    current_stage TEXT,
    context_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(context_json) AND json_type(context_json) = 'object'
    ),
    error TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX idx_pipeline_runs_status ON pipeline_runs (status, created_at);

CREATE TABLE tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pipeline_run_id INTEGER REFERENCES pipeline_runs (id) ON DELETE SET NULL,
    stage TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'running', 'retrying', 'succeeded', 'failed', 'cancelled')
    ),
    priority INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(payload_json) AND json_type(payload_json) = 'object'
    ),
    result_json TEXT CHECK (
        result_json IS NULL OR (json_valid(result_json) AND json_type(result_json) = 'object')
    ),
    artifacts_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(artifacts_json) AND json_type(artifacts_json) = 'array'
    ),
    metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(metrics_json) AND json_type(metrics_json) = 'object'
    ),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    available_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT,
    finished_at TEXT,
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_type TEXT,
    error_message TEXT,
    error_retryable INTEGER CHECK (error_retryable IS NULL OR error_retryable IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX idx_tasks_due ON tasks (status, available_at, priority DESC);
CREATE INDEX idx_tasks_pipeline_run ON tasks (pipeline_run_id);
CREATE INDEX idx_tasks_agent ON tasks (agent_name, status);
