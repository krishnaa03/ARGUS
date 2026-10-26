from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path


def run(*args: str) -> str:
    if shutil.which(args[0]) is None:
        return ""
    try:
        return subprocess.run(args, capture_output=True, text=True, check=False, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def cpu_model() -> str:
    if sys.platform == "darwin":
        return run("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor()
    for line in read("/proc/cpuinfo").splitlines():
        if line.lower().startswith("model name"):
            return line.split(":", 1)[1].strip()
    return platform.processor() or "unknown"


def ram_gb() -> str:
    if sys.platform == "darwin":
        raw = run("sysctl", "-n", "hw.memsize")
        return f"{int(raw) / 1024**3:.1f} GB" if raw.isdigit() else "unknown"
    for line in read("/proc/meminfo").splitlines():
        if line.startswith("MemTotal"):
            kb = int(line.split()[1])
            return f"{kb / 1024**2:.1f} GB"
    return "unknown"


def disk_type() -> str:
    if sys.platform == "darwin":
        info = run("diskutil", "info", "/")
        for line in info.splitlines():
            if "Solid State" in line:
                return "SSD" if "Yes" in line else "HDD"
        return "unknown"
    out = run("lsblk", "-d", "-o", "name,rota")
    rows = [r.split() for r in out.splitlines()[1:] if r.strip()]
    if not rows:
        return "unknown"
    kinds = {"SSD" if r[1] == "0" else "HDD" for r in rows if len(r) > 1}
    return "/".join(sorted(kinds))


def main() -> int:
    lines = [
        "# Benchmark machine",
        "",
        f"- Recorded: {datetime.now(tz=UTC).isoformat(timespec='seconds')}",
        f"- CPU: {cpu_model()}",
        f"- Cores: {os.cpu_count() or 'unknown'}",
        f"- RAM: {ram_gb()}",
        f"- OS: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- Disk: {disk_type()}",
        f"- Docker: {run('docker', 'version', '--format', '{{.Server.Version}}') or 'unknown'}",
        f"- Docker VM: {run('docker', 'info', '--format', '{{.NCPU}}') or '?'} CPUs, "
        f"{round(int(run('docker', 'info', '--format', '{{.MemTotal}}') or 0) / 2**30, 1)} GB "
        "(every container in the stack shares this allocation)",
        f"- Python: {platform.python_version()}",
        f"- Go: {run('go', 'version') or 'unknown'}",
        "",
        "All timings are localhost inside Docker Desktop on this machine; "
        "each result file records its run id and mode.",
    ]
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
