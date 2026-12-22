-- Clip detection, rendering and quality-gate support.
--
-- `clip_scores.features_json` stores the deterministic rubric's extracted
-- features and reasoning inputs alongside the human-readable rationale.
-- `renders.metrics_json` stores measured render runtime resources (peak RSS,
-- elapsed time, frame/output sizes) next to the edit plan and QC report.

ALTER TABLE clip_scores ADD COLUMN features_json TEXT NOT NULL DEFAULT '{}' CHECK (
    json_valid(features_json) AND json_type(features_json) = 'object'
);

ALTER TABLE renders ADD COLUMN metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (
    json_valid(metrics_json) AND json_type(metrics_json) = 'object'
);
