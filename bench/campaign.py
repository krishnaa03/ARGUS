from __future__ import annotations

import argparse
import math
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from common import (
    CAMPAIGN_SAFETY_LIMITS,
    FAULT_CLASSES,
    ArgusApi,
    Incident,
    compute_metrics,
    ensure_chaosctl,
    fault_plan,
    inject_fault,
    iso,
    llm_mode,
    load_faults,
    merge_checkpoint,
    now_utc,
    read_json,
    safety_limits_in_use,
    wait_process,
    write_json,
)

RESULTS = Path(__file__).resolve().parent / "results"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ARGUS fault-injection campaign: MTTD, MTTR, false positives")
    parser.add_argument("--faults", type=int, default=510)
    parser.add_argument("--quiet-windows", type=int, default=60)
    parser.add_argument("--quiet-seconds", type=int, default=90)
    parser.add_argument("--cooldown", type=int, default=10)
    parser.add_argument("--duration", type=int, default=45)
    parser.add_argument("--close-timeout", type=int, default=120)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--run-id", default=now_utc().strftime("%Y%m%dT%H%M%SZ"))
    parser.add_argument("--topology", type=Path, default=Path("infra/topology.local.yaml"))
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--chaosctl", type=Path, default=Path("bin/chaosctl"))
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args(argv)
    if args.quick:
        args.faults = 12
        args.quiet_windows = 2
        args.quiet_seconds = 30
    return args


def run_fault(
    args: argparse.Namespace, api: ArgusApi, index: int, fault_class: str, target: str, faults_path: Path
) -> dict[str, Any]:
    started = now_utc()
    proc = inject_fault(
        args.chaosctl,
        fault_class=fault_class,
        target=target,
        duration_sec=args.duration,
        topology=args.topology,
        out=faults_path,
        run_id=args.run_id,
    )
    incident = api.wait_for_closed(target, started - timedelta(seconds=5), args.close_timeout)
    code = wait_process(proc, args.duration + 60)
    return {
        "index": index,
        "fault_id": f"{args.run_id}-{index:04d}",
        "class": fault_class,
        "target": target,
        "started_at": iso(started),
        "finished_at": iso(now_utc()),
        "chaosctl_exit": code,
        "incident_id": incident.incident_id if incident else None,
        "incident_state": incident.state if incident else None,
        "incident_outcome": incident.outcome if incident else None,
    }


def quiet_window(seconds: int) -> dict[str, Any]:
    started = now_utc()
    print(f"quiet window {seconds}s", flush=True)
    time.sleep(seconds)
    return {"started_at": iso(started), "finished_at": iso(now_utc()), "seconds": seconds}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api = ArgusApi(args.api)
    health = api.health()
    if health is None:
        print(f"dashboard API unreachable at {args.api}; start the stack with `make dev`", file=sys.stderr)
        return 2
    chaosctl = ensure_chaosctl(args.chaosctl)
    args.chaosctl = chaosctl
    limits, warnings = safety_limits_in_use(health)
    for warning in warnings:
        print(f"warning: {warning}", flush=True)
    checkpoint_path = RESULTS / f"campaign-{args.run_id}.checkpoint.json"
    faults_path = RESULTS / f"faults-{args.run_id}.jsonl"
    checkpoint = read_json(checkpoint_path) if args.resume else {}
    done_rows = {int(d["index"]): d for d in checkpoint.get("done", [])}
    campaign_start = checkpoint.get("started_at") or iso(now_utc())
    quiet_every = max(1, math.ceil(args.faults / args.quiet_windows)) if args.quiet_windows else 0
    quiet_log: list[dict[str, Any]] = list(checkpoint.get("quiet_windows", []))
    plan = fault_plan(args.faults, FAULT_CLASSES)
    print(
        f"campaign {args.run_id}: {args.faults} faults, {args.quiet_windows} quiet windows, llm={llm_mode(health)}",
        flush=True,
    )
    for index, fault_class, target in plan:
        if index in done_rows:
            continue
        print(f"[{index + 1}/{args.faults}] inject {fault_class} on {target}", flush=True)
        row = run_fault(args, api, index, fault_class, target, faults_path)
        done_rows[index] = row
        print(f"    -> incident={row['incident_id']} outcome={row['incident_outcome']}", flush=True)
        time.sleep(args.cooldown)
        if quiet_every and (index + 1) % quiet_every == 0 and len(quiet_log) < args.quiet_windows:
            quiet_log.append(quiet_window(args.quiet_seconds))
        checkpoint = merge_checkpoint(
            checkpoint,
            {
                "run_id": args.run_id,
                "started_at": campaign_start,
                "done": list(done_rows.values()),
                "quiet_windows": quiet_log,
                "args": {k: str(v) for k, v in vars(args).items()},
            },
        )
        write_json(checkpoint_path, checkpoint)
    while len(quiet_log) < args.quiet_windows:
        quiet_log.append(quiet_window(args.quiet_seconds))
        checkpoint["quiet_windows"] = quiet_log
        write_json(checkpoint_path, checkpoint)
    return finalize(args, api, health, limits, warnings, campaign_start, faults_path, done_rows, quiet_log)


def finalize(
    args: argparse.Namespace,
    api: ArgusApi,
    health: dict[str, Any],
    limits: dict[str, Any],
    warnings: list[str],
    campaign_start: str,
    faults_path: Path,
    done_rows: dict[int, dict[str, Any]],
    quiet_log: list[dict[str, Any]],
) -> int:
    from common import parse_ts

    start_ts = parse_ts(campaign_start) or now_utc()
    time.sleep(5)
    faults = load_faults(faults_path)
    incidents: list[Incident] = api.incident_models(start_ts - timedelta(seconds=30))
    metrics = compute_metrics(faults, incidents)
    ended = now_utc()
    report = {
        "run_id": args.run_id,
        "started_at": campaign_start,
        "ended_at": iso(ended),
        "wall_time_sec": round((ended - start_ts).total_seconds(), 1),
        "llm_mode": llm_mode(health),
        "safety_limits_used": limits,
        "safety_limits_expected": CAMPAIGN_SAFETY_LIMITS,
        "warnings": warnings,
        "args": {k: str(v) for k, v in vars(args).items()},
        "quiet_windows": quiet_log,
        "faults_file": str(faults_path),
        "metrics": metrics,
        "targets": {"mttd_mean_sec": 10, "mttr_mean_sec": 60, "false_positive_rate": 0.02},
        "faults_done": sorted(done_rows.values(), key=lambda d: int(d["index"])),
    }
    out = RESULTS / f"campaign-{ended.strftime('%Y-%m-%d')}.json"
    write_json(out, report)
    m = metrics
    print(
        f"done: faults={m['faults']} incidents={m['incidents']} "
        f"MTTD mean={m['mttd_sec']['mean']}s MTTR mean={m['mttr_sec']['mean']}s "
        f"FP rate={m['false_positive_rate']} -> {out}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
