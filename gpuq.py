#!/usr/bin/env python3
"""
GPU worker: runs the cycle runner's GPU search transports on the Intel B60s.

Host Python, stdlib only (like jobq.py) - NOT through run_openmc.sh.  The cycle runner
(fuel_cycle.gpu_transport, inside the prism-openmc container) drops jobs in
runs/<run>/gpu_spool/<job>/ (XML already converted for the 0.13 GPU fork, job.json last);
this worker claims each ready job, runs it on a free card in the GPU image and writes
result.json next to it.

    python3 gpuq.py run [--interval 2]      # the worker; permanent: deploy/prism-gpuq.service
    python3 gpuq.py status                  # cards, heartbeat, pending/running jobs

One job per card.  Each GPU container gets its card's render node, the card's NUMA node
memory and that node's RESERVE_CORES physical cores (the ones run_openmc.sh keeps away from
CPU jobs), so it can run next to a CPU job on the same node.  Containers run detached
(gpuq-<job>) and write their exit code into the job directory, so restarting the worker
leaves running transports alone; a claim with neither a running container nor an exit code
(a crash) is released and the job requeued.
"""
from __future__ import annotations

import argparse
import glob
import grp
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from fuel_cycle.gpu_xml import parse_keff  # noqa: E402

HEARTBEAT = ROOT / "queue" / "gpuq_heartbeat.json"
IMAGE = os.environ.get("GPUQ_IMAGE", "prism-openmc-gpu:intel")
XS_DIR = "/opt/data/openmc/xs"
XS_XML = "/xs/endfb-viii.0-hdf5/cross_sections.xml"
RESERVE_CORES = int(os.environ.get("RESERVE_CORES", "2"))
HOST_THREADS = 4


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


# ---------------------------------------------------------------- cards

def _node_reserved_cpus(node: int, k: int = RESERVE_CORES) -> str:
    """The first k physical cores of a NUMA node (run_openmc.sh leaves these out)."""
    out = subprocess.run(["lscpu", "-p=CPU,CORE,NODE"], capture_output=True, text=True).stdout
    cores: dict[int, list[int]] = {}
    for line in out.splitlines():
        if line.startswith("#"):
            continue
        cpu, core, n = (int(x) for x in line.split(","))
        if n == node:
            cores.setdefault(core, []).append(cpu)
    keep = [c for core in list(cores)[:max(k, 1)] for c in cores[core]]
    return ",".join(str(c) for c in sorted(keep))


def cards() -> list[dict]:
    """Intel xe cards: PCI address, render node, NUMA node, cpus for the host process."""
    out = []
    base = Path("/sys/bus/pci/drivers/xe")
    for d in sorted(base.glob("0000:*")) if base.exists() else []:
        render = Path(f"/dev/dri/by-path/pci-{d.name}-render")
        if not render.exists():
            continue
        node = int((d / "numa_node").read_text().strip())
        node = max(node, 0)
        out.append(dict(pci=d.name, render=os.path.realpath(render), node=node,
                        cpus=_node_reserved_cpus(node)))
    return out


# ---------------------------------------------------------------- docker

def _docker(args: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    in_group = os.geteuid() == 0 or grp.getgrnam("docker").gr_gid in os.getgroups()
    cmd = ["docker", *args] if in_group else ["sg", "docker", "-c", shlex.join(["docker", *args])]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def running_containers() -> set[str]:
    r = _docker(["ps", "--filter", "name=^gpuq-", "--format", "{{.Names}}"])
    return set(r.stdout.split())


def container_name(job: Path) -> str:
    return "gpuq-" + job.name


def start(job: Path, card: dict) -> bool:
    args = ["run", "-d", "--rm", "--name", container_name(job),
            "--device", card["render"], "--cpuset-cpus", card["cpus"], "--cpuset-mems", str(card["node"]),
            "-u", f"{os.getuid()}:{os.getgid()}", "-v", f"{job}:/work", "-w", "/work",
            "-v", f"{XS_DIR}:/xs:ro", "-e", f"OPENMC_CROSS_SECTIONS={XS_XML}",
            "-e", f"OMP_NUM_THREADS={HOST_THREADS}",
            IMAGE, "sh", "-c", "openmc > openmc.log 2>&1; echo $? > exit_code"]
    r = _docker(args)
    if r.returncode != 0:
        log(f"start {job.name} on {card['pci']} failed: {r.stderr.strip()[:300]}")
    return r.returncode == 0


# ---------------------------------------------------------------- jobs

def jobs() -> list[Path]:
    """Job directories with job.json (ready), oldest first."""
    js = [Path(p).parent for p in glob.glob(str(ROOT / "runs" / "*" / "gpu_spool" / "*" / "job.json"))]
    return sorted(js, key=lambda j: (j / "job.json").stat().st_mtime)


def _claim(job: Path, card: dict) -> bool:
    try:
        fd = os.open(job / "claim", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        json.dump({"card": card["pci"], "time": time.time()}, f)
    return True


def _write_result(job: Path, doc: dict) -> None:
    tmp = job / "result.json.tmp"
    tmp.write_text(json.dumps(doc, indent=1))
    os.replace(tmp, job / "result.json")


def finish(job: Path) -> None:
    claim = json.loads((job / "claim").read_text())
    try:
        rc = int((job / "exit_code").read_text().strip())
    except (OSError, ValueError):
        rc = -1
    text = (job / "openmc.log").read_text(errors="replace") if (job / "openmc.log").exists() else ""
    kk = parse_keff(text)
    import re
    rates = {m.group(1): float(m.group(2))
             for m in re.finditer(r"Calculation Rate \((\w+)\)\s+=\s+([\d.eE+]+)", text)}
    el = re.search(r"Total time elapsed\s+=\s+([\d.eE+-]+)", text)
    doc = dict(k=kk[0] if kk else None, k_sd=kk[1] if kk else None, exit=rc if rc != 0 else (0 if kk else 1),
               card=claim["card"], rates=rates, elapsed_s=float(el.group(1)) if el else None,
               wall_s=round(time.time() - claim["time"], 1))
    _write_result(job, doc)
    k = f"{doc['k']:.5f} ± {doc['k_sd']:.5f}" if kk else "no k"
    log(f"done  {job.parent.parent.name}/{job.name} on {claim['card']}: exit {rc}, {k}, {doc['wall_s']} s")


def step(cs: list[dict], first: bool = False) -> dict:
    """One scheduling pass; returns {pci: job name} of busy cards."""
    live = running_containers()
    busy: dict[str, str] = {}
    pending = []
    for job in jobs():
        if (job / "result.json").exists():
            continue
        claimed = (job / "claim").exists()
        if not claimed:
            pending.append(job)
            continue
        name = container_name(job)
        if (job / "exit_code").exists() and name not in live:
            finish(job)
        elif name in live:
            if (job / "cancel").exists():
                _docker(["stop", "-t", "10", name])
                log(f"cancel {job.name}")
            busy[json.loads((job / "claim").read_text())["card"]] = job.name
        elif first or time.time() - (job / "claim").stat().st_mtime > 120:
            (job / "claim").unlink(missing_ok=True)      # crashed before/without exit code
            log(f"requeue {job.name} (claimed, but no container and no exit code)")
            pending.append(job)
    for job in pending:
        if (job / "cancel").exists():
            _write_result(job, dict(k=None, k_sd=None, exit=-2, card=None, rates={}))
            continue
        free = [c for c in cs if c["pci"] not in busy]
        if not free:
            break
        card = free[0]
        if _claim(job, card) and start(job, card):
            busy[card["pci"]] = job.name
            log(f"start {job.parent.parent.name}/{job.name} on {card['pci']} (node {card['node']})")
        elif (job / "claim").exists():
            (job / "claim").unlink(missing_ok=True)
    return busy


def heartbeat(cs: list[dict], busy: dict) -> None:
    HEARTBEAT.parent.mkdir(exist_ok=True)
    tmp = HEARTBEAT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"time": time.time(), "pid": os.getpid(), "image": IMAGE, "cards": len(cs),
                               "busy": busy, "card_list": [c["pci"] for c in cs]}))
    os.chmod(tmp, 0o644)
    os.replace(tmp, HEARTBEAT)


def run(interval: float) -> None:
    cs = cards()
    if not cs:
        sys.exit("no Intel xe GPUs with a render node")
    log(f"gpuq: {len(cs)} cards ({', '.join(c['pci'] + ' node ' + str(c['node']) for c in cs)}), image {IMAGE}")
    first = True
    while True:
        try:
            busy = step(cs, first)
            heartbeat(cs, busy)
        except Exception as e:   # keep serving; the heartbeat goes stale if this repeats
            log(f"error: {e!r}")
        first = False
        time.sleep(interval)


def status() -> None:
    try:
        hb = json.loads(HEARTBEAT.read_text())
        age = time.time() - hb["time"]
        print(f"worker pid {hb['pid']}, heartbeat {age:.0f} s ago, image {hb['image']}")
        for c in hb["card_list"]:
            print(f"  {c}: {hb['busy'].get(c, 'idle')}")
    except (OSError, ValueError, KeyError):
        print("no worker heartbeat")
    for job in jobs():
        state = ("done" if (job / "result.json").exists() else
                 "running" if (job / "claim").exists() else "pending")
        print(f"  {state:8s} {job.parent.parent.name}/{job.name}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("--interval", type=float, default=2.0)
    sub.add_parser("status")
    a = ap.parse_args()
    run(a.interval) if a.cmd == "run" else status()


if __name__ == "__main__":
    main()
