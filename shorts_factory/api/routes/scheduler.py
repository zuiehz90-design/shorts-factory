"""API routes to start, stop, inspect and tick the APScheduler automation."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from shorts_factory.api.schemas import SchedulerStatusResponse, SchedulerTickResponse
from shorts_factory.scheduler import AutomationScheduler

router = APIRouter(tags=["scheduler"])


@router.get(
    "/scheduler/status",
    response_model=SchedulerStatusResponse,
    summary="Automation scheduler state, persisted jobs, next runs and task counts",
)
def scheduler_status(request: Request) -> SchedulerStatusResponse:
    scheduler: AutomationScheduler = request.app.state.scheduler
    return SchedulerStatusResponse(**scheduler.status())


@router.post(
    "/scheduler/start",
    response_model=SchedulerStatusResponse,
    summary="Start APScheduler with persisted interval jobs",
)
def scheduler_start(request: Request) -> SchedulerStatusResponse:
    scheduler: AutomationScheduler = request.app.state.scheduler
    return SchedulerStatusResponse(**scheduler.start())


@router.post(
    "/scheduler/stop",
    response_model=SchedulerStatusResponse,
    summary="Stop APScheduler while retaining persisted job state",
)
def scheduler_stop(request: Request) -> SchedulerStatusResponse:
    scheduler: AutomationScheduler = request.app.state.scheduler
    return SchedulerStatusResponse(**scheduler.stop())


@router.post(
    "/scheduler/tick",
    response_model=SchedulerTickResponse,
    summary="Run one deterministic pipeline sweep and drain due durable tasks",
)
def scheduler_tick(
    request: Request,
    include_research: bool = Query(default=True),
    drain: bool = Query(default=True),
) -> SchedulerTickResponse:
    scheduler: AutomationScheduler = request.app.state.scheduler
    result = scheduler.tick_now(research_enabled=include_research, drain=drain)
    return SchedulerTickResponse(**result)
