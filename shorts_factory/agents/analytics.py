"""Analytics Agent: real YouTube Analytics snapshots and logged calibration."""

from __future__ import annotations

import asyncio
from typing import Any

from shorts_factory.agents.base import (
    AgentError,
    AgentResult,
    AgentTask,
    BaseAgent,
    PermanentAgentError,
)
from shorts_factory.analytics import (
    AnalyticsApiError,
    AnalyticsBlockedError,
    AnalyticsService,
)
from shorts_factory.config import Settings
from shorts_factory.database import Database


class AnalyticsAgent(BaseAgent):
    name = "analytics"
    title = "Analytics"
    description = (
        "Ingests real view/retention metrics from the YouTube Analytics API for "
        "published videos, stores per-video snapshots and applies only real, logged, "
        "bounded scoring-weight calibration; reports honestly when no videos exist."
    )

    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        service: AnalyticsService | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self.service = service or AnalyticsService(database, settings)

    @staticmethod
    def _publication_id(payload: dict[str, Any]) -> int | None:
        raw = payload.get("publication_id")
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError(
                "Payload field 'publication_id' must be a positive integer when provided."
            )
        return raw

    async def execute(self, task: AgentTask) -> AgentResult:
        publication_id = self._publication_id(task.payload)
        try:
            result = await asyncio.to_thread(
                self.service.sync, publication_id=publication_id
            )
        except AnalyticsBlockedError as exc:
            raise PermanentAgentError(str(exc)) from exc
        except AnalyticsApiError as exc:
            if exc.retryable:
                raise AgentError(str(exc), retryable=True) from exc
            raise PermanentAgentError(str(exc)) from exc
        except PermanentAgentError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to orchestrator
            raise AgentError(
                f"Analytics failed: {type(exc).__name__}: {exc}", retryable=True
            ) from exc

        calibration = result.get("scoring_adjustment") or {}
        output: dict[str, Any] = {
            "status": result.get("status"),
            "message": result.get("message"),
            "published_video_count": int(result.get("published_video_count", 0)),
            "snapshots_created": int(result.get("snapshots_created", 0)),
            "videos_without_data": int(result.get("videos_without_data", 0)),
            "reports": result.get("reports", []),
            "scoring_adjustment": calibration,
            "real_data_available": bool(result.get("snapshots_created", 0)),
            "qualitative_pass": "not_used_deterministic_only",
        }
        metrics: dict[str, float | int] = {
            "published_video_count": int(result.get("published_video_count", 0)),
            "snapshots_created": int(result.get("snapshots_created", 0)),
            "videos_without_data": int(result.get("videos_without_data", 0)),
            "calibration_created": int(bool(calibration.get("created"))),
            "calibration_sample_size": int(calibration.get("sample_size", 0)),
        }
        adjustment = calibration.get("adjusted_weights")
        notes = str(result.get("message") or "Analytics completed.")
        if isinstance(adjustment, dict):
            notes += " Adjusted weights: " + ", ".join(
                f"{key}={value}" for key, value in adjustment.items()
            )
        return AgentResult(
            output=output,
            metrics=metrics,
            notes=notes[:2000],
        )
