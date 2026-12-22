"""API routes exposing durable orchestrator tasks, results and metrics."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import status as http_status

from shorts_factory.api.schemas import TasksResponse
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.orchestrator.store import TaskRecord, TaskStatus

router = APIRouter(tags=["tasks"])


@router.get(
    "/tasks",
    response_model=TasksResponse,
    summary="Durable task queue history with results, metrics and errors",
)
def list_tasks(
    request: Request,
    agent_name: Annotated[str | None, Query()] = None,
    status_filter: Annotated[TaskStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> TasksResponse:
    orchestrator: Orchestrator = request.app.state.orchestrator
    tasks = orchestrator.store.list_tasks(
        limit=limit,
        agent_name=agent_name,
        status=status_filter,
    )
    return TasksResponse(count=len(tasks), tasks=tasks)


@router.get(
    "/tasks/{task_id}",
    response_model=TaskRecord,
    summary="One durable task with its persisted result and metrics",
)
def get_task(task_id: int, request: Request) -> TaskRecord:
    orchestrator: Orchestrator = request.app.state.orchestrator
    task = orchestrator.get_task(task_id)
    if task is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Task {task_id} was not found.",
        )
    return task
