"""Contract shared by every Shorts Factory agent.

Agent lifecycle
---------------
1. A task is submitted with an idempotency key (``TaskSpec``).
2. The orchestrator claims it and calls ``await agent.execute(task)``.
3. The agent returns an ``AgentResult``. It must not mutate the task row or
   invoke other agents directly; it describes follow-up work in
   ``AgentResult.next_tasks`` and the orchestrator enqueues it atomically.
4. Raising ``AgentError`` (or any exception) causes a retry while attempts
   remain. Raise ``PermanentAgentError`` for unrecoverable failures.

Agents must be idempotent: an attempt can be retried after a partial failure,
and duplicate next-task idempotency keys are ignored by the orchestrator.
"""

from __future__ import annotations

import abc
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field


class Artifact(BaseModel):
    """A file or record produced by an agent."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=1024)
    media_type: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=500)


class NextTask(BaseModel):
    """Follow-up work requested by an agent on success."""

    model_config = ConfigDict(extra="forbid")

    agent_name: str = Field(min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=300)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0
    max_attempts: int | None = Field(default=None, ge=1, le=20)
    delay_seconds: float = Field(default=0.0, ge=0.0, le=86_400.0)


class TaskSpec(BaseModel):
    """A request to enqueue an agent task."""

    model_config = ConfigDict(extra="forbid")

    agent_name: str = Field(min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=300)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0
    max_attempts: int | None = Field(default=None, ge=1, le=20)
    delay_seconds: float = Field(default=0.0, ge=0.0, le=86_400.0)
    pipeline_run_id: int | None = Field(default=None, ge=1)


class AgentTask(BaseModel):
    """Immutable view of a claimed task passed to an agent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: int
    pipeline_run_id: int | None = None
    stage: str
    agent_name: str
    idempotency_key: str
    attempt: int = Field(ge=1)
    max_attempts: int = Field(ge=1)
    payload: dict[str, Any] = Field(default_factory=dict)


class AgentResult(BaseModel):
    """What an agent returns after a successful execution."""

    model_config = ConfigDict(extra="forbid")

    output: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[Artifact] = Field(default_factory=list)
    metrics: dict[str, float | int] = Field(default_factory=dict)
    notes: str | None = Field(default=None, max_length=2000)
    next_tasks: list[NextTask] = Field(default_factory=list)


class AgentError(RuntimeError):
    """An agent failure. Retryable unless ``PermanentAgentError`` is raised."""

    retryable: ClassVar[bool] = True

    def __init__(self, message: str, *, retryable: bool | None = None) -> None:
        super().__init__(message)
        if retryable is not None:
            self.retryable = retryable


class PermanentAgentError(AgentError):
    """An unrecoverable agent failure; the task fails without retrying."""

    retryable = False


class BaseAgent(abc.ABC):
    """Base class for all agents.

    Subclasses declare ``name`` (matching a pipeline stage's ``agent_name``),
    a short ``title`` and ``description``, and implement ``execute``.
    """

    name: ClassVar[str]
    title: ClassVar[str]
    description: ClassVar[str]

    @abc.abstractmethod
    async def execute(self, task: AgentTask) -> AgentResult:
        """Process one task and return its result."""
        raise NotImplementedError
