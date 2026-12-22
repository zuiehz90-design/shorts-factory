"""Quality Gate agent: measured ffprobe/ffmpeg/ASS checks on rendered Shorts."""

from __future__ import annotations

import asyncio
from typing import Any

from shorts_factory.agents.base import (
    AgentError,
    AgentResult,
    AgentTask,
    BaseAgent,
    NextTask,
    PermanentAgentError,
)
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.quality import QualityGateService
from shorts_factory.rights import RightsGate


class QualityGateAgent(BaseAgent):
    name = "quality_gate"
    title = "Quality Gate"
    description = (
        "Deterministic quality gate: measures rendered MP4 resolution, fps, duration, "
        "audio stream, loudnorm loudness, subtitle event alignment and output integrity, "
        "persisting every measured check and any failure reason."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.gate = RightsGate(database)
        self.service = QualityGateService(database, settings)

    @staticmethod
    def _render_id(payload: dict[str, Any]) -> int:
        raw = payload.get("render_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError("Payload field 'render_id' must be a positive integer.")
        return raw

    def _source_ids(self, render_id: int) -> tuple[int, int, int]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT r.clip_id, c.podcast_id, p.source_id
                FROM renders r
                JOIN clips c ON c.id = r.clip_id
                JOIN podcasts p ON p.id = c.podcast_id
                WHERE r.id = ?
                """,
                (render_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Render {render_id} was not found.")
        return int(row["clip_id"]), int(row["podcast_id"]), int(row["source_id"])

    async def execute(self, task: AgentTask) -> AgentResult:
        render_id = self._render_id(task.payload)
        clip_id, podcast_id, source_id = self._source_ids(render_id)
        rights_result = self.gate.evaluate(
            source_id,
            podcast_id=podcast_id,
            checked_by="quality_gate",
        )
        if not rights_result.allowed:
            reasons = "; ".join(
                f"{reason.code}: {reason.message}" for reason in rights_result.reasons
            )
            raise PermanentAgentError(
                f"Rights gate refused render {render_id} before quality control "
                f"(source {source_id}): {reasons}"
            )
        try:
            report = await asyncio.to_thread(self.service.evaluate_render, render_id)
        except PermanentAgentError:
            raise
        except AgentError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AgentError(
                f"Quality gate failed to evaluate render {render_id}: "
                f"{type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        failed_checks = [name for name, check in report.checks.items() if not check["passed"]]
        next_tasks: list[NextTask] = []
        if report.passed:
            next_tasks.append(
                NextTask(
                    agent_name="seo",
                    idempotency_key=f"seo:clip:{clip_id}",
                    payload={"clip_id": clip_id},
                    priority=10,
                )
            )
        output = {
            "status": "passed" if report.passed else "failed",
            "passed": report.passed,
            "render_id": render_id,
            "clip_id": clip_id,
            "podcast_id": podcast_id,
            "rights_check_id": rights_result.check_id,
            "qc_status": report.qc_status,
            "render_status": report.render_status,
            "clip_status": report.clip_status,
            "failed_checks": failed_checks,
            "reasons": report.reasons,
            "checks": report.checks,
            "measured": report.measured,
            "checked_at": report.checked_at,
            "next_task_keys": [task.idempotency_key for task in next_tasks],
        }
        metrics: dict[str, float | int] = {
            "passed": int(report.passed),
            "failed_check_count": len(failed_checks),
            "check_count": len(report.checks),
        }
        loudness = report.measured.get("loudness")
        if isinstance(loudness, dict):
            integrated = loudness.get("integrated_lufs")
            true_peak = loudness.get("true_peak_db")
            if isinstance(integrated, (int, float)) and not isinstance(integrated, bool):
                metrics["integrated_lufs"] = float(integrated)
            if isinstance(true_peak, (int, float)) and not isinstance(true_peak, bool):
                metrics["true_peak_db"] = float(true_peak)
        if report.passed:
            notes = (
                f"Quality gate passed render {render_id} for clip {clip_id}: "
                f"{len(report.checks)} measured checks passed; loudness "
                f"{loudness.get('integrated_lufs') if isinstance(loudness, dict) else None} "
                f"LUFS; subtitles aligned to words."
            )
        else:
            notes = (
                f"Quality gate rejected render {render_id} for clip {clip_id}: "
                + "; ".join(f"{item['code']}: {item['message']}" for item in report.reasons)
            )
        return AgentResult(
            output=output,
            metrics=metrics,
            notes=notes[:2000],
            next_tasks=next_tasks,
        )
