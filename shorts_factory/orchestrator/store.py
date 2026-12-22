"""SQLite persistence for the durable task queue.

Every state transition is a small transaction. JSON is serialized canonically
so stored payloads are stable and easy to inspect. A task is claimed with an
atomic conditional UPDATE, which keeps the queue safe if more than one local
process ever polls it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from shorts_factory.agents.base import AgentResult, TaskSpec
from shorts_factory.clock import add_seconds, parse_iso, to_iso
from shorts_factory.database import Database
from shorts_factory.orchestrator.errors import TaskNotFoundError, TaskStateError

TaskStatus = Literal["queued", "running", "retrying", "succeeded", "failed", "cancelled"]

_TASK_COLUMNS = (
    "id, pipeline_run_id, stage, agent_name, status, priority, idempotency_key, "
    "payload_json, result_json, artifacts_json, metrics_json, attempt, max_attempts, "
    "available_at, started_at, finished_at, duration_ms, error_type, error_message, "
    "error_retryable, created_at, updated_at"
)


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


@dataclass(frozen=True, slots=True)
class ResolvedTask:
    """A task spec paired with the pipeline stage resolved from the catalog."""

    stage: str
    spec: TaskSpec


class TaskRecord(BaseModel):
    """Full persisted state of one queued or executed task."""

    model_config = ConfigDict(extra="forbid")

    id: int
    pipeline_run_id: int | None
    stage: str
    agent_name: str
    status: TaskStatus
    priority: int
    idempotency_key: str
    payload: dict[str, Any]
    result: dict[str, Any] | None
    artifacts: list[dict[str, Any]]
    metrics: dict[str, float | int]
    attempt: int
    max_attempts: int
    available_at: str
    started_at: str | None
    finished_at: str | None
    duration_ms: int | None
    error_type: str | None
    error_message: str | None
    error_retryable: bool | None
    created_at: str
    updated_at: str


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        id=row["id"],
        pipeline_run_id=row["pipeline_run_id"],
        stage=row["stage"],
        agent_name=row["agent_name"],
        status=row["status"],
        priority=row["priority"],
        idempotency_key=row["idempotency_key"],
        payload=json.loads(row["payload_json"]),
        result=json.loads(row["result_json"]) if row["result_json"] is not None else None,
        artifacts=json.loads(row["artifacts_json"]),
        metrics=json.loads(row["metrics_json"]),
        attempt=row["attempt"],
        max_attempts=row["max_attempts"],
        available_at=row["available_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        duration_ms=row["duration_ms"],
        error_type=row["error_type"],
        error_message=row["error_message"],
        error_retryable=(
            None if row["error_retryable"] is None else bool(row["error_retryable"])
        ),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class TaskStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def enqueue(
        self,
        resolved: ResolvedTask,
        *,
        default_max_attempts: int,
        now: datetime,
    ) -> tuple[TaskRecord, bool]:
        """Insert a task, or return the existing row for a duplicate key.

        Returns ``(record, created)``. A duplicate idempotency key never resets
        the existing task's attempts or status.
        """
        spec = resolved.spec
        now_iso = to_iso(now)
        available_at = to_iso(add_seconds(now, spec.delay_seconds))
        max_attempts = spec.max_attempts or default_max_attempts
        payload_json = _json_dumps(spec.payload)

        with self.database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO tasks (
                    pipeline_run_id, stage, agent_name, status, priority,
                    idempotency_key, payload_json, max_attempts, available_at,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (
                    spec.pipeline_run_id,
                    resolved.stage,
                    spec.agent_name,
                    spec.priority,
                    spec.idempotency_key,
                    payload_json,
                    max_attempts,
                    available_at,
                    now_iso,
                    now_iso,
                ),
            )
            created = cursor.rowcount == 1
            row = conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE idempotency_key = ?",
                (spec.idempotency_key,),
            ).fetchone()
            if row is None:  # pragma: no cover - defensive: insert or conflict always leaves a row
                raise sqlite3.DatabaseError("Task was neither inserted nor found by key.")
            return _row_to_task(row), created

    def get_task(self, task_id: int) -> TaskRecord | None:
        with self.database.connection() as conn:
            row = conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return _row_to_task(row) if row is not None else None

    def list_tasks(
        self,
        *,
        limit: int = 100,
        agent_name: str | None = None,
        status: TaskStatus | None = None,
    ) -> list[TaskRecord]:
        capped = max(1, min(limit, 500))
        clauses: list[str] = []
        params: list[Any] = []
        if agent_name is not None:
            clauses.append("agent_name = ?")
            params.append(agent_name)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.database.connection() as conn:
            rows = conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks {where} ORDER BY id DESC LIMIT ?",
                (*params, capped),
            ).fetchall()
            return [_row_to_task(row) for row in rows]

    def list_due_task_ids(self, *, now: datetime, limit: int) -> list[int]:
        capped = max(1, min(limit, 1000))
        with self.database.connection() as conn:
            rows = conn.execute(
                """
                SELECT id FROM tasks
                WHERE status IN ('queued', 'retrying') AND available_at <= ?
                ORDER BY priority DESC, created_at ASC, id ASC
                LIMIT ?
                """,
                (to_iso(now), capped),
            ).fetchall()
            return [int(row["id"]) for row in rows]

    def claim_task(self, task_id: int, *, now: datetime) -> TaskRecord | None:
        """Atomically move a due queued/retrying task to running.

        Returns ``None`` if the task does not exist, is not runnable, or is not
        yet due. Each claim increments ``attempt``.
        """
        now_iso = to_iso(now)
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if (
                    row is None
                    or row["status"] not in ("queued", "retrying")
                    or parse_iso(row["available_at"]) > now
                ):
                    conn.execute("ROLLBACK")
                    return None

                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'running',
                        attempt = attempt + 1,
                        started_at = ?,
                        finished_at = NULL,
                        duration_ms = NULL,
                        error_type = NULL,
                        error_message = NULL,
                        error_retryable = NULL,
                        updated_at = ?
                    WHERE id = ? AND status IN ('queued', 'retrying')
                    """,
                    (now_iso, now_iso, task_id),
                )
                updated = conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_task(updated)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def complete_task(
        self,
        task_id: int,
        *,
        result: AgentResult,
        next_tasks: Sequence[ResolvedTask],
        default_max_attempts: int,
        now: datetime,
        duration_ms: int,
    ) -> TaskRecord:
        """Mark a running task succeeded and enqueue follow-ups atomically."""
        now_iso = to_iso(now)
        result_json = _json_dumps(result.output)
        artifacts_json = _json_dumps(
            [artifact.model_dump(mode="json") for artifact in result.artifacts]
        )
        metrics_json = _json_dumps(result.metrics)

        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'succeeded',
                        result_json = ?,
                        artifacts_json = ?,
                        metrics_json = ?,
                        finished_at = ?,
                        duration_ms = ?,
                        available_at = ?,
                        error_type = NULL,
                        error_message = NULL,
                        error_retryable = NULL,
                        updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (
                        result_json,
                        artifacts_json,
                        metrics_json,
                        now_iso,
                        duration_ms,
                        now_iso,
                        now_iso,
                        task_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskStateError(
                        f"Task {task_id} is not running and cannot be completed."
                    )

                for resolved in next_tasks:
                    spec = resolved.spec
                    next_available_at = to_iso(add_seconds(now, spec.delay_seconds))
                    max_attempts = spec.max_attempts or default_max_attempts
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            pipeline_run_id, stage, agent_name, status, priority,
                            idempotency_key, payload_json, max_attempts, available_at,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """,
                        (
                            spec.pipeline_run_id,
                            resolved.stage,
                            spec.agent_name,
                            spec.priority,
                            spec.idempotency_key,
                            _json_dumps(spec.payload),
                            max_attempts,
                            next_available_at,
                            now_iso,
                            now_iso,
                        ),
                    )

                updated = conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_task(updated)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def fail_task(
        self,
        task_id: int,
        *,
        error_type: str,
        error_message: str,
        retryable: bool,
        now: datetime,
        duration_ms: int,
        backoff_base_seconds: float,
        backoff_max_seconds: float,
    ) -> TaskRecord:
        """Record a failed attempt, scheduling a retry when policy allows."""
        now_iso = to_iso(now)
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status, attempt, max_attempts FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(f"Task {task_id} was not found.")
                if row["status"] != "running":
                    raise TaskStateError(
                        f"Task {task_id} is not running and cannot be failed."
                    )

                attempt = int(row["attempt"])
                max_attempts = int(row["max_attempts"])
                will_retry = retryable and attempt < max_attempts
                if will_retry:
                    delay = min(
                        backoff_max_seconds,
                        backoff_base_seconds * (2 ** (attempt - 1)),
                    )
                    available_at = to_iso(add_seconds(now, delay))
                    status = "retrying"
                    finished_at = None
                else:
                    available_at = now_iso
                    status = "failed"
                    finished_at = now_iso

                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        available_at = ?,
                        finished_at = ?,
                        duration_ms = ?,
                        error_type = ?,
                        error_message = ?,
                        error_retryable = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (
                        status,
                        available_at,
                        finished_at,
                        duration_ms,
                        error_type[:128],
                        error_message[:1000],
                        1 if retryable else 0,
                        now_iso,
                        task_id,
                    ),
                )
                updated = conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_task(updated)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def recover_interrupted_tasks(self, *, now: datetime) -> int:
        """Requeue tasks left in ``running`` by a stopped or crashed worker.

        Called once during API startup. Attempts are already incremented when a
        task is claimed, so exhausted tasks are marked failed instead.
        """
        now_iso = to_iso(now)
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT id, attempt, max_attempts FROM tasks WHERE status = 'running'"
                ).fetchall()
                for row in rows:
                    if int(row["attempt"]) < int(row["max_attempts"]):
                        status, finished_at = "retrying", None
                    else:
                        status, finished_at = "failed", now_iso
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = ?,
                            available_at = ?,
                            finished_at = ?,
                            error_type = 'TaskInterrupted',
                            error_message = 'Worker stopped while the task was running.',
                            error_retryable = 1,
                            updated_at = ?
                        WHERE id = ? AND status = 'running'
                        """,
                        (status, now_iso, finished_at, now_iso, row["id"]),
                    )
                conn.execute("COMMIT")
                return len(rows)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
