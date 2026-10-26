from datetime import timedelta
from uuid import uuid4

import pytest

from argus.safety.main import SafetyAgent
from argus.shared.bus import Subjects
from argus.shared.models import Decision, Proposal, SafetyDecision, State
from argus.shared.settings import Settings

from .conftest import NOW, FakeBus, FakeDb, FakeExecutions, FakeIncidents, FakeProposals, make_incident


def build(topology, settings, *, incident=None, executions=None, claim=True):
    bus = FakeBus()
    db = FakeDb(claim=claim)
    incident = incident or make_incident()
    proposals = FakeProposals()
    agent = SafetyAgent(
        bus,
        db,
        topology,
        settings,
        incidents=FakeIncidents({incident.id: incident}),
        proposals=proposals,
        executions=executions or FakeExecutions(),
        clock=lambda: NOW,
    )
    return agent, bus, db, proposals, incident


def proposal_for(incident, *, target="orders", runbook="clear_fault", confidence=0.9) -> Proposal:
    return Proposal(
        source_agent="diagnoser",
        incident_id=incident.id,
        target=target,
        cause_class="cpu_spike",
        runbook_id=runbook,
        confidence=confidence,
        diagnosis_id=uuid4(),
    )


async def test_auto_approves_low_radius(topology, settings):
    agent, bus, db, proposals, incident = build(topology, settings)
    await agent.handle_proposal(proposal_for(incident))
    assert len(bus.published) == 1
    subject, message = bus.published[0]
    assert subject == Subjects.INCIDENT_DECISION
    assert isinstance(message, SafetyDecision)
    assert message.decision is Decision.approve
    assert message.decided_by == "safety"
    assert message.blast_radius == pytest.approx(2 / 6)
    assert message.impacted == ["api-gateway", "orders"]
    assert proposals.decisions[0]["decision"] is Decision.approve
    assert proposals.decisions[0]["decided_at"] == NOW
    assert db.commits == 1


async def test_limits_override_approval(topology, settings):
    agent, bus, _, proposals, incident = build(topology, settings, executions=FakeExecutions(recent=3))
    await agent.handle_proposal(proposal_for(incident))
    assert bus.published[0][1].decision is Decision.needs_human
    assert proposals.decisions[0]["reason"].startswith("rate_limit")


async def test_cooldown_override(topology):
    settings = Settings(_env_file=None, safety_cooldown_sec=60)
    agent, bus, _, _, incident = build(topology, settings, executions=FakeExecutions(last=NOW - timedelta(seconds=10)))
    await agent.handle_proposal(proposal_for(incident))
    assert bus.published[0][1].reason.startswith("cooldown")


async def test_needs_human_for_high_radius_target(topology, settings):
    incident = make_incident(service="inventory")
    agent, bus, _, _, _ = build(topology, settings, incident=incident)
    await agent.handle_proposal(proposal_for(incident, target="inventory", confidence=0.7))
    assert bus.published[0][1].decision is Decision.needs_human


async def test_duplicate_message_is_skipped(topology, settings):
    agent, bus, db, proposals, incident = build(topology, settings, claim=False)
    await agent.handle_proposal(proposal_for(incident))
    assert bus.published == []
    assert proposals.decisions == []
    assert db.claimed[0][1] == "safety"


async def test_proposal_for_non_proposed_incident_is_ignored(topology, settings):
    incident = make_incident(state=State.closed)
    agent, bus, _, proposals, _ = build(topology, settings, incident=incident)
    await agent.handle_proposal(proposal_for(incident))
    assert bus.published == []
    assert proposals.decisions == []


async def test_unknown_incident_is_ignored(topology, settings):
    agent, bus, _, _, _ = build(topology, settings)
    stray = make_incident()
    await agent.handle_proposal(proposal_for(stray))
    assert bus.published == []


async def test_serve_subscribes_to_proposals(topology, settings):
    agent, bus, _, _, _ = build(topology, settings)
    import asyncio

    task = asyncio.create_task(agent.serve())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bus.subscriptions[0][0] == Subjects.INCIDENT_PROPOSAL
    assert bus.subscriptions[0][1] is Proposal
