"""Error types raised by the orchestrator."""

from __future__ import annotations

from shorts_factory.agents.base import AgentError


class OrchestrationError(RuntimeError):
    """Base class for orchestration failures."""


class AgentRegistrationError(OrchestrationError):
    """An agent cannot be registered."""


class TaskNotFoundError(OrchestrationError):
    """The requested task does not exist."""


class TaskStateError(OrchestrationError):
    """The requested task is not in a valid state for the operation."""


class AgentNotRegisteredError(AgentError):
    """No implementation is registered for the task's agent name."""

    retryable = False


class AgentContractError(AgentError):
    """An agent violated the BaseAgent/AgentResult contract."""

    retryable = False
