"""Agent contracts.

Concrete agents live in their own modules and implement ``BaseAgent``.
"""

from shorts_factory.agents.base import (
    AgentError,
    AgentResult,
    AgentTask,
    Artifact,
    BaseAgent,
    NextTask,
    PermanentAgentError,
    TaskSpec,
)

__all__ = [
    "AgentError",
    "AgentResult",
    "AgentTask",
    "Artifact",
    "BaseAgent",
    "NextTask",
    "PermanentAgentError",
    "TaskSpec",
]
