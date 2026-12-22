"""API routes exposing real YouTube Analytics data and scoring calibration."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import status as http_status

from shorts_factory.agents.base import TaskSpec
from shorts_factory.analytics import AnalyticsService
from shorts_factory.api.schemas import (
    AnalyticsInsightInfo,
    AnalyticsInsightsResponse,
    AnalyticsSnapshotInfo,
    AnalyticsSnapshotsResponse,
    AnalyticsSummaryResponse,
    AnalyticsSyncResponse,
)
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.youtube_auth import build_preflight

router = APIRouter(tags=["analytics"])


def _summary_message(summary: dict[str, object]) -> str:
    published = int(str(summary.get("published_video_count", 0)))
    snapshots = int(str(summary.get("snapshot_count", 0)))
    if published == 0:
        return (
            "No published YouTube videos exist; no analytics metrics were fetched "
            "and no scoring weights were changed. Nothing was invented."
        )
    if snapshots == 0:
        return (
            f"{published} published video(s) exist, but no real YouTube Analytics "
            "snapshots have been ingested yet; scoring weights are unchanged."
        )
    return (
        f"{snapshots} real YouTube Analytics snapshot(s) stored across {published} "
        "published video(s); scoring calibration uses only measured retention data."
    )


@router.get(
    "/analytics/summary",
    response_model=AnalyticsSummaryResponse,
    summary="Real analytics coverage and active scoring-weight calibration",
)
def analytics_summary(request: Request) -> AnalyticsSummaryResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    summary = AnalyticsService(database, settings).summary()
    return AnalyticsSummaryResponse(
        **summary,
        message=_summary_message(summary),
    )


@router.get(
    "/analytics/snapshots",
    response_model=AnalyticsSnapshotsResponse,
    summary="Stored YouTube Analytics snapshots per publication",
)
def list_analytics_snapshots(
    request: Request,
    publication_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=200, ge=1, le=1000),
) -> AnalyticsSnapshotsResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    snapshots = [
        AnalyticsSnapshotInfo(**item)
        for item in AnalyticsService(database, settings).list_snapshots(
            publication_id=publication_id, limit=limit
        )
    ]
    return AnalyticsSnapshotsResponse(count=len(snapshots), snapshots=snapshots)


@router.get(
    "/analytics/insights",
    response_model=AnalyticsInsightsResponse,
    summary="Logged analytics insights and scoring-weight calibration rationale",
)
def list_analytics_insights(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> AnalyticsInsightsResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    insights = [
        AnalyticsInsightInfo(**item)
        for item in AnalyticsService(database, settings).list_insights(limit=limit)
    ]
    return AnalyticsInsightsResponse(count=len(insights), insights=insights)


@router.post(
    "/analytics/sync",
    response_model=AnalyticsSyncResponse,
    summary="Report honestly when nothing is published, or queue real analytics sync",
)
def sync_analytics(request: Request) -> AnalyticsSyncResponse:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    orchestrator: Orchestrator = request.app.state.orchestrator
    service = AnalyticsService(database, settings)
    summary = service.summary()
    published = int(summary["published_video_count"])
    if published == 0:
        return AnalyticsSyncResponse(
            status="no_published_videos",
            message=(
                "No published YouTube videos exist; no analytics snapshots were "
                "fetched and no scoring weights were changed. No metrics were invented."
            ),
            task=None,
            blockers=[],
            published_video_count=0,
            snapshots_created=0,
            scoring_adjustment={
                "created": False,
                "reason": "no_published_videos",
                "sample_size": 0,
            },
        )
    preflight = build_preflight(settings)
    if not preflight.ready:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={
                "error": "youtube_analytics_blocked",
                "message": (
                    f"{published} published video(s) exist, but YouTube OAuth is not "
                    "ready: " + " ".join(preflight.blockers)
                ),
                "blockers": preflight.blockers,
                "published_video_count": published,
            },
        )
    task, _ = orchestrator.submit_task(
        TaskSpec(
            agent_name="analytics",
            idempotency_key=f"analytics:manual:{to_iso(utc_now())}",
            payload={"publication_id": None},
            priority=10,
        )
    )
    return AnalyticsSyncResponse(
        status="queued",
        message=(
            f"YouTube OAuth is ready; durable Analytics task queued for {published} "
            "published video(s)."
        ),
        task=task,
        blockers=[],
        published_video_count=published,
        snapshots_created=0,
        scoring_adjustment=None,
    )
