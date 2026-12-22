"""Editor agent: rights gate -> real FFmpeg vertical render -> Quality Gate."""

from __future__ import annotations

import asyncio
from typing import Any

from shorts_factory.agents.base import (
    AgentError,
    AgentResult,
    AgentTask,
    Artifact,
    BaseAgent,
    NextTask,
    PermanentAgentError,
)
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.rendering import RenderingService
from shorts_factory.rights import RightsGate


def _numeric_metrics(metrics: dict[str, Any]) -> dict[str, float | int]:
    return {
        key: value
        for key, value in metrics.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


class EditorAgent(BaseAgent):
    name = "editor"
    title = "Editor"
    description = (
        "Renders a 1080x1920 30 fps MP4 from the episode audio and artwork with "
        "word-synchronised Hormozi captions, zoom motion and loudnorm audio, then "
        "hands the render to the measured Quality Gate."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.gate = RightsGate(database)
        self.renderer = RenderingService(database, settings)

    @staticmethod
    def _clip_id(payload: dict[str, Any]) -> int:
        raw = payload.get("clip_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError("Payload field 'clip_id' must be a positive integer.")
        return raw

    def _clip_source(self, clip_id: int) -> tuple[int, int]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT c.podcast_id, p.source_id
                FROM clips c
                JOIN podcasts p ON p.id = c.podcast_id
                WHERE c.id = ?
                """,
                (clip_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Clip {clip_id} was not found.")
        return int(row["podcast_id"]), int(row["source_id"])

    async def execute(self, task: AgentTask) -> AgentResult:
        clip_id = self._clip_id(task.payload)
        podcast_id, source_id = self._clip_source(clip_id)
        rights_result = self.gate.evaluate(
            source_id,
            podcast_id=podcast_id,
            checked_by="editor",
        )
        if not rights_result.allowed:
            reasons = "; ".join(
                f"{reason.code}: {reason.message}" for reason in rights_result.reasons
            )
            raise PermanentAgentError(
                f"Rights gate refused clip {clip_id} before rendering "
                f"(source {source_id}): {reasons}"
            )

        try:
            outcome = await asyncio.to_thread(self.renderer.render_clip, clip_id)
        except PermanentAgentError:
            raise
        except AgentError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep the failure visible to orchestrator
            raise AgentError(
                f"Editor failed for clip {clip_id}: {type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        next_tasks = [
            NextTask(
                agent_name="quality_gate",
                idempotency_key=f"qc:render:{outcome.render_id}",
                payload={"render_id": outcome.render_id, "clip_id": clip_id},
                priority=10,
            )
        ]
        artifacts: list[Artifact] = []
        if outcome.output_path:
            artifacts.append(
                Artifact(
                    kind="video",
                    path=outcome.output_path,
                    media_type="video/mp4",
                    description=(
                        f"Vertical Short render v{outcome.version} for clip {clip_id}"
                    ),
                )
            )
        if outcome.thumbnail_path:
            artifacts.append(
                Artifact(
                    kind="thumbnail",
                    path=outcome.thumbnail_path,
                    media_type="image/jpeg",
                    description=f"Extracted thumbnail for clip {clip_id}",
                )
            )
        output = {
            "status": outcome.status,
            "clip_id": clip_id,
            "podcast_id": podcast_id,
            "render_id": outcome.render_id,
            "render_version": outcome.version,
            "already_rendered": outcome.already_rendered,
            "rights_check_id": rights_result.check_id,
            "output_path": outcome.output_path,
            "thumbnail_path": outcome.thumbnail_path,
            "width": outcome.width,
            "height": outcome.height,
            "fps": outcome.fps,
            "duration_ms": outcome.duration_ms,
            "file_size_bytes": outcome.file_size_bytes,
            "video_codec": outcome.video_codec,
            "audio_codec": outcome.audio_codec,
            "qc_status": outcome.qc_status,
            "ass_path": outcome.ass_path,
            "caption_event_count": outcome.caption_event_count,
            "edit_plan": outcome.edit_plan,
            "metrics": outcome.metrics,
            "next_task_keys": [next_task.idempotency_key for next_task in next_tasks],
        }
        metrics = _numeric_metrics(outcome.metrics)
        metrics.update(
            {
                "duration_ms": outcome.duration_ms,
                "width": outcome.width,
                "height": outcome.height,
                "fps": outcome.fps,
                "caption_event_count": outcome.caption_event_count,
            }
        )
        peak = outcome.metrics.get("ffmpeg_peak_rss_mb")
        elapsed = outcome.metrics.get("ffmpeg_elapsed_seconds")
        notes = (
            f"Rendered clip {clip_id} as render #{outcome.render_id} v{outcome.version}: "
            f"{outcome.width}x{outcome.height}@{outcome.fps} fps, "
            f"{outcome.duration_ms} ms, {outcome.caption_event_count} word-synced caption "
            f"events; FFmpeg elapsed {elapsed}s, peak RSS {peak} MB, "
            f"{outcome.file_size_bytes} bytes."
        )
        return AgentResult(
            output=output,
            artifacts=artifacts,
            metrics=metrics,
            notes=notes[:2000],
            next_tasks=next_tasks,
        )
