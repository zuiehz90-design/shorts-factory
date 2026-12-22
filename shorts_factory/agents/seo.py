"""SEO Agent: deterministic English metadata from the actual clip transcript."""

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
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.seo import (
    SEO_MODEL,
    SEO_PROMPT_VERSION,
    SEO_QUALITATIVE_PASS,
    SeoService,
)


class SeoAgent(BaseAgent):
    name = "seo"
    title = "SEO Agent"
    description = (
        "Generates English title, description with source/licence credit, tags and "
        "hashtags deterministically from the actual clip transcript and stores them "
        "once per clip in SQLite, then enqueues the Publisher."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.service = SeoService(database, settings)

    @staticmethod
    def _clip_id(payload: dict[str, Any]) -> int:
        raw = payload.get("clip_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError("Payload field 'clip_id' must be a positive integer.")
        return raw

    async def execute(self, task: AgentTask) -> AgentResult:
        clip_id = self._clip_id(task.payload)
        try:
            metadata, outcome = await asyncio.to_thread(self.service.generate, clip_id)
        except PermanentAgentError:
            raise
        except (LookupError, ValueError) as exc:
            raise PermanentAgentError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - surfaced to orchestrator
            from shorts_factory.agents.base import AgentError

            raise AgentError(
                f"SEO generation failed for clip {clip_id}: {type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        next_task = NextTask(
            agent_name="publisher",
            idempotency_key=f"publish:clip:{clip_id}",
            payload={"clip_id": clip_id},
            priority=10,
        )
        output: dict[str, Any] = {
            "status": "metadata_ready",
            "clip_id": clip_id,
            "render_id": outcome.render_id,
            "created": outcome.created,
            "updated": outcome.updated,
            "seo_model": SEO_MODEL,
            "prompt_version": SEO_PROMPT_VERSION,
            "qualitative_pass": SEO_QUALITATIVE_PASS,
            "metadata": metadata,
            "next_task_keys": [next_task.idempotency_key],
        }
        metrics: dict[str, float | int] = {
            "created": int(outcome.created),
            "updated": int(outcome.updated),
            "title_length": outcome.title_length,
            "description_length": outcome.description_length,
            "tag_count": len(outcome.tags),
            "hashtag_count": len(outcome.hashtags),
            "tags_total_chars": outcome.tags_total_chars,
            "keyword_count": outcome.keyword_count,
        }
        action = (
            'created'
            if outcome.created
            else 'updated'
            if outcome.updated
            else 'unchanged'
        )
        notes = (
            f"SEO metadata {action} "
            f"for clip {clip_id}: title {outcome.title_length}/100 chars, "
            f"{len(outcome.tags)} tags ({outcome.tags_total_chars}/500 chars), "
            f"{len(outcome.hashtags)} hashtags; deterministic engine, no LLM pass."
        )
        return AgentResult(
            output=output,
            metrics=metrics,
            notes=notes[:2000],
            next_tasks=[next_task],
        )
