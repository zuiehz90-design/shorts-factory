-- Research, rights-gate and ingestion support.
--
-- Sources keep the RSS feed URL in `sources.url` and the official show page in
-- `site_url`. `discovery_evidence_json` stores the licence assessment details
-- captured by the Researcher (evidence excerpts, URLs, score). The rights gate
-- still re-evaluates the normalized licence flags and recorded evidence rather
-- than trusting this JSON or `rights_status`.
--
-- `transcripts.metrics_json` stores measured runtime metrics for the real
-- Faster-Whisper run (model, RSS peak/after-load, elapsed time, real-time factor).

ALTER TABLE sources ADD COLUMN site_url TEXT;

ALTER TABLE sources ADD COLUMN discovery_evidence_json TEXT NOT NULL DEFAULT '{}' CHECK (
    json_valid(discovery_evidence_json) AND json_type(discovery_evidence_json) = 'object'
);

ALTER TABLE transcripts ADD COLUMN metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (
    json_valid(metrics_json) AND json_type(metrics_json) = 'object'
);

-- Append-only audit log: every gate evaluation, allowed or refused, lands here
-- with structured reasons and a snapshot of the evidence that was evaluated.
CREATE TABLE rights_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
    podcast_id INTEGER REFERENCES podcasts (id) ON DELETE SET NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    reasons_json TEXT NOT NULL DEFAULT '[]' CHECK (
        json_valid(reasons_json) AND json_type(reasons_json) = 'array'
    ),
    evidence_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(evidence_json) AND json_type(evidence_json) = 'object'
    ),
    policy_version TEXT NOT NULL,
    checked_by TEXT NOT NULL,
    checked_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX idx_rights_checks_source ON rights_checks (source_id, id DESC);
CREATE INDEX idx_rights_checks_podcast ON rights_checks (podcast_id, id DESC);
