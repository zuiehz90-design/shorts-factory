"""Rights Gate agent stage.

This stage is the durable decision point between discovery and ingestion. It
runs the deterministic ``RightsGate``, records an audit row for every decision
and enqueues an ``ingestor`` task only when the source and episode are cleared.
Refusals succeed as a policy outcome with ``allowed: false`` and reasons, but
never enqueue downstream work.
"""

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
from shorts_factory.rights import RightsGate


class RightsGateAgent(BaseAgent):
    name = "rights_gate"
    title = "Rights Gate"
    description = (
        "Deterministic gate: re-evaluates stored license flags, evidence URL, terms and "
        "policy; records every refusal reason and clears only reusable sources."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.gate = RightsGate(database)

    @staticmethod
    def _positive_int(payload: dict[str, Any], key: str, *, required: bool) -> int | None:
        raw = payload.get(key)
        if raw is None and not required:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError(f"Payload field '{key}' must be a positive integer.")
        return raw

    async def execute(self, task: AgentTask) -> AgentResult:
        payload = task.payload
        source_id = self._positive_int(payload, "source_id", required=True)
        assert source_id is not None
        podcast_id = self._positive_int(payload, "podcast_id", required=False)

        result = self.gate.evaluate(
            source_id,
            podcast_id=podcast_id,
            checked_by="rights_gate",
        )
        with self.database.connection() as conn:
            source = conn.execute(
                """
                SELECT s.id, s.name, s.url, s.site_url, s.license_id, s.rights_status,
                       l.name AS license_name, l.spdx_id AS license_spdx_id
                FROM sources s
                LEFT JOIN licenses l ON l.id = s.license_id
                WHERE s.id = ?
                """,
                (source_id,),
            ).fetchone()
            podcast = (
                conn.execute(
                    """
                    SELECT p.id, p.title, p.status, p.media_url, p.duration_ms
                    FROM podcasts p WHERE p.id = ?
                    """,
                    (podcast_id,),
                ).fetchone()
                if podcast_id is not None
                else None
            )

        reasons = [reason.model_dump() for reason in result.reasons]
        next_tasks: list[NextTask] = []
        if result.allowed and podcast_id is not None:
            next_tasks.append(
                NextTask(
                    agent_name="ingestor",
                    idempotency_key=f"ingest:podcast:{podcast_id}",
                    payload={"podcast_id": podcast_id},
                    priority=10,
                )
            )

        output: dict[str, Any] = {
            "status": "allowed" if result.allowed else "refused",
            "allowed": result.allowed,
            "source_id": source_id,
            "podcast_id": podcast_id,
            "rights_check_id": result.check_id,
            "policy_version": result.policy_version,
            "reasons": reasons,
            "source": (
                {
                    "id": int(source["id"]),
                    "name": source["name"],
                    "feed_url": source["url"],
                    "site_url": source["site_url"],
                    "license_id": source["license_id"],
                    "license_name": source["license_name"],
                    "license_spdx_id": source["license_spdx_id"],
                    "rights_status": source["rights_status"],
                }
                if source is not None
                else None
            ),
            "podcast": (
                {
                    "id": int(podcast["id"]),
                    "title": podcast["title"],
                    "status": podcast["status"],
                    "media_url": podcast["media_url"],
                    "duration_ms": podcast["duration_ms"],
                }
                if podcast is not None
                else None
            ),
        }
        if next_tasks:
            output["next_task_keys"] = [next_task.idempotency_key for next_task in next_tasks]

        if result.allowed:
            notes = (
                f"Rights gate allowed source {source_id}"
                + (f" / podcast {podcast_id}" if podcast_id is not None else "")
                + f" (check #{result.check_id})."
            )
        else:
            reason_summary = "; ".join(
                f"{reason.code}: {reason.message}" for reason in result.reasons
            )
            notes = (
                f"Rights gate refused source {source_id}"
                + (f" / podcast {podcast_id}" if podcast_id is not None else "")
                + f" (check #{result.check_id}): {reason_summary}"
            )

        return AgentResult(
            output=output,
            metrics={
                "allowed": int(result.allowed),
                "refusal_reason_count": len(result.reasons),
                "next_tasks": len(next_tasks),
            },
            notes=notes[:2000],
            next_tasks=next_tasks,
        )
