#!/usr/bin/env python3
"""Post-process every run that finished (or grew) since it was last processed.

Host Python, stdlib only - NOT through run_openmc.sh (it starts run_openmc.sh itself).

    python3 process_new_runs.py             # process what's new
    python3 process_new_runs.py --dry-run   # only say what would run
    python3 process_new_runs.py --force     # reprocess everything

Two kinds of run under runs/:
  * single runs (statepoint.*.h5 / depletion_results.h5 at the top) -> postprocess.py, which
    rebuilds results/*.parquet from all runs, so it runs once if any single run is new or changed;
  * cycle runs (cycle_state.json)  -> python -m fuel_cycle.burnup_map <run>, when burnup/burnup.parquet
    is missing or older than the newest complete cycle.
Runs a container is still writing (status_dashboard.jobs(), the same check jobq uses) or whose
outputs changed in the last --settle-min minutes are left for the next time.  What was processed
is kept in logs/processed_runs.json; a failure isn't recorded, so it is retried next time.
Status: logs/process_status.json.  Every morning: deploy/prism-process.{service,timer}.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "runs"
STATE = ROOT / "logs" / "processed_runs.json"
STATUS = ROOT / "logs" / "process_status.json"
sys.path.insert(0, str(ROOT))
from status_dashboard import jobs as docker_jobs  # noqa: E402


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _mtime(paths) -> float:
    return max((p.stat().st_mtime for p in paths if p.exists()), default=0.0)


def single_outputs(run: Path) -> list[Path]:
    return [*run.glob("statepoint.*.h5"), run / "depletion_results.h5"]


def complete_cycles(run: Path) -> list[Path]:
    """Cycle dirs burnup_map reads (same rule as burnup_map._cycle_dirs)."""
    return [d for d in sorted(run.glob("cycle_*"))
            if re.fullmatch(r"cycle_\d+", d.name)
            and (d / "depletion_results.h5").exists() and (d / "materials.xml").exists()]


def busy() -> tuple[set[str], list[str]]:
    """(cycle run dirs in use, command lines of the other running containers)."""
    dirs, cmds = set(), []
    for j in docker_jobs():
        if j["run_dir"]:
            dirs.add(j["run_dir"])
        else:
            cmds.append(j["cmd"])
    return dirs, cmds


def run_openmc(argv: list[str], node: str) -> int:
    print(f"$ ./run_openmc.sh {' '.join(argv)}", flush=True)
    env = dict(os.environ, NUMA_NODE=node, THREADS="4")
    return subprocess.run(["./run_openmc.sh", *argv], cwd=ROOT, env=env).returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignore logs/processed_runs.json")
    ap.add_argument("--settle-min", type=float, default=15,
                    help="skip runs whose outputs changed this recently (default 15)")
    opts = ap.parse_args()

    start = time.time()
    print(f"===== process_new_runs {now()}", flush=True)
    state = {} if opts.force or not STATE.exists() else json.loads(STATE.read_text())
    state.setdefault("single", {})
    state.setdefault("cycles", {})
    busy_dirs, busy_cmds = busy()
    busy_nodes = {str(j["node"]) for j in docker_jobs()}
    node = "1" if "0" in busy_nodes and "1" not in busy_nodes else "0"
    settled = time.time() - opts.settle_min * 60

    singles, cycles, skipped = {}, [], []
    for run in sorted(p for p in RUNS.iterdir() if p.is_dir()) if RUNS.exists() else []:
        if (run / "cycle_state.json").exists():
            cyc = complete_cycles(run)
            if not cyc:
                continue
            newest = _mtime(d / "depletion_results.h5" for d in cyc)
            done = _mtime([run / "burnup" / "burnup.parquet"])
            if not opts.force and done >= newest:
                continue
            if run.name in busy_dirs:
                skipped.append(f"{run.name} (running)")
            elif newest > settled:
                skipped.append(f"{run.name} (written {int((time.time() - newest) / 60)} min ago)")
            else:
                cycles.append(run)
        elif any(p.exists() for p in single_outputs(run)):
            stamp = _mtime(single_outputs(run))
            stem = run.name.split("__")[0]
            if any(stem in c for c in busy_cmds):
                skipped.append(f"{run.name} (running)")
            elif stamp > settled:
                skipped.append(f"{run.name} (written {int((time.time() - stamp) / 60)} min ago)")
            else:
                singles[run.name] = stamp

    new_singles = sorted(n for n, s in singles.items() if state["single"].get(n) != s)
    gone = sorted(set(state["single"]) - set(singles) - {s.split(" ")[0] for s in skipped})
    print(f"single runs new/changed: {new_singles or 'none'}" + (f"; removed: {gone}" if gone else ""))
    print(f"cycle runs needing burnup maps: {[r.name for r in cycles] or 'none'}")
    for s in skipped:
        print(f"skipped: {s}")
    if opts.dry_run:
        return 0

    failed, done = [], []
    if new_singles or gone:
        if run_openmc(["python", "postprocess.py"], node) == 0:
            state["single"] = {n: s for n, s in singles.items()}
            done.append(f"postprocess ({len(new_singles)} new/changed)")
        else:
            failed.append("postprocess.py")
    for run in cycles:
        if run_openmc(["python", "-m", "fuel_cycle.burnup_map", f"runs/{run.name}"], node) == 0:
            state["cycles"][run.name] = now()
            done.append(f"burnup_map {run.name}")
        else:
            failed.append(f"burnup_map {run.name}")

    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    STATUS.write_text(json.dumps(dict(
        time=now(), state="failed" if failed else "ok", seconds=int(time.time() - start),
        processed=done, failed=failed, skipped=skipped), indent=1) + "\n")
    print(f"done: {done or 'nothing to do'}" + (f"; FAILED: {failed}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
