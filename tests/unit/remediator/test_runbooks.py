from pathlib import Path

import pytest

from argus.remediator.runbooks import ActionType, RunbookError, RunbookLibrary
from argus.shared.models import CauseClass


def test_every_cause_class_maps_to_exactly_one_runbook(runbooks):
    seen = {cause: runbooks.for_cause(cause).id for cause in CauseClass}
    assert seen == {
        CauseClass.container_kill: "restart_container",
        CauseClass.cpu_spike: "clear_fault",
        CauseClass.memory_leak: "clear_fault",
        CauseClass.error_burst: "clear_fault",
        CauseClass.latency_injection: "reset_proxy",
        CauseClass.dependency_outage: "reset_proxy",
        CauseClass.none: "scale_noop",
    }
    assert runbooks.ids == ["clear_fault", "reset_proxy", "restart_container", "scale_noop"]


def test_shipped_runbooks_declare_action_verify_rollback(runbooks):
    reset = runbooks.get("reset_proxy")
    assert reset.action.type is ActionType.toxiproxy_reset
    assert reset.action.proxy == "auto"
    assert reset.verify.probes == 3
    assert reset.rollback.type == "none"
    assert runbooks.get("scale_noop").verify.require_error_rate_below == 1.0


def test_unknown_runbook_raises(runbooks):
    with pytest.raises(RunbookError):
        runbooks.get("nope")


VERIFY = "verify: {probes: 1, interval_sec: 0, require_error_rate_below: 0.1}"


def _runbook(runbook_id: str, action: str = "docker_restart", extra: str = "") -> str:
    lines = [
        f"id: {runbook_id}",
        "applies_to: [container_kill]",
        f"action: {{type: {action}}}",
        VERIFY,
        "rollback: {type: none}",
    ]
    if extra:
        lines.append(extra)
    return "\n".join(lines) + "\n"


def _write(tmp_path: Path, name: str, body: str) -> None:
    (tmp_path / name).write_text(body, encoding="utf-8")


def test_invalid_yaml_rejected(tmp_path):
    _write(tmp_path, "bad.yaml", _runbook("bad", action="launch_missiles"))
    with pytest.raises(RunbookError, match=r"invalid runbook bad\.yaml"):
        RunbookLibrary.load(tmp_path)


def test_missing_cause_coverage_rejected(tmp_path):
    _write(tmp_path, "only.yaml", _runbook("only"))
    with pytest.raises(RunbookError, match="no runbook covers"):
        RunbookLibrary.load(tmp_path)


def test_duplicate_cause_rejected(tmp_path):
    for name in ("a", "b"):
        _write(tmp_path, f"{name}.yaml", _runbook(name))
    with pytest.raises(RunbookError, match="claimed by both"):
        RunbookLibrary.load(tmp_path)


def test_empty_directory_rejected(tmp_path):
    with pytest.raises(RunbookError, match="no runbooks found"):
        RunbookLibrary.load(tmp_path)


def test_extra_fields_rejected(tmp_path):
    _write(tmp_path, "x.yaml", _runbook("x", extra="shell: rm -rf /"))
    with pytest.raises(RunbookError):
        RunbookLibrary.load(tmp_path)
