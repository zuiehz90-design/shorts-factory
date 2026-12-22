-- SEO, YouTube publishing, analytics calibration and automation scheduler.
--
-- `seo_metadata` is the idempotent per-clip editorial metadata record generated
-- deterministically from the actual transcript and license/source attribution.
-- `publications` remains the per-clip YouTube publication record; upload
-- progress is persisted so a resumable upload can continue after a restart.
-- `oauth_states` stores single-use PKCE state for the installed-app OAuth flow.

CREATE TABLE seo_metadata (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER NOT NULL UNIQUE REFERENCES clips (id) ON DELETE CASCADE,
    render_id INTEGER REFERENCES renders (id) ON DELETE SET NULL,
    title TEXT NOT NULL CHECK (
        length(title) BETWEEN 1 AND 100
        AND instr(title, '<') = 0
        AND instr(title, '>') = 0
    ),
    description TEXT NOT NULL CHECK (
        length(description) BETWEEN 1 AND 5000
        AND instr(description, '<') = 0
        AND instr(description, '>') = 0
    ),
    tags_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(tags_json) AND json_type(tags_json) = 'array'
    ),
    hashtags_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(hashtags_json) AND json_type(hashtags_json) = 'array'
    ),
    category_id TEXT NOT NULL DEFAULT '22' CHECK (
        length(category_id) BETWEEN 1 AND 8
        AND category_id NOT GLOB '*[^0-9]*'
    ),
    privacy_status TEXT NOT NULL DEFAULT 'private' CHECK (
        privacy_status IN ('private', 'unlisted', 'public')
    ),
    seo_model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    source_text_sha256 TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX idx_seo_metadata_render ON seo_metadata (render_id);

-- Per-clip publication record: one YouTube publication row per clip.
CREATE UNIQUE INDEX idx_publications_clip_platform ON publications (clip_id, platform);

ALTER TABLE publications ADD COLUMN upload_session_uri TEXT;

ALTER TABLE publications ADD COLUMN upload_bytes_sent INTEGER NOT NULL DEFAULT 0 CHECK (
    upload_bytes_sent >= 0
);

ALTER TABLE publications ADD COLUMN upload_response_json TEXT NOT NULL DEFAULT '{}' CHECK (
    json_valid(upload_response_json) AND json_type(upload_response_json) = 'object'
);

ALTER TABLE publications ADD COLUMN analytics_synced_at TEXT;

-- Single-use OAuth authorization state and PKCE verifier.
CREATE TABLE oauth_states (
    state TEXT PRIMARY KEY,
    code_verifier TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    scopes_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(scopes_json) AND json_type(scopes_json) = 'array'
    ),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
) STRICT;

CREATE INDEX idx_oauth_states_expires ON oauth_states (expires_at);

-- Durable scheduler definitions: APScheduler triggers are rebuilt from these
-- rows on every process start; task execution itself remains in `tasks`.
CREATE TABLE scheduler_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    handler TEXT NOT NULL,
    schedule_kind TEXT NOT NULL DEFAULT 'interval' CHECK (
        schedule_kind IN ('interval', 'cron')
    ),
    interval_seconds REAL CHECK (interval_seconds IS NULL OR interval_seconds > 0),
    cron_expression TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(payload_json) AND json_type(payload_json) = 'object'
    ),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    next_run_at TEXT,
    last_run_at TEXT,
    last_status TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE scheduler_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    scheduler_enabled INTEGER NOT NULL DEFAULT 0 CHECK (scheduler_enabled IN (0, 1)),
    started_at TEXT,
    stopped_at TEXT,
    last_tick_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

INSERT INTO scheduler_state (id, scheduler_enabled) VALUES (1, 0);

-- Logged, bounded calibration of the clip detector's five rubric weights.
-- Only one adjustment is active at a time; analytics only creates one when
-- real measured performance exists for at least two published clips.
CREATE TABLE scoring_weight_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    insight_id INTEGER REFERENCES analytics_insights (id) ON DELETE SET NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    base_weights_json TEXT NOT NULL CHECK (
        json_valid(base_weights_json) AND json_type(base_weights_json) = 'object'
    ),
    adjusted_weights_json TEXT NOT NULL CHECK (
        json_valid(adjusted_weights_json) AND json_type(adjusted_weights_json) = 'object'
    ),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    sample_size INTEGER NOT NULL CHECK (sample_size >= 2),
    method TEXT NOT NULL,
    rationale TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(metrics_json) AND json_type(metrics_json) = 'object'
    ),
    CHECK (period_end >= period_start)
) STRICT;

CREATE UNIQUE INDEX idx_scoring_adjustments_one_active
    ON scoring_weight_adjustments (is_active) WHERE is_active = 1;
