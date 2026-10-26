from uuid import uuid4

import httpx
import respx

from argus.remediator.main import RemediatorAgent
from argus.remediator.runbooks import RunbookLibrary
from argus.remediator.verify import VerifyResult
from argus.shared.bus import Subjects
from argus.shared.models import Execution, ExecutionStatus, State, Transition

from .conftest import NOW, FakeBus, FakeDb, FakeExecutions, FakeProposals, make_proposal


class StubExecutor:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def execute(self, runbook, target):
        self.calls.append((runbook.id, target))
        if self.error:
            raise self.error
        return {"action": runbook.action.type}


class StubVerifier:
    def __init__(self, result: VerifyResult) -> None:
        self.result = result

    async def verify(self, runbook, target):
        return self.result


def transition(incident_id, to_state: State) -> Transition:
    return Transition(
        source_agent="orchestrator",
        incident_id=incident_id,
        service="orders",
        from_state=State.proposed,
        to_state=to_state,
        by_agent="orchestrator",
    )


def build(topology, settings, *, executor=None, verifier=None, proposal=None, claim=True):
    bus = FakeBus()
    db = FakeDb(claim=claim)
    executions = FakeExecutions()
    agent = RemediatorAgent(
        bus,
        db,
        topology,
        settings,
        RunbookLibrary.load(),
        executor or StubExecutor(),
        verifier or StubVerifier(VerifyResult(True, "healthy", 3, 0.0, 10.0)),
        proposals=FakeProposals(proposal),
        executions=executions,
        clock=lambda: NOW,
    )
    return agent, bus, executions


async def test_remediating_runs_action_and_publishes_done(topology, settings):
    incident_id = uuid4()
    executor = StubExecutor()
    agent, bus, executions = build(topology, settings, executor=executor, proposal=make_proposal())
    await agent.handle_transition(transition(incident_id, State.remediating))
    assert executor.calls == [("clear_fault", "orders")]
    row = next(iter(executions.rows.values()))
    assert row["status"] is ExecutionStatus.done
    assert row["incident_id"] == incident_id
    subject, message = bus.published[0]
    assert subject == Subjects.INCIDENT_EXECUTION
    assert isinstance(message, Execution)
    assert message.status is ExecutionStatus.done
    assert message.runbook_id == "clear_fault"
    assert message.finished_at is None


async def test_action_failure_publishes_failed(topology, settings):
    from argus.remediator.executor import ExecutionError

    agent, bus, executions = build(
        topology, settings, executor=StubExecutor(ExecutionError("boom")), proposal=make_proposal()
    )
    await agent.handle_transition(transition(uuid4(), State.remediating))
    message = bus.published[0][1]
    assert message.status is ExecutionStatus.failed
    assert message.detail["error"] == "boom"
    assert message.finished_at == NOW
    assert next(iter(executions.rows.values()))["status"] is ExecutionStatus.failed


async def test_unexpected_exception_is_contained(topology, settings):
    agent, bus, _ = build(topology, settings, executor=StubExecutor(RuntimeError("weird")), proposal=make_proposal())
    await agent.handle_transition(transition(uuid4(), State.remediating))
    assert bus.published[0][1].status is ExecutionStatus.failed
    assert "RuntimeError" in bus.published[0][1].detail["error"]


async def test_missing_proposal_is_logged_not_crashed(topology, settings):
    agent, bus, executions = build(topology, settings, proposal=None)
    await agent.handle_transition(transition(uuid4(), State.remediating))
    assert bus.published == []
    assert executions.rows == {}


async def test_duplicate_delivery_skipped(topology, settings):
    executor = StubExecutor()
    agent, bus, _ = build(topology, settings, executor=executor, proposal=make_proposal(), claim=False)
    await agent.handle_transition(transition(uuid4(), State.remediating))
    assert executor.calls == []
    assert bus.published == []


async def test_other_transitions_ignored(topology, settings):
    executor = StubExecutor()
    agent, bus, _ = build(topology, settings, executor=executor, proposal=make_proposal())
    await agent.handle_transition(transition(uuid4(), State.diagnosing))
    assert executor.calls == []
    assert bus.published == []


async def test_verifying_success_publishes_verified(topology, settings):
    incident_id = uuid4()
    agent, bus, executions = build(topology, settings, proposal=make_proposal())
    await agent.handle_transition(transition(incident_id, State.remediating))
    await agent.handle_transition(transition(incident_id, State.verifying))
    assert len(executions.rows) == 1
    row = next(iter(executions.rows.values()))
    assert row["status"] is ExecutionStatus.verified
    assert row["detail"]["verify"]["ok"] is True
    message = bus.published[-1][1]
    assert message.status is ExecutionStatus.verified
    assert message.finished_at == NOW


async def test_verifying_failure_rolls_back(topology, settings):
    incident_id = uuid4()
    verifier = StubVerifier(VerifyResult(False, "error_rate_above_threshold", 3, 0.3, 12.0, {"threshold": 0.05}))
    agent, bus, _ = build(topology, settings, verifier=verifier, proposal=make_proposal())
    await agent.handle_transition(transition(incident_id, State.remediating))
    await agent.handle_transition(transition(incident_id, State.verifying))
    message = bus.published[-1][1]
    assert message.status is ExecutionStatus.failed
    assert message.detail["rolled_back"] is False
    assert message.detail["reason"] == "error_rate_above_threshold"
    assert message.detail["verify"]["error_rate"] == 0.3


async def test_verifying_without_execution_row(topology, settings):
    agent, bus, _ = build(topology, settings, proposal=make_proposal())
    await agent.handle_transition(transition(uuid4(), State.verifying))
    assert bus.published == []


@respx.mock
async def test_real_executor_wiring(topology, settings, runbooks, http):
    from argus.remediator.executor import Executor
    from argus.remediator.verify import Verifier

    from .conftest import FakeClock, FakeRuntime

    clock = FakeClock()
    respx.delete("http://orders:9090/admin/fault").mock(return_value=httpx.Response(204))
    executor = Executor(topology, settings, http, FakeRuntime(), sleep=clock.sleep, clock=clock)
    verifier = Verifier(topology, settings, http, sleep=clock.sleep, clock=clock)
    bus = FakeBus()
    agent = RemediatorAgent(
        bus,
        FakeDb(),
        topology,
        settings,
        runbooks,
        executor,
        verifier,
        proposals=FakeProposals(make_proposal()),
        executions=FakeExecutions(),
    )
    await agent.handle_transition(transition(uuid4(), State.remediating))
    assert bus.published[0][1].status is ExecutionStatus.done
