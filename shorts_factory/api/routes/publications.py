"""API routes exposing SEO metadata and per-clip YouTube publications."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import status as http_status

from shorts_factory.agents.base import PermanentAgentError, TaskSpec
from shorts_factory.api.schemas import (
    PublicationInfo,
    PublicationsResponse,
    PublishTaskResponse,
    SeoMetadataInfo,
    SeoTaskResponse,
)
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.publishing import (
    PublishBlockedError,
    PublishError,
    PublishingService,
)
from shorts_factory.seo import SeoService
from shorts_factory.youtube_auth import build_preflight

router = APIRouter(tags=["publishing"])


def _require_clip(database: Database, clip_id: int) -> None:
    with database.connection() as conn:
        row = conn.execute("SELECT id FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Clip {clip_id} was not found.",
        )


@router.get(
    "/clips/{clip_id}/seo",
    response_model=SeoMetadataInfo,
    summary="Stored deterministic SEO metadata for one clip",
)
def get_clip_seo(clip_id: int, request: Request) -> SeoMetadataInfo:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    _require_clip(database, clip_id)
    metadata = SeoService(database, settings).get_metadata(clip_id)
    if metadata is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail={
                "error": "seo_metadata_missing",
                "message": f"No SEO metadata has been stored for clip {clip_id}.",
                "clip_id": clip_id,
            },
        )
    return SeoMetadataInfo(**metadata)


@router.post(
    "/clips/{clip_id}/seo",
    response_model=SeoTaskResponse,
    summary="Submit (or inspect) the durable SEO Agent task for one clip",
)
def create_clip_seo(
    clip_id: int,
    request: Request,
    force: bool = Query(default=False),
) -> SeoTaskResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    orchestrator: Orchestrator = request.app.state.orchestrator
    _require_clip(database, clip_id)
    service = SeoService(database, settings)
    metadata = service.get_metadata(clip_id)
    key = (
        f"seo:clip:{clip_id}:manual:{to_iso(utc_now())}"
        if force
        else f"seo:clip:{clip_id}"
    )
    task, _ = orchestrator.submit_task(
        TaskSpec(
            agent_name="seo",
            idempotency_key=key,
            payload={"clip_id": clip_id},
            priority=10,
        )
    )
    message = None
    if metadata is not None and task.status != "succeeded":
        message = (
            "SEO metadata already exists for this clip; the durable task record is "
            "idempotent unless force=true is requested."
        )
    return SeoTaskResponse(
        task=task,
        metadata=SeoMetadataInfo(**metadata) if metadata is not None else None,
        message=message,
    )


@router.get(
    "/publications",
    response_model=PublicationsResponse,
    summary="Per-clip YouTube publication records plus OAuth readiness",
)
def list_publications(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> PublicationsResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    service = PublishingService(database, settings)
    publications = [
        PublicationInfo(**payload)
        for payload in service.list_publications(limit=limit)
    ]
    preflight = build_preflight(settings)
    return PublicationsResponse(
        count=len(publications),
        publications=publications,
        oauth_ready=preflight.ready,
        blockers=preflight.blockers,
    )


@router.get(
    "/clips/{clip_id}/publication",
    response_model=PublicationInfo,
    summary="YouTube publication record for one clip",
)
def get_clip_publication(clip_id: int, request: Request) -> PublicationInfo:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    _require_clip(database, clip_id)
    publication = PublishingService(database, settings).get_publication(clip_id)
    if publication is None:
        preflight = build_preflight(settings)
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail={
                "error": "publication_missing",
                "message": f"No YouTube publication record exists for clip {clip_id}.",
                "clip_id": clip_id,
                "blockers": preflight.blockers,
            },
        )
    return PublicationInfo(**publication)


@router.post(
    "/clips/{clip_id}/publish",
    response_model=PublishTaskResponse,
    summary="Refuse with exact blockers or queue a durable YouTube upload task",
)
def publish_clip(
    clip_id: int,
    request: Request,
) -> PublishTaskResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    orchestrator: Orchestrator = request.app.state.orchestrator
    _require_clip(database, clip_id)
    service = PublishingService(database, settings)
    existing = service.get_publication(clip_id)
    preflight = build_preflight(settings)
    if existing is not None and existing.get("youtube_video_id") and existing.get(
        "status"
    ) in ("published", "processing"):
        return PublishTaskResponse(
            task=None,
            publication=PublicationInfo(**existing),
            oauth_ready=preflight.ready,
            blockers=preflight.blockers,
            message=f"Clip {clip_id} is already published on YouTube.",
        )
    if not preflight.ready:
        # Running the service while preflight is blocked performs no network I/O;
        # it persists the failed publication record with the exact blockers.
        try:
            service.publish_clip(clip_id)
        except PublishBlockedError as exc:
            publication = service.get_publication(clip_id)
            detail: dict[str, Any] = {
                "error": "youtube_publish_blocked",
                "message": str(exc),
                "blockers": exc.blockers,
                "publication_id": exc.publication_id,
                "publication": publication,
            }
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT, detail=detail
            ) from exc
        except (PublishError, PermanentAgentError) as exc:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail={
                    "error": "youtube_publish_precondition_failed",
                    "message": str(exc),
                    "blockers": [str(exc)],
                },
            ) from exc
        except Exception as exc:  # noqa: BLE001 - unexpected blocker diagnostics
            raise HTTPException(
                status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "error": "youtube_publish_error",
                    "message": f"{type(exc).__name__}: {exc}",
                    "blockers": [str(exc)],
                },
            ) from exc
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={
                "error": "youtube_publish_blocked",
                "message": "YouTube publishing preflight blocked without a specific error.",
                "blockers": preflight.blockers,
            },
        )
    key = f"publish:clip:{clip_id}:manual:{to_iso(utc_now())}"
    task, _ = orchestrator.submit_task(
        TaskSpec(
            agent_name="publisher",
            idempotency_key=key,
            payload={"clip_id": clip_id},
            priority=10,
        )
    )
    return PublishTaskResponse(
        task=task,
        publication=PublicationInfo(**existing) if existing is not None else None,
        oauth_ready=True,
        blockers=[],
        message=(
            "YouTube OAuth is ready; durable Publisher task queued and will be "
            "executed by the scheduler worker."
        ),
    )
