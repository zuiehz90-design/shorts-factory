"""Episode ingestion agent stage: rights gate -> resumable deduplicated download."""

from __future__ import annotations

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


def _numeric_metrics(metrics: dict[str, Any]) -> dict[str, float | int]:
    return {
        key: value
        for key, value in metrics.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


class IngestorAgent(BaseAgent):
    name = "ingestor"
    title = "Episode Ingestor"
    description = (
        "Re-checks the rights gate, downloads approved episode audio with resumable HTTP "
        "ranges, verifies SHA-256 content identity and refuses duplicate episodes."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.gate = RightsGate(database)
        self.ingestor = EpisodeIngestor(database, settings)

    @staticmethod
    def _podcast_id(payload: dict[str, Any]) -> int:
        raw = payload.get("podcast_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError("Payload field 'podcast_id' must be a positive integer.")
        return raw

    def _source_id_for_podcast(self, podcast_id: int) -> int:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT source_id FROM podcasts WHERE id = ?", (podcast_id,)
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Podcast {podcast_id} was not found.")
        return int(row["source_id"])

    async def execute(self, task: AgentTask) -> AgentResult:
        podcast_id = self._podcast_id(task.payload)
        source_id = self._source_id_for_podcast(podcast_id)

        # Defense in depth: never download audio without a fresh gate approval.
        rights_result = self.gate.evaluate(
            source_id,
            podcast_id=podcast_id,
            checked_by="ingestor",
        )
        if not rights_result.allowed:
            reasons = "; ".join(
                f"{reason.code}: {reason.message}" for reason in rights_result.reasons
            )
            raise PermanentAgentError(
                f"Rights gate refused podcast {podcast_id} (source {source_id}): {reasons}"
            )

        result = await self.ingestor.ingest(podcast_id)
        if result.status == "duplicate":
            return AgentResult(
                output={
                    "status": "duplicate",
                    "podcast_id": podcast_id,
                    "source_id": source_id,
                    "rights_check_id": rights_result.check_id,
                    "duplicate_of_podcast_id": result.duplicate_of_podcast_id,
                    "duplicate_reason": result.duplicate_reason,
                },
                metrics={"duplicate": 1},
                notes=(
                    f"Podcast {podcast_id} matched existing episode "
                    f"{result.duplicate_of_podcast_id} ({result.duplicate_reason}); "
                    "not ingested twice."
                ),
            )

        next_tasks = [
            NextTask(
                agent_name="transcriber",
                idempotency_key=f"transcribe:podcast:{podcast_id}",
                payload={"podcast_id": podcast_id},
                priority=10,
            )
        ]
        metrics = _numeric_metrics(
            {
                "bytes_total": result.bytes_total,
                "resumed_from_bytes": result.resumed_from_bytes,
                "download_attempts": result.download_attempts,
                "duration_ms": result.duration_ms or 0,
            }
        )
        return AgentResult(
            output={
                "status": result.status,
                "podcast_id": podcast_id,
                "source_id": source_id,
                "rights_check_id": rights_result.check_id,
                "ingestion": {
                    "status": result.status,
                    "local_audio_path": result.local_audio_path,
                    "content_sha256": result.content_sha256,
                    "bytes_total": result.bytes_total,
                    "resumed_from_bytes": result.resumed_from_bytes,
                    "duplicate_of_podcast_id": result.duplicate_of_podcast_id,
                    "duplicate_reason": result.duplicate_reason,
                    "download_attempts": result.download_attempts,
                    "duration_ms": result.duration_ms,
                },
                "next_task_keys": [next_tasks[0].idempotency_key],
            },
            metrics=metrics,
            notes=(
                f"Ingested podcast {podcast_id}: {result.status}, {result.bytes_total} bytes, "
                f"SHA-256 {result.content_sha256}."
            )[:2000],
            next_tasks=next_tasks,
        )
