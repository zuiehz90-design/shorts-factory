"""The central orchestrator: agent registry and durable task execution."""

from __future__ import annotations

import logging
import time

from pydantic import BaseModel, ConfigDict

from shorts_factory.agents.base import (
    AgentError,
    AgentResult,
    AgentTask,
    BaseAgent,
    NextTask,
    TaskSpec,
)
from shorts_factory.clock import utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.errors import (
    AgentContractError,
    AgentNotRegisteredError,
    AgentRegistrationError,
    OrchestrationError,
    TaskNotFoundError,
    TaskStateError,
)
from shorts_factory.orchestrator.store import ResolvedTask, TaskRecord, TaskStore
from shorts_factory.pipeline.stages import STAGES_BY_AGENT

logger = logging.getLogger(__name__)


class RegisteredAgentInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    title: str
    description: str
    stage: str


class Orchestrator:
    """Registers agents and executes their persisted tasks.

    This scaffold deliberately does not start a scheduler. The next milestone
    wires APScheduler to ``run_due_tasks``; until then tasks can be submitted
    and executed explicitly (and are fully persisted either way).
    """

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.store = TaskStore(database)
        self._agents: dict[str, BaseAgent] = {}

    # Agent registry -------------------------------------------------------

    def register(self, agent: BaseAgent) -> None:
        if not isinstance(agent, BaseAgent):
            raise AgentRegistrationError("Only BaseAgent instances can be registered.")
        name = getattr(agent, "name", "")
        if not isinstance(name, str) or name not in STAGES_BY_AGENT:
            raise AgentRegistrationError(
                f"Agent name {name!r} is not part of the pipeline catalog."
            )
        for attribute in ("title", "description"):
            value = getattr(agent, attribute, "")
            if not isinstance(value, str) or not value.strip():
                raise AgentRegistrationError(
                    f"Agent '{name}' must define a non-empty {attribute}."
                )
        if name in self._agents:
            raise AgentRegistrationError(f"Agent '{name}' is already registered.")
        self._agents[name] = agent
        logger.info("Registered agent %s (stage=%s)", name, STAGES_BY_AGENT[name].key)

    def registered_agents(self) -> tuple[RegisteredAgentInfo, ...]:
        infos = [
            RegisteredAgentInfo(
                name=agent.name,
                title=agent.title,
                description=agent.description,
                stage=STAGES_BY_AGENT[agent.name].key,
            )
            for agent in self._agents.values()
        ]
        return tuple(sorted(infos, key=lambda info: STAGES_BY_AGENT[info.name].order))

    # Task submission and execution ---------------------------------------

    def _resolve_task(self, spec: TaskSpec) -> ResolvedTask:
        stage = STAGES_BY_AGENT.get(spec.agent_name)
        if stage is None:
            raise OrchestrationError(f"Unknown agent_name {spec.agent_name!r}.")
        return ResolvedTask(stage=stage.key, spec=spec)

    def submit_task(self, spec: TaskSpec) -> tuple[TaskRecord, bool]:
        """Persist a task request. Duplicate idempotency keys return the original."""
        resolved = self._resolve_task(spec)
        return self.store.enqueue(
            resolved,
            default_max_attempts=self.settings.task_max_attempts,
            now=utc_now(),
        )

    def get_task(self, task_id: int) -> TaskRecord | None:
        return self.store.get_task(task_id)

    def _resolve_next_tasks(
        self, next_tasks: list[NextTask], *, pipeline_run_id: int | None
    ) -> list[ResolvedTask]:
        resolved: list[ResolvedTask] = []
        for next_task in next_tasks:
            if next_task.agent_name not in STAGES_BY_AGENT:
                raise AgentContractError(
                    f"NextTask references unknown agent {next_task.agent_name!r}."
                )
            spec = TaskSpec(
                agent_name=next_task.agent_name,
                idempotency_key=next_task.idempotency_key,
                payload=next_task.payload,
                priority=next_task.priority,
                max_attempts=next_task.max_attempts,
                delay_seconds=next_task.delay_seconds,
                pipeline_run_id=pipeline_run_id,
            )
            resolved.append(self._resolve_task(spec))
        return resolved

    async def run_task(self, task_id: int) -> TaskRecord:
        """Claim and execute one task, returning its new persisted state."""
        existing = self.store.get_task(task_id)
        if existing is None:
            raise TaskNotFoundError(f"Task {task_id} was not found.")

        claimed = self.store.claim_task(task_id, now=utc_now())
        if claimed is None:
            raise TaskStateError(
                f"Task {task_id} is not runnable (status={existing.status}, "
                f"available_at={existing.available_at})."
            )

        started = time.monotonic()
        agent = self._agents.get(claimed.agent_name)
        if agent is None:
            return self._record_failure(
                claimed,
                AgentNotRegisteredError(
                    f"No agent is registered for '{claimed.agent_name}'."
                ),
                started,
            )

        task_view = AgentTask(
            id=claimed.id,
            pipeline_run_id=claimed.pipeline_run_id,
            stage=claimed.stage,
            agent_name=claimed.agent_name,
            idempotency_key=claimed.idempotency_key,
            attempt=claimed.attempt,
            max_attempts=claimed.max_attempts,
            payload=claimed.payload,
        )

        try:
            result = await agent.execute(task_view)
            if not isinstance(result, AgentResult):
                raise AgentContractError(
                    f"Agent '{agent.name}' returned {type(result).__name__}; "
                    "expected AgentResult."
                )
            next_resolved = self._resolve_next_tasks(
                result.next_tasks, pipeline_run_id=claimed.pipeline_run_id
            )
        except Exception as exc:  # noqa: BLE001 - agent failures are recorded, not swallowed
            return self._record_failure(claimed, exc, started)

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        completed = self.store.complete_task(
            claimed.id,
            result=result,
            next_tasks=next_resolved,
            default_max_attempts=self.settings.task_max_attempts,
            now=utc_now(),
            duration_ms=duration_ms,
        )
        logger.info(
            "Task %s (%s) succeeded on attempt %s in %s ms",
            claimed.id,
            claimed.agent_name,
            claimed.attempt,
            duration_ms,
        )
        return completed

    def _record_failure(
        self, claimed: TaskRecord, exc: Exception, started: float
    ) -> TaskRecord:
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        retryable = getattr(exc, "retryable", True) if isinstance(exc, AgentError) else True
        message = str(exc) or type(exc).__name__
        error_type = type(exc).__name__
        failed = self.store.fail_task(
            claimed.id,
            error_type=error_type,
            error_message=message,
            retryable=bool(retryable),
            now=utc_now(),
            duration_ms=duration_ms,
            backoff_base_seconds=self.settings.task_retry_base_seconds,
            backoff_max_seconds=self.settings.task_retry_max_seconds,
        )
        logger.warning(
            "Task %s (%s) attempt %s/%s failed (%s) -> status=%s",
            claimed.id,
            claimed.agent_name,
            claimed.attempt,
            claimed.max_attempts,
            error_type,
            failed.status,
        )
        return failed

    async def run_due_tasks(self, *, limit: int = 10) -> list[TaskRecord]:
        """Execute up to ``limit`` due tasks in priority/creation order."""
        if limit <= 0:
            return []
        now = utc_now()
        results: list[TaskRecord] = []
        for task_id in self.store.list_due_task_ids(now=now, limit=limit):
            try:
                results.append(await self.run_task(task_id))
            except (TaskNotFoundError, TaskStateError):
                # Another worker claimed it first, or it was cancelled meanwhile.
                continue
        return results

    def recover_interrupted_tasks(self) -> int:
        """Requeue tasks left running by a previous process. Call at startup."""
        recovered = self.store.recover_interrupted_tasks(now=utc_now())
        if recovered:
            logger.warning("Recovered %s interrupted task(s) at startup.", recovered)
        return recovered
