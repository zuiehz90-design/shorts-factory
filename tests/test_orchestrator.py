from __future__ import annotations

from typing import Any

import pytest

from shorts_factory.agents import (
    AgentError,
    AgentResult,
    AgentTask,
    Artifact,
    BaseAgent,
    NextTask,
    PermanentAgentError,
    TaskSpec,
)
from shorts_factory.clock import parse_iso, utc_now
from shorts_factory.orchestrator import (
    AgentContractError,
    AgentNotRegisteredError,
    AgentRegistrationError,
    OrchestrationError,
    Orchestrator,
    TaskStateError,
)


class EchoResearcher(BaseAgent):
    name = "researcher"
    title = "Echo Researcher"
    description = "Test-only researcher that echoes its payload."

    def __init__(self) -> None:
        self.calls: list[AgentTask] = []

    async def execute(self, task: AgentTask) -> AgentResult:
        self.calls.append(task)
        return AgentResult(
            output={"echo": task.payload},
            artifacts=[Artifact(kind="report", path="reports/echo.json")],
            metrics={"items": 1},
        )


class ChainingResearcher(EchoResearcher):
    def __init__(self, next_key: str) -> None:
        super().__init__()
        self.next_key = next_key

    async def execute(self, task: AgentTask) -> AgentResult:
        result = await super().execute(task)
        return result.model_copy(
            update={
                "next_tasks": [
                    NextTask(
                        agent_name="transcriber",
                        idempotency_key=self.next_key,
                        payload={"podcast_id": task.payload.get("podcast_id")},
                        priority=5,
                    )
                ]
            }
        )


class FlakyResearcher(EchoResearcher):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    async def execute(self, task: AgentTask) -> AgentResult:
        self.calls.append(task)
        if len(self.calls) <= self.failures:
            raise AgentError(f"transient failure {len(self.calls)}")
        return AgentResult(output={"ok_on_attempt": len(self.calls)})


class AlwaysFailingResearcher(EchoResearcher):
    async def execute(self, task: AgentTask) -> AgentResult:
        self.calls.append(task)
        raise RuntimeError("permanent-looking bug")


class PermanentFailureResearcher(EchoResearcher):
    async def execute(self, task: AgentTask) -> AgentResult:
        self.calls.append(task)
        raise PermanentAgentError("source is not licensed")


class BadResultResearcher(EchoResearcher):
    async def execute(self, task: AgentTask) -> Any:  # type: ignore[override]
        self.calls.append(task)
        return {"not": "an AgentResult"}


class UnknownNextResearcher(EchoResearcher):
    async def execute(self, task: AgentTask) -> AgentResult:
        self.calls.append(task)
        return AgentResult(
            next_tasks=[
                NextTask(agent_name="wizard", idempotency_key="unknown:1", payload={})
            ]
        )


class UnknownNamedAgent(EchoResearcher):
    name = "wizard"
    title = "Wizard"
    description = "Not in the catalog."


class NamelessAgent(EchoResearcher):
    name = "researcher"
    title = ""
    description = "Missing title."


def _spec(key: str = "task-1", **overrides: Any) -> TaskSpec:
    data: dict[str, Any] = {
        "agent_name": "researcher",
        "idempotency_key": key,
        "payload": {"topic": "podcasts"},
    }
    data.update(overrides)
    return TaskSpec(**data)


def test_registration_validates_catalog_name_metadata_and_duplicates(
    orchestrator: Orchestrator,
) -> None:
    with pytest.raises(AgentRegistrationError):
        orchestrator.register(UnknownNamedAgent())
    with pytest.raises(AgentRegistrationError):
        orchestrator.register(NamelessAgent())
    with pytest.raises(AgentRegistrationError):
        orchestrator.register("not an agent")  # type: ignore[arg-type]

    orchestrator.register(EchoResearcher())
    with pytest.raises(AgentRegistrationError):
        orchestrator.register(EchoResearcher())

    registered = orchestrator.registered_agents()
    assert [info.name for info in registered] == ["researcher"]
    assert registered[0].stage == "research"


def test_submit_task_is_idempotent_and_rejects_unknown_agents(
    orchestrator: Orchestrator,
) -> None:
    first, created_first = orchestrator.submit_task(_spec("same-key", priority=2))
    duplicate, created_duplicate = orchestrator.submit_task(
        _spec("same-key", payload={"topic": "changed"})
    )

    assert created_first is True
    assert created_duplicate is False
    assert duplicate.id == first.id
    assert duplicate.payload == {"topic": "podcasts"}
    assert duplicate.stage == "research"
    assert duplicate.agent_name == "researcher"
    assert duplicate.status == "queued"
    assert duplicate.attempt == 0
    assert duplicate.max_attempts == 3
    assert duplicate.priority == 2

    with pytest.raises(OrchestrationError):
        orchestrator.submit_task(_spec("bad-agent", agent_name="wizard"))


@pytest.mark.asyncio
async def test_success_persists_result_and_enqueues_deduplicated_follow_up(
    orchestrator: Orchestrator,
) -> None:
    agent = ChainingResearcher(next_key="transcribe:podcast:7")
    orchestrator.register(agent)

    first, _ = orchestrator.submit_task(_spec("research:1", payload={"podcast_id": 7}))
    second, _ = orchestrator.submit_task(_spec("research:2", payload={"podcast_id": 7}))

    result_one = await orchestrator.run_task(first.id)
    result_two = await orchestrator.run_task(second.id)

    assert result_one.status == "succeeded"
    assert result_one.attempt == 1
    assert result_one.result == {"echo": {"podcast_id": 7}}
    assert result_one.artifacts == [
        {"kind": "report", "path": "reports/echo.json", "media_type": None, "description": None}
    ]
    assert result_one.metrics == {"items": 1}
    assert result_one.error_type is None
    assert result_one.finished_at is not None
    assert result_one.duration_ms is not None and result_one.duration_ms >= 0
    assert result_two.status == "succeeded"

    tasks = orchestrator.store.list_tasks()
    follow_ups = [task for task in tasks if task.agent_name == "transcriber"]
    assert len(follow_ups) == 1
    follow_up = follow_ups[0]
    assert follow_up.idempotency_key == "transcribe:podcast:7"
    assert follow_up.stage == "transcription"
    assert follow_up.status == "queued"
    assert follow_up.payload == {"podcast_id": 7}
    assert follow_up.priority == 5
    assert follow_up.max_attempts == 3
    assert len(agent.calls) == 2

    with pytest.raises(TaskStateError):
        await orchestrator.run_task(first.id)


@pytest.mark.asyncio
async def test_follow_up_task_without_registered_agent_fails_permanently(
    orchestrator: Orchestrator,
) -> None:
    orchestrator.register(ChainingResearcher(next_key="transcribe:podcast:9"))
    task, _ = orchestrator.submit_task(_spec("research:9", payload={"podcast_id": 9}))
    await orchestrator.run_task(task.id)

    results = await orchestrator.run_due_tasks()
    assert len(results) == 1
    failed = results[0]
    assert failed.agent_name == "transcriber"
    assert failed.status == "failed"
    assert failed.attempt == 1
    assert failed.error_type == "AgentNotRegisteredError"
    assert failed.error_retryable is False
    assert failed.finished_at is not None
    assert await orchestrator.run_due_tasks() == []


def test_failure_backoff_is_exponential_and_capped(orchestrator: Orchestrator) -> None:
    task, _ = orchestrator.submit_task(_spec("backoff", max_attempts=5))
    base_now = utc_now()
    claimed = orchestrator.store.claim_task(task.id, now=base_now)
    assert claimed is not None and claimed.attempt == 1

    first_failure = orchestrator.store.fail_task(
        task.id,
        error_type="TransientError",
        error_message="try again",
        retryable=True,
        now=base_now,
        duration_ms=5,
        backoff_base_seconds=10.0,
        backoff_max_seconds=15.0,
    )
    assert first_failure.status == "retrying"
    first_delay = (parse_iso(first_failure.available_at) - base_now).total_seconds()
    assert 9.9 <= first_delay <= 10.1  # base * 2^(1-1) = 10 s

    # Not due yet, so nothing runs immediately.
    assert orchestrator.store.list_due_task_ids(now=base_now, limit=10) == []

    second_now = parse_iso(first_failure.available_at)
    second_claim = orchestrator.store.claim_task(task.id, now=second_now)
    assert second_claim is not None and second_claim.attempt == 2
    second_failure = orchestrator.store.fail_task(
        task.id,
        error_type="TransientError",
        error_message="still failing",
        retryable=True,
        now=second_now,
        duration_ms=5,
        backoff_base_seconds=10.0,
        backoff_max_seconds=15.0,
    )
    assert second_failure.status == "retrying"
    second_delay = (parse_iso(second_failure.available_at) - second_now).total_seconds()
    assert 14.9 <= second_delay <= 15.1  # min(15 s cap, 10 * 2^(2-1) = 20 s)


@pytest.mark.asyncio
async def test_retryable_failure_is_retried_until_success(orchestrator: Orchestrator) -> None:
    agent = FlakyResearcher(failures=1)
    orchestrator.register(agent)
    task, _ = orchestrator.submit_task(_spec("flaky", max_attempts=3))

    first = await orchestrator.run_task(task.id)
    assert first.status == "retrying"
    assert first.attempt == 1
    assert first.error_type == "AgentError"
    assert first.error_message == "transient failure 1"
    assert first.error_retryable is True
    assert first.finished_at is None
    assert first.result is None

    due = await orchestrator.run_due_tasks(limit=5)
    assert [record.id for record in due] == [task.id]
    final = due[0]
    assert final.status == "succeeded"
    assert final.attempt == 2
    assert final.result == {"ok_on_attempt": 2}
    assert final.error_type is None
    assert final.error_message is None
    assert final.error_retryable is None
    assert final.finished_at is not None
    assert len(agent.calls) == 2
    assert await orchestrator.run_due_tasks() == []


@pytest.mark.asyncio
async def test_retryable_failure_exhausts_max_attempts(orchestrator: Orchestrator) -> None:
    agent = AlwaysFailingResearcher()
    orchestrator.register(agent)
    task, _ = orchestrator.submit_task(_spec("always-fails", max_attempts=2))

    first = await orchestrator.run_task(task.id)
    assert first.status == "retrying"
    assert first.attempt == 1

    second = await orchestrator.run_task(task.id)
    assert second.status == "failed"
    assert second.attempt == 2
    assert second.error_type == "RuntimeError"
    assert second.error_message == "permanent-looking bug"
    assert second.error_retryable is True  # the error was retryable, but attempts ran out
    assert second.finished_at is not None
    assert len(agent.calls) == 2
    assert await orchestrator.run_due_tasks() == []


@pytest.mark.asyncio
async def test_permanent_agent_error_is_not_retried(orchestrator: Orchestrator) -> None:
    agent = PermanentFailureResearcher()
    orchestrator.register(agent)
    task, _ = orchestrator.submit_task(_spec("unlicensed"))

    failed = await orchestrator.run_task(task.id)
    assert failed.status == "failed"
    assert failed.attempt == 1
    assert failed.error_type == "PermanentAgentError"
    assert failed.error_message == "source is not licensed"
    assert failed.error_retryable is False
    assert len(agent.calls) == 1
    assert await orchestrator.run_due_tasks() == []


@pytest.mark.asyncio
async def test_contract_violations_fail_without_retry(orchestrator: Orchestrator) -> None:
    orchestrator.register(BadResultResearcher())
    task, _ = orchestrator.submit_task(_spec("bad-result"))
    failed = await orchestrator.run_task(task.id)
    assert failed.status == "failed"
    assert failed.error_type == AgentContractError.__name__
    assert failed.error_retryable is False
    assert failed.attempt == 1

    other = Orchestrator(orchestrator.database, orchestrator.settings)
    other.register(UnknownNextResearcher())
    task2, _ = other.submit_task(_spec("unknown-next"))
    failed2 = await other.run_task(task2.id)
    assert failed2.status == "failed"
    assert failed2.error_type == AgentContractError.__name__
    assert failed2.error_message is not None
    assert "wizard" in failed2.error_message
    assert failed2.error_retryable is False


@pytest.mark.asyncio
async def test_unregistered_agent_task_fails_without_retry(orchestrator: Orchestrator) -> None:
    task, _ = orchestrator.submit_task(_spec("editor:1", agent_name="editor"))
    failed = await orchestrator.run_task(task.id)
    assert failed.status == "failed"
    assert failed.attempt == 1
    assert failed.error_type == AgentNotRegisteredError.__name__
    assert failed.error_retryable is False
    assert await orchestrator.run_due_tasks() == []


@pytest.mark.asyncio
async def test_delayed_and_prioritized_tasks_are_run_in_order(orchestrator: Orchestrator) -> None:
    orchestrator.register(EchoResearcher())
    low, _ = orchestrator.submit_task(_spec("low", priority=1))
    high, _ = orchestrator.submit_task(_spec("high", priority=10))
    later, _ = orchestrator.submit_task(_spec("later", delay_seconds=60))

    due = await orchestrator.run_due_tasks(limit=10)
    assert [record.id for record in due] == [high.id, low.id]
    assert orchestrator.get_task(later.id).status == "queued"  # still waiting for its delay


@pytest.mark.asyncio
async def test_startup_recovery_requeues_or_fails_interrupted_tasks(
    orchestrator: Orchestrator,
) -> None:
    orchestrator.register(EchoResearcher())
    retryable, _ = orchestrator.submit_task(_spec("interrupted-retry", max_attempts=2))
    exhausted, _ = orchestrator.submit_task(_spec("interrupted-exhausted", max_attempts=1))

    claimed_retryable = orchestrator.store.claim_task(retryable.id, now=utc_now())
    claimed_exhausted = orchestrator.store.claim_task(exhausted.id, now=utc_now())
    assert claimed_retryable is not None and claimed_retryable.status == "running"
    assert claimed_exhausted is not None and claimed_exhausted.status == "running"

    recovered = orchestrator.recover_interrupted_tasks()
    assert recovered == 2

    requeued = orchestrator.get_task(retryable.id)
    failed = orchestrator.get_task(exhausted.id)
    assert requeued.status == "retrying"
    assert requeued.error_type == "TaskInterrupted"
    assert requeued.attempt == 1
    assert failed.status == "failed"
    assert failed.error_type == "TaskInterrupted"
    assert failed.finished_at is not None

    results = await orchestrator.run_due_tasks()
    assert [record.id for record in results] == [retryable.id]
    assert results[0].status == "succeeded"
    assert results[0].attempt == 2
