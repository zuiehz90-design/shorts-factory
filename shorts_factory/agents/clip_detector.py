"""Clip Detector agent: deterministic viral scoring over the stored transcript."""

from __future__ import annotations

import asyncio
from typing import Any

from shorts_factory.agents.base import (
    AgentResult,
    AgentTask,
    BaseAgent,
    NextTask,
    PermanentAgentError,
)
from shorts_factory.clipping import ClipDetectionService, StoredClip
from shorts_factory.config import Settings
from shorts_factory.database import Database


def _clip_payload(clip: StoredClip) -> dict[str, Any]:
    return {
        "clip_id": clip.clip_id,
        "start_ms": clip.start_ms,
        "end_ms": clip.end_ms,
        "duration_ms": clip.duration_ms,
        "duration_seconds": round(clip.duration_ms / 1000.0, 3),
        "text": clip.text,
        "hook": clip.hook,
        "title": clip.title,
        "status": clip.status,
        "total_score": clip.total_score,
        "dedupe_hash": clip.dedupe_hash,
        "created": clip.created,
        "score_updated": clip.score_updated,
        "reasoning": clip.reasoning,
    }


class ClipDetectorAgent(BaseAgent):
    name = "clip_detector"
    title = "Clip Detector"
    description = (
        "Scores sentence-aligned 20-60 s transcript passages with the explicit deterministic "
        "viral rubric, persists distinct non-overlapping clips and reasoning, and hands the "
        "top clip(s) to the Editor."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.service = ClipDetectionService(database, settings)

    @staticmethod
    def _positive_int(payload: dict[str, Any], key: str, *, required: bool) -> int | None:
        raw = payload.get(key)
        if raw is None and not required:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError(f"Payload field '{key}' must be a positive integer.")
        return raw

    async def execute(self, task: AgentTask) -> AgentResult:
        podcast_id = self._positive_int(task.payload, "podcast_id", required=True)
        assert podcast_id is not None
        max_clips = self._positive_int(task.payload, "max_clips", required=False)
        render_top_n = self._positive_int(task.payload, "render_top_n", required=False)
        try:
            detection = await asyncio.to_thread(
                self.service.detect_and_persist,
                podcast_id,
                max_clips=max_clips,
                render_top_n=render_top_n,
            )
        except LookupError as exc:
            raise PermanentAgentError(str(exc)) from exc
        except ValueError as exc:
            raise PermanentAgentError(str(exc)) from exc

        clips: list[StoredClip] = list(detection["clips"])
        if not clips:
            raise PermanentAgentError(
                f"Clip detector found no distinct clips for podcast {podcast_id}."
            )

        render_count = int(detection["render_top_n"])
        next_tasks: list[NextTask] = []
        for clip in clips[:render_count]:
            next_tasks.append(
                NextTask(
                    agent_name="editor",
                    idempotency_key=f"edit:clip:{clip.clip_id}",
                    payload={"clip_id": clip.clip_id},
                    priority=10,
                )
            )

        output = {
            "status": "clips_selected",
            "podcast_id": podcast_id,
            "transcript_id": detection["transcript_id"],
            "transcript_word_count": detection["transcript_word_count"],
            "candidates_scored": detection["candidates_scored"],
            "candidates_rejected_overlap": detection["candidates_rejected_overlap"],
            "selected_count": len(clips),
            "render_top_n": render_count,
            "clips": [_clip_payload(clip) for clip in clips],
            "duplicate_content_skipped": detection["duplicate_content_skipped"],
            "rubric_version": detection["rubric_version"],
            "scoring_model": detection["scoring_model"],
            "rubric_weights": detection["rubric_weights"],
            "weights_source": detection.get("weights_source", "base_rubric"),
            "weight_adjustment_id": detection.get("weight_adjustment_id"),
            "qualitative_pass": detection["qualitative_pass"],
            "next_task_keys": [next_task.idempotency_key for next_task in next_tasks],
        }
        metrics = {
            "candidates_scored": int(detection["candidates_scored"]),
            "selected_count": len(clips),
            "duplicate_content_skipped": len(detection["duplicate_content_skipped"]),
            "top_score": float(clips[0].total_score),
        }
        notes = (
            f"Detected {len(clips)} non-overlapping clip(s) for podcast {podcast_id} "
            f"from {detection['candidates_scored']} sentence-aligned candidates using "
            f"{detection['rubric_version']}; top score {clips[0].total_score:.2f}/100. "
            f"Deterministic engine only; optional LLM qualitative pass not used."
        )
        return AgentResult(
            output=output,
            metrics=metrics,
            notes=notes[:2000],
            next_tasks=next_tasks,
        )
