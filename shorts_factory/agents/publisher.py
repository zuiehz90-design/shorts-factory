"""Publisher Agent: real YouTube Data API v3 resumable upload or explicit blocker."""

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
from shorts_factory.publishing import (
    PublishBlockedError,
    PublishError,
    PublishingService,
)


class PublisherAgent(BaseAgent):
    name = "publisher"
    title = "Publisher"
    description = (
        "Uploads QC-passed renders to YouTube through the official Data API v3 "
        "resumable upload protocol using installed-app OAuth, token refresh and "
        "quota-aware error handling; refuses honestly when OAuth is not configured."
    )

    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        service: PublishingService | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self.service = service or PublishingService(database, settings)

    @staticmethod
    def _clip_id(payload: dict[str, Any]) -> int:
        raw = payload.get("clip_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise PermanentAgentError("Payload field 'clip_id' must be a positive integer.")
        return raw

    async def execute(self, task: AgentTask) -> AgentResult:
        clip_id = self._clip_id(task.payload)
        try:
            outcome = await asyncio.to_thread(self.service.publish_clip, clip_id)
        except PublishBlockedError as exc:
            raise PermanentAgentError(str(exc)) from exc
        except PublishError as exc:
            if exc.retryable:
                raise AgentError(str(exc), retryable=True) from exc
            raise PermanentAgentError(str(exc)) from exc
        except PermanentAgentError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to orchestrator
            raise AgentError(
                f"Publisher failed for clip {clip_id}: {type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        next_task = NextTask(
            agent_name="analytics",
            idempotency_key=f"analytics:publication:{outcome.publication_id}",
            payload={"publication_id": outcome.publication_id, "clip_id": clip_id},
            priority=10,
        )
        artifacts: list[Artifact] = []
        if outcome.youtube_url:
            artifacts.append(
                Artifact(
                    kind="publication",
                    path=outcome.youtube_url,
                    media_type="text/uri-list",
                    description=f"YouTube publication #{outcome.publication_id}",
                )
            )
        output: dict[str, Any] = {
            "status": outcome.status,
            "clip_id": clip_id,
            "publication_id": outcome.publication_id,
            "render_id": outcome.render_id,
            "already_published": outcome.already_published,
            "youtube_video_id": outcome.youtube_video_id,
            "youtube_url": outcome.youtube_url,
            "privacy_status": outcome.privacy_status,
            "title": outcome.title,
            "upload_bytes_sent": outcome.upload_bytes_sent,
            "file_size_bytes": outcome.file_size_bytes,
            "blocker": outcome.blocker,
            "quota_exceeded": outcome.quota_exceeded,
            "oauth_ready": True,
            "next_task_keys": [next_task.idempotency_key],
        }
        metrics: dict[str, float | int] = {
            "publication_id": outcome.publication_id,
            "already_published": int(outcome.already_published),
            "upload_bytes_sent": outcome.upload_bytes_sent,
            "file_size_bytes": outcome.file_size_bytes,
        }
        notes = (
            f"Clip {clip_id} is already published as {outcome.youtube_video_id}."
            if outcome.already_published
            else f"Uploaded clip {clip_id} to YouTube as {outcome.youtube_video_id} "
            f"({outcome.upload_bytes_sent} bytes, publication #{outcome.publication_id})."
        )
        return AgentResult(
            output=output,
            artifacts=artifacts,
            metrics=metrics,
            notes=notes[:2000],
            next_tasks=[next_task],
        )
