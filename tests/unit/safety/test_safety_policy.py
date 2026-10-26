import pytest

from argus.safety import blast_radius, policy
from argus.shared.models import Decision


def test_blast_radius_matches_topology(topology):
    assert blast_radius.compute(topology, "api-gateway").radius == pytest.approx(1 / 6)
    assert blast_radius.compute(topology, "orders").radius == pytest.approx(2 / 6)
    assert blast_radius.compute(topology, "inventory").radius == pytest.approx(3 / 6)
    assert blast_radius.compute(topology, "payments").impacted == ("api-gateway", "orders", "payments")


def test_blast_radius_unknown_target_is_total(topology):
    result = blast_radius.compute(topology, "ghost")
    assert result.radius == 1.0
    assert result.impacted == ("ghost",)


@pytest.mark.parametrize(
    ("radius", "confidence", "expected", "code"),
    [
        (0.0, 0.6, Decision.approve, "auto_low"),
        (0.34, 0.6, Decision.approve, "auto_low"),
        (0.34, 0.59, Decision.needs_human, "low_confidence"),
        (0.17, 0.0, Decision.needs_human, "low_confidence"),
        (0.341, 0.85, Decision.approve, "auto_mid"),
        (0.5, 0.85, Decision.approve, "auto_mid"),
        (0.5, 0.849, Decision.needs_human, "low_confidence"),
        (0.67, 0.99, Decision.approve, "auto_mid"),
        (0.671, 1.0, Decision.needs_human, "high_blast_radius"),
        (1.0, 1.0, Decision.needs_human, "high_blast_radius"),
    ],
)
def test_policy_bands(topology, radius, confidence, expected, code):
    verdict = policy.evaluate(topology, target="orders", runbook_id="clear_fault", confidence=confidence, radius=radius)
    assert verdict.decision is expected
    assert verdict.code == code
    assert verdict.text.startswith(code)


@pytest.mark.parametrize("target", ["postgres", "redis", "nats", "prometheus", "loki", "toxiproxy"])
def test_banned_targets_always_need_human(topology, target):
    verdict = policy.evaluate(topology, target=target, runbook_id="restart_container", confidence=1.0, radius=0.0)
    assert verdict.decision is Decision.needs_human
    assert verdict.code == "banned_target"


def test_unknown_target_is_denied(topology):
    verdict = policy.evaluate(topology, target="ghost", runbook_id="clear_fault", confidence=1.0, radius=0.1)
    assert verdict.decision is Decision.deny
    assert verdict.code == "unknown_target"


def test_unknown_runbook_is_denied(topology):
    verdict = policy.evaluate(topology, target="orders", runbook_id="rm_rf", confidence=1.0, radius=0.1)
    assert verdict.decision is Decision.deny
    assert verdict.code == "unknown_runbook"


def test_noop_runbook_is_always_approved(topology):
    verdict = policy.evaluate(topology, target="payments", runbook_id="scale_noop", confidence=0.0, radius=1.0)
    assert verdict.decision is Decision.approve
    assert verdict.code == "noop"


def test_banned_beats_noop(topology):
    verdict = policy.evaluate(topology, target="postgres", runbook_id="scale_noop", confidence=1.0, radius=0.0)
    assert verdict.decision is Decision.needs_human
