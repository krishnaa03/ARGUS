import os
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from common import (
    FAULT_CLASSES,
    TARGET_SERVICES,
    ArgusApi,
    ensure_chaosctl,
    inject_fault,
    now_utc,
    wait_process,
)

ROOT = Path(__file__).resolve().parents[2]
API_URL = os.environ.get("ARGUS_API_URL", "http://localhost:8000")
PROM_URL = os.environ.get("PROMETHEUS_URL", "http://localhost:9090")
AGENTS = {"observer", "orchestrator", "diagnoser", "safety", "remediator", "learner", "dashboard"}
pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def api() -> ArgusApi:
    client = ArgusApi(API_URL)
    if client.health() is None:
        pytest.skip(f"ARGUS dashboard is not reachable at {API_URL}; run `make dev` first")
    return client


def wait_until(
    predicate: Callable[[], bool], timeout_sec: float, poll_sec: float = 3.0, what: str = "condition"
) -> None:
    deadline = time.monotonic() + timeout_sec
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception as exc:
            last_error = str(exc)
        time.sleep(poll_sec)
    pytest.fail(f"timed out after {timeout_sec}s waiting for {what}: {last_error}")


def agents_healthy(api: ArgusApi) -> bool:
    health = api.health() or {}
    rows = health.get("agents") or {}
    if isinstance(rows, list):
        seen = {str(r.get("agent")): bool(r.get("healthy", True)) for r in rows}
    else:
        seen = {str(k): bool(v.get("healthy", True)) if isinstance(v, dict) else bool(v) for k, v in rows.items()}
    return all(seen.get(a) for a in AGENTS - {"dashboard"})


def traffic_flowing() -> bool:
    query = 'sum(rate(http_requests_total{service="api-gateway"}[1m]))'
    response = httpx.get(f"{PROM_URL}/api/v1/query", params={"query": query}, timeout=10)
    response.raise_for_status()
    result = response.json()["data"]["result"]
    return bool(result) and float(result[0]["value"][1]) > 1.0


def test_every_fault_class_resolves_and_quiet_window_is_quiet(api: ArgusApi, quick: bool) -> None:
    chaosctl = ensure_chaosctl(ROOT / "bin" / "chaosctl")
    topology = ROOT / "infra" / "topology.local.yaml"
    out = ROOT / "bench" / "results" / f"faults-e2e-{now_utc().strftime('%Y%m%dT%H%M%SZ')}.jsonl"
    wait_until(lambda: agents_healthy(api), 180, what="all agents healthy")
    wait_until(traffic_flowing, 180, what="loadgen traffic through the gateway")
    failures: list[str] = []
    for index, fault_class in enumerate(FAULT_CLASSES):
        target = TARGET_SERVICES[index % len(TARGET_SERVICES)]
        started = now_utc()
        proc = inject_fault(
            chaosctl,
            fault_class=fault_class,
            target=target,
            duration_sec=30 if quick else 45,
            topology=topology,
            out=out,
            run_id="e2e",
        )
        incident = api.wait_for_closed(target, started - timedelta(seconds=5), 90)
        wait_process(proc, 120)
        if incident is None or incident.outcome != "resolved":
            state = incident.state if incident else "no incident"
            outcome = incident.outcome if incident else None
            failures.append(f"{fault_class}@{target}: {state}/{outcome}")
        time.sleep(5 if quick else 10)
    assert not failures, "\n".join(failures)
    quiet_start = now_utc()
    time.sleep(30 if quick else 120)
    opened = api.incidents(since=quiet_start)
    assert opened == [], f"incidents opened during the quiet window: {[r['id'] for r in opened]}"
