"""Ordered pipeline stages and the task executors behind them.

Most stages are backed by a ``BaseAgent`` implementation. Deterministic gates
(rights verification, quality control) follow the same task contract so every
decision, retry and refusal is durable and auditable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StageDefinition:
    order: int
    key: str
    title: str
    agent_name: str
    description: str
    depends_on: tuple[str, ...] = ()


PIPELINE_STAGES: tuple[StageDefinition, ...] = (
    StageDefinition(
        order=1,
        key="research",
        title="Researcher",
        agent_name="researcher",
        description=(
            "Searches a public podcast directory, fetches candidate RSS feeds and "
            "official pages, and records licence evidence for each source and its episodes."
        ),
    ),
    StageDefinition(
        order=2,
        key="rights_check",
        title="Rights Gate",
        agent_name="rights_gate",
        description=(
            "Deterministic gate: re-evaluates stored licence flags, evidence URL, terms "
            "and policy, records every refusal reason, and only cleared sources may be ingested."
        ),
        depends_on=("research",),
    ),
    StageDefinition(
        order=3,
        key="ingestion",
        title="Episode Ingestor",
        agent_name="ingestor",
        description=(
            "Downloads cleared episode audio with resumable HTTP ranges, verifies SHA-256 "
            "content identity and refuses duplicate episodes before transcription."
        ),
        depends_on=("rights_check",),
    ),
    StageDefinition(
        order=4,
        key="transcription",
        title="Transcriber",
        agent_name="transcriber",
        description=(
            "Transcribes cleared audio with Faster-Whisper (CPU int8), writing the model, "
            "segments and word-level timestamps to SQLite and reporting RAM and timing metrics."
        ),
        depends_on=("ingestion",),
    ),
    StageDefinition(
        order=5,
        key="clip_detection",
        title="Clip Detector",
        agent_name="clip_detector",
        description=(
            "Selects self-contained 20-60 second moments and assigns a 0-100 Viral Score "
            "with hook, emotion, clarity, novelty and retention subscores."
        ),
        depends_on=("transcription",),
    ),
    StageDefinition(
        order=6,
        key="editing",
        title="Editor",
        agent_name="editor",
        description=(
            "Renders 1080x1920 9:16 clips with word-synchronised dynamic captions, "
            "smart crop, zooms and loudness-normalised original audio."
        ),
        depends_on=("clip_detection",),
    ),
    StageDefinition(
        order=7,
        key="quality_control",
        title="Quality Gate",
        agent_name="quality_gate",
        description=(
            "Deterministic gate planned before publishing: verifies 1080x1920 9:16, "
            "20-60 s duration, streams, loudness and subtitle sync with FFprobe."
        ),
        depends_on=("editing",),
    ),
    StageDefinition(
        order=8,
        key="seo",
        title="SEO Agent",
        agent_name="seo",
        description=(
            "Generates English titles, descriptions, tags and hashtags from the clip "
            "transcript, source attribution and analytics insights."
        ),
        depends_on=("quality_control",),
    ),
    StageDefinition(
        order=9,
        key="publishing",
        title="Publisher",
        agent_name="publisher",
        description=(
            "Uploads QC-passed renders through the official YouTube Data API and tracks "
            "the publication lifecycle."
        ),
        depends_on=("seo",),
    ),
    StageDefinition(
        order=10,
        key="analytics",
        title="Analytics",
        agent_name="analytics",
        description=(
            "Captures views and retention, evaluates published clips and stores insights "
            "that calibrate future clip selection and SEO."
        ),
        depends_on=("publishing",),
    ),
)

STAGES_BY_KEY: dict[str, StageDefinition] = {stage.key: stage for stage in PIPELINE_STAGES}
STAGES_BY_AGENT: dict[str, StageDefinition] = {
    stage.agent_name: stage for stage in PIPELINE_STAGES
}
