from __future__ import annotations

import argparse
import statistics
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from common import (
    TARGET_SERVICES,
    ArgusApi,
    ensure_chaosctl,
    inject_fault,
    iso,
    llm_mode,
    now_utc,
    read_json,
    wait_process,
    write_json,
)

RESULTS = Path(__file__).resolve().parent / "results"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ARGUS memory ablation: diagnosis time with memory off vs on")
    parser.add_argument("--classes", default="container_kill,memory_leak,latency_injection")
    parser.add_argument("--per-class", type=int, default=20)
    parser.add_argument("--duration", type=int, default=45)
    parser.add_argument("--cooldown", type=int, default=10)
    parser.add_argument("--close-timeout", type=int, default=120)
    parser.add_argument("--run-id", default=now_utc().strftime("%Y%m%dT%H%M%SZ"))
    parser.add_argument("--phase", type=int, choices=(1, 2), default=None)
    parser.add_argument("--topology", type=Path, default=Path("infra/topology.local.yaml"))
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--chaosctl", type=Path, default=Path("bin/chaosctl"))
    return parser.parse_args(argv)


def memory_enabled(health: dict[str, Any] | None) -> bool | None:
    source = (health or {}).get("settings") or health or {}
    for key in ("memory_enabled", "argus_memory_enabled", "ARGUS_MEMORY_ENABLED"):
        if key in source:
            value = source[key]
            return value if isinstance(value, bool) else str(value).lower() in {"1", "true", "yes"}
    return None


def run_phase(args: argparse.Namespace, api: ArgusApi, phase: int, classes: list[str]) -> dict[str, Any]:
    faults_path = RESULTS / f"faults-ablation-{args.run_id}-phase{phase}.jsonl"
    rows: list[dict[str, Any]] = []
    total = len(classes) * args.per_class
    index = 0
    for round_index in range(args.per_class):
        for fault_class in classes:
            target = TARGET_SERVICES[(round_index * len(classes) + classes.index(fault_class)) % len(TARGET_SERVICES)]
            index += 1
            print(f"[phase {phase} {index}/{total}] inject {fault_class} on {target}", flush=True)
            started = now_utc()
            proc = inject_fault(
                args.chaosctl,
                fault_class=fault_class,
                target=target,
                duration_sec=args.duration,
                topology=args.topology,
                out=faults_path,
                run_id=f"{args.run_id}-p{phase}",
            )
            incident = api.wait_for_closed(target, started - timedelta(seconds=5), args.close_timeout)
            wait_process(proc, args.duration + 60)
            diagnosing = incident.durations_sec.get("diagnosing") if incident else None
            rows.append(
                {
                    "class": fault_class,
                    "target": target,
                    "incident_id": incident.incident_id if incident else None,
                    "outcome": incident.outcome if incident else None,
                    "diagnosis_mode": incident.diagnosis_mode if incident else None,
                    "fast_path": incident.fast_path if incident else None,
                    "diagnosing_sec": diagnosing,
                }
            )
            print(f"    -> diagnosing={diagnosing}s mode={rows[-1]['diagnosis_mode']}", flush=True)
            time.sleep(args.cooldown)
    return {"phase": phase, "faults_file": str(faults_path), "rows": rows, "finished_at": iso(now_utc())}


def per_class_stats(rows: list[dict[str, Any]], classes: list[str]) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    for cls in classes:
        values = [float(r["diagnosing_sec"]) for r in rows if r["class"] == cls and r["diagnosing_sec"] is not None]
        stats[cls] = {
            "count": len(values),
            "mean": round(statistics.fmean(values), 3) if values else None,
            "median": round(statistics.median(values), 3) if values else None,
        }
    everything = [float(r["diagnosing_sec"]) for r in rows if r["diagnosing_sec"] is not None]
    stats["overall"] = {
        "count": len(everything),
        "mean": round(statistics.fmean(everything), 3) if everything else None,
        "median": round(statistics.median(everything), 3) if everything else None,
    }
    return stats


def reduction(off: dict[str, Any], on: dict[str, Any]) -> float | None:
    a = off.get("overall", {}).get("mean")
    b = on.get("overall", {}).get("mean")
    if a is None or b is None or a == 0:
        return None
    return round((a - b) / a * 100.0, 2)


def phase_file(run_id: str) -> Path:
    return RESULTS / f"ablation-{run_id}.phase.json"


def check_memory(api: ArgusApi, expected: bool) -> tuple[dict[str, Any] | None, list[str]]:
    health = api.health()
    warnings: list[str] = []
    if health is None:
        print("dashboard API unreachable; start the stack with `make dev`", file=sys.stderr)
        sys.exit(2)
    actual = memory_enabled(health)
    if actual is None:
        warnings.append(f"/api/health does not report memory state; assuming ARGUS_MEMORY_ENABLED={expected}")
    elif actual != expected:
        print(f"ARGUS_MEMORY_ENABLED is {actual}, expected {expected}; restart the agents and retry", file=sys.stderr)
        sys.exit(3)
    return health, warnings


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    classes = [c.strip() for c in args.classes.split(",") if c.strip()]
    api = ArgusApi(args.api)
    args.chaosctl = ensure_chaosctl(args.chaosctl)
    state = read_json(phase_file(args.run_id))
    warnings: list[str] = list(state.get("warnings", []))
    phases = [1, 2] if args.phase is None else [args.phase]
    if 1 in phases:
        health, new_warnings = check_memory(api, expected=False)
        warnings.extend(new_warnings)
        state = {
            "run_id": args.run_id,
            "llm_mode": llm_mode(health),
            "started_at": iso(now_utc()),
            "phase1": run_phase(args, api, 1, classes),
            "warnings": warnings,
        }
        write_json(phase_file(args.run_id), state)
        print(
            "phase 1 done. Restart the agents with ARGUS_MEMORY_ENABLED=true "
            "(the learner seeds memory from phase 1 postmortems) and run phase 2:\n"
            f"  uv run python bench/memory_ablation.py --phase 2 --run-id {args.run_id}",
            flush=True,
        )
        if args.phase == 1:
            return 0
        input("press enter when the agents are back with memory enabled... ")
    if 2 in phases:
        if "phase1" not in state:
            print("phase 1 results missing; run --phase 1 first", file=sys.stderr)
            return 4
        health, new_warnings = check_memory(api, expected=True)
        warnings.extend(new_warnings)
        state["phase2"] = run_phase(args, api, 2, classes)
        off = per_class_stats(state["phase1"]["rows"], classes)
        on = per_class_stats(state["phase2"]["rows"], classes)
        ended = now_utc()
        report = {
            "run_id": args.run_id,
            "llm_mode": state.get("llm_mode", llm_mode(health)),
            "started_at": state.get("started_at"),
            "ended_at": iso(ended),
            "classes": classes,
            "per_class": args.per_class,
            "memory_off": off,
            "memory_on": on,
            "reduction_pct": reduction(off, on),
            "target_reduction_pct": 38,
            "fast_path_hits": sum(1 for r in state["phase2"]["rows"] if r.get("fast_path")),
            "warnings": warnings,
            "phase1": state["phase1"],
            "phase2": state["phase2"],
        }
        out = RESULTS / f"ablation-{ended.strftime('%Y-%m-%d')}.json"
        write_json(out, report)
        print(
            f"done: memory off mean={off['overall']['mean']}s on mean={on['overall']['mean']}s "
            f"reduction={report['reduction_pct']}% -> {out}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
