"""Transcriber agent: rights gate -> resumable ingestion -> Faster-Whisper.

The rights gate runs inside the agent before any download or transcription, so
a task can never bypass it. Ingestion deduplicates by content and resumes
interrupted downloads; transcription persists segments and word timestamps.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from shorts_factory.agents.base import (
    AgentResult,
    AgentTask,
    BaseAgent,
    NextTask,
    PermanentAgentError,
)
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import EpisodeIngestor
from shorts_factory.rights import RightsGate
from shorts_factory.transcription import TranscriptionService


def _numeric_metrics(metrics: dict[str, Any]) -> dict[str, float | int]:
    return {
        key: value
        for key, value in metrics.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


class TranscriberAgent(BaseAgent):
    name = "transcriber"
    title = "Transcriber"
    description = (
        "Re-checks the rights gate, downloads approved episode audio with resume and "
        "content dedupe, then transcribes it with Faster-Whisper word timestamps."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.gate = RightsGate(database)
        self.ingestor = EpisodeIngestor(database, settings)
        self.transcription = TranscriptionService(database, settings)

    def _clip_next_task(self, podcast_id: int) -> NextTask:
        return NextTask(
            agent_name="clip_detector",
            idempotency_key=f"clip_detect:podcast:{podcast_id}:v1",
            payload={
                "podcast_id": podcast_id,
                "max_clips": self.settings.clip_max_candidates,
                "render_top_n": self.settings.clip_render_top_n,
            },
            priority=10,
        )

    @staticmethod
    def _podcast_id(payload: dict[str, Any]) -> int:
        raw = payload.get("podcast_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError("Payload field 'podcast_id' must be a positive integer.")
        return raw

    def _load_podcast(self, podcast_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT p.id, p.source_id, p.title, p.status, p.metadata_json,
                       p.local_audio_path, p.content_sha256, p.duration_ms
                FROM podcasts p
                WHERE p.id = ?
                """,
                (podcast_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Podcast {podcast_id} was not found.")
        return dict(row)

    def _existing_transcript(self, podcast_id: int) -> dict[str, Any] | None:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT id, model, language, language_probability, duration_ms,
                       segment_count, word_count, metrics_json
                FROM transcripts
                WHERE podcast_id = ? AND status = 'completed'
                """,
                (podcast_id,),
            ).fetchone()
        if row is None:
            return None
        metrics: dict[str, Any] = {}
        try:
            parsed = json.loads(row["metrics_json"] or "{}")
            if isinstance(parsed, dict):
                metrics = parsed
        except ValueError:
            metrics = {}
        return {
            "transcript_id": int(row["id"]),
            "model": row["model"],
            "language": row["language"],
            "language_probability": row["language_probability"],
            "duration_ms": int(row["duration_ms"] or 0),
            "segment_count": int(row["segment_count"]),
            "word_count": int(row["word_count"]),
            "metrics": metrics,
        }

    async def execute(self, task: AgentTask) -> AgentResult:
        podcast_id = self._podcast_id(task.payload)
        podcast = self._load_podcast(podcast_id)

        # 1. Deterministic rights gate: always runs before ingestion/transcription.
        rights_result = self.gate.evaluate(
            int(podcast["source_id"]),
            podcast_id=podcast_id,
            checked_by="transcriber",
        )
        if not rights_result.allowed:
            reasons = "; ".join(
                f"{reason.code}: {reason.message}" for reason in rights_result.reasons
            )
            raise PermanentAgentError(
                f"Rights gate refused podcast {podcast_id} "
                f"(source {podcast['source_id']}): {reasons}"
            )

        # 2. Already transcribed: return the stored result without re-downloading.
        existing = self._existing_transcript(podcast_id)
        if existing is not None:
            existing_metrics = existing["metrics"]
            next_task = self._clip_next_task(podcast_id)
            return AgentResult(
                output={
                    "status": "already_transcribed",
                    "podcast_id": podcast_id,
                    "source_id": int(podcast["source_id"]),
                    "rights_check_id": rights_result.check_id,
                    "transcript": {
                        "transcript_id": existing["transcript_id"],
                        "model": existing["model"],
                        "language": existing["language"],
                        "language_probability": existing["language_probability"],
                        "duration_ms": existing["duration_ms"],
                        "segment_count": existing["segment_count"],
                        "word_count": existing["word_count"],
                    },
                    "metrics": existing_metrics,
                    "next_task_keys": [next_task.idempotency_key],
                },
                metrics=_numeric_metrics(existing_metrics),
                notes=(
                    f"Podcast {podcast_id} already has completed transcript "
                    f"#{existing['transcript_id']}; no work repeated."
                ),
                next_tasks=[next_task],
            )

        # 3. Resumable, content-deduplicated ingestion.
        ingest_result = await self.ingestor.ingest(podcast_id)
        if ingest_result.status == "duplicate":
            duplicate_transcript = (
                self._existing_transcript(ingest_result.duplicate_of_podcast_id)
                if ingest_result.duplicate_of_podcast_id is not None
                else None
            )
            return AgentResult(
                output={
                    "status": "duplicate",
                    "podcast_id": podcast_id,
                    "source_id": int(podcast["source_id"]),
                    "rights_check_id": rights_result.check_id,
                    "duplicate_of_podcast_id": ingest_result.duplicate_of_podcast_id,
                    "duplicate_reason": ingest_result.duplicate_reason,
                    "existing_transcript_id": (
                        duplicate_transcript["transcript_id"]
                        if duplicate_transcript is not None
                        else None
                    ),
                },
                metrics={"duplicate": 1},
                notes=(
                    f"Podcast {podcast_id} matched existing episode "
                    f"{ingest_result.duplicate_of_podcast_id} "
                    f"({ingest_result.duplicate_reason}); not ingested or transcribed again."
                ),
            )

        # 4. Real Faster-Whisper transcription in a worker thread.
        result = await asyncio.to_thread(self.transcription.transcribe, podcast_id)
        numeric = _numeric_metrics(result.metrics)
        next_task = self._clip_next_task(podcast_id)
        peak = result.metrics.get("rss_peak_mb")
        rtf = result.metrics.get("real_time_factor")
        notes = (
            f"Transcribed podcast {podcast_id} with {result.model} ({result.segment_count} "
            f"segments, {result.word_count} words); peak RSS {peak} MB, RTF {rtf}."
        )
        return AgentResult(
            output={
                "status": "transcribed" if result.status == "completed" else result.status,
                "podcast_id": podcast_id,
                "source_id": int(podcast["source_id"]),
                "rights_check_id": rights_result.check_id,
                "transcript": {
                    "transcript_id": result.transcript_id,
                    "model": result.model,
                    "language": result.language,
                    "language_probability": result.language_probability,
                    "duration_ms": result.duration_ms,
                    "segment_count": result.segment_count,
                    "word_count": result.word_count,
                },
                "ingestion": {
                    "status": ingest_result.status,
                    "local_audio_path": ingest_result.local_audio_path,
                    "content_sha256": ingest_result.content_sha256,
                    "bytes_total": ingest_result.bytes_total,
                    "resumed_from_bytes": ingest_result.resumed_from_bytes,
                    "download_attempts": ingest_result.download_attempts,
                },
                "metrics": result.metrics,
                "next_task_keys": [next_task.idempotency_key],
            },
            metrics=numeric,
            notes=notes[:2000],
            next_tasks=[next_task],
        )
