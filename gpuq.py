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

One job per card, unless job.json asks for more ("cards": 2): such a job waits for that many
free cards (later jobs wait behind it) and runs one MPI rank per card in IMAGE_MPI.  Each GPU container gets its card's render node, the card's NUMA node
memory and that node's RESERVE_CORES physical cores (the ones run_openmc.sh keeps away from
CPU jobs), so it can run next to a CPU job on the same node.  Containers run detached
(gpuq-<job>) and write their exit code into the job directory, so restarting the worker
leaves running transports alone; a claim with neither a running container nor an exit code
(a crash) is released and the job requeued.

Several hosts: run one worker per host on the same repo (the other hosts mount it over NFS at any
path; every path the worker uses is relative to its own copy of this file).  Claims are made with
O_EXCL, which NFSv4 keeps atomic, and carry the claiming host; a worker manages only its own
claims, and releases another host's only when that host's heartbeat is HOST_STALE_S old.  Each
worker writes queue/gpuq/<host>.json; the one that can write queue/ (the repo owner's host) also
keeps the old single-host queue/gpuq_heartbeat.json, which claims without a host belong to.
"""
from __future__ import annotations

import argparse
import glob
import grp
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from fuel_cycle.gpu_xml import parse_keff  # noqa: E402

HEARTBEAT = ROOT / "queue" / "gpuq_heartbeat.json"   # single-host (legacy) heartbeat
HEARTBEAT_DIR = ROOT / "queue" / "gpuq"                # one <host>.json per worker
HOST = os.environ.get("GPUQ_HOST") or socket.gethostname().split(".")[0]
HOST_STALE_S = 600.0
IMAGE = os.environ.get("GPUQ_IMAGE", "prism-openmc-gpu:intel")
IMAGE_MPI = os.environ.get("GPUQ_IMAGE_MPI", "prism-openmc-gpu:intel-mpi")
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


def _user_gid() -> int:
    import pwd
    return pwd.getpwuid(os.getuid()).pw_gid


def container_name(job: Path) -> str:
    return "gpuq-" + job.name


def start(job: Path, use: list[dict]) -> bool:
    """Run the job on the cards in `use`: plain openmc on one, one MPI rank per card on several."""
    n = len(use)
    devices = [a for c in use for a in ("--device", c["render"])]
    if n == 1:
        image, cmd = IMAGE, "openmc"
    else:
        image = IMAGE_MPI
        cmd = (f"mpiexec -n {n} -genv I_MPI_PIN_DOMAIN numa -genv ZE_ENABLE_PCI_ID_DEVICE_ORDER 1 "
               "-genv I_MPI_FABRICS shm openmc-gpu-rank")
        devices += ["--shm-size", "2g"]
    args = ["run", "-d", "--rm", "--name", container_name(job), *devices,
            "--cpuset-cpus", ",".join(c["cpus"] for c in use),
            "--cpuset-mems", ",".join(str(x) for x in sorted({c["node"] for c in use})),
            # the user's own primary group, not getgid(): under `sg docker` that is docker, and a
            # process whose gid differs from the dashboard's hides its /proc/<pid>/fdinfo (VRAM)
            "-u", f"{os.getuid()}:{_user_gid()}", "-v", f"{job}:/work", "-w", "/work",
            "-v", f"{XS_DIR}:/xs:ro", "-e", f"OPENMC_CROSS_SECTIONS={XS_XML}",
            "-e", f"OMP_NUM_THREADS={HOST_THREADS}",
            image, "sh", "-c", f"{cmd} > openmc.log 2>&1; echo $? > exit_code"]
    r = _docker(args)
    if r.returncode != 0:
        log(f"start {job.name} on {_names(use)} failed: {r.stderr.strip()[:300]}")
    return r.returncode == 0


# ---------------------------------------------------------------- jobs

def jobs() -> list[Path]:
    """Job directories with job.json (ready), oldest first."""
    js = [Path(p).parent for p in glob.glob(str(ROOT / "runs" / "*" / "gpu_spool" / "*" / "job.json"))]
    return sorted(js, key=lambda j: (j / "job.json").stat().st_mtime)


def _names(use: list[dict]) -> str:
    return "+".join(c["pci"] for c in use)


def _cards_wanted(job: Path, available: int) -> int:
    """Cards the job asks for, capped at what this host has."""
    try:
        n = int(json.loads((job / "job.json").read_text()).get("cards", 1))
    except (OSError, ValueError, TypeError):
        n = 1
    return max(1, min(n, available))


def _claim(job: Path, use: list[dict]) -> bool:
    try:
        fd = os.open(job / "claim", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        json.dump({"card": _names(use), "time": time.time(), "host": HOST}, f)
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


def _legacy_writer() -> bool:
    """Whether this worker keeps the single-host heartbeat (and owns claims without a host)."""
    if HEARTBEAT.exists():
        return os.access(HEARTBEAT, os.W_OK)
    d = HEARTBEAT.parent
    return os.access(d if d.exists() else d.parent, os.W_OK)


def heartbeats() -> dict[str, dict]:
    """host -> heartbeat doc of every worker (per-host files, plus the legacy one if no host file
    covers it)."""
    out: dict[str, dict] = {}
    for p in sorted(HEARTBEAT_DIR.glob("*.json")):
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        out[doc.get("host") or p.stem] = doc
    try:
        doc = json.loads(HEARTBEAT.read_text())
        out.setdefault(doc.get("host") or "(legacy)", doc)
    except (OSError, ValueError):
        pass
    return out


def _claim_owner(claim: dict) -> str | None:
    if claim.get("host"):
        return claim["host"]
    return HOST if _legacy_writer() else None


def _host_dead(host: str | None, hbs: dict[str, dict]) -> bool:
    doc = hbs.get(host) if host else None
    return doc is not None and time.time() - float(doc.get("time", 0)) > HOST_STALE_S


def step(cs: list[dict], first: bool = False) -> dict:
    """One scheduling pass; returns {pci: job name} of busy cards."""
    live = running_containers()
    hbs = heartbeats()
    busy: dict[str, str] = {}
    pending = []
    for job in jobs():
        if (job / "result.json").exists():
            continue
        claimed = (job / "claim").exists()
        if not claimed:
            pending.append(job)
            continue
        try:
            owner = _claim_owner(json.loads((job / "claim").read_text()))
        except (OSError, ValueError):
            continue                     # being written (or just released) by another worker
        if owner != HOST:
            if _host_dead(owner, hbs) and time.time() - (job / "claim").stat().st_mtime > HOST_STALE_S:
                (job / "claim").unlink(missing_ok=True)
                log(f"requeue {job.name} (claimed by {owner}, whose worker is gone)")
                pending.append(job)
            continue
        name = container_name(job)
        if (job / "exit_code").exists() and name not in live:
            finish(job)
        elif name in live:
            if (job / "cancel").exists():
                _docker(["stop", "-t", "10", name])
                log(f"cancel {job.name}")
            for pci in json.loads((job / "claim").read_text())["card"].split("+"):
                busy[pci] = job.name
        elif first or time.time() - (job / "claim").stat().st_mtime > 120:
            (job / "claim").unlink(missing_ok=True)      # crashed before/without exit code
            log(f"requeue {job.name} (claimed, but no container and no exit code)")
            pending.append(job)
    for job in pending:
        if (job / "cancel").exists():
            _write_result(job, dict(k=None, k_sd=None, exit=-2, card=None, rates={}))
            continue
        free = [c for c in cs if c["pci"] not in busy]
        want = _cards_wanted(job, len(cs))
        if len(free) < want:
            break                  # strict order, or one-card jobs would starve a two-card one
        use = free[:want]
        if not _claim(job, use):
            continue               # another host got it first: its claim, not ours to remove
        if start(job, use):
            busy.update({c["pci"]: job.name for c in use})
            log(f"start {job.parent.parent.name}/{job.name} on {_names(use)}")
        else:
            (job / "claim").unlink(missing_ok=True)
    return busy


def _write_hb(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + f".{HOST}.tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def heartbeat(cs: list[dict], busy: dict) -> None:
    text = json.dumps({"time": time.time(), "pid": os.getpid(), "image": IMAGE, "cards": len(cs),
                       "busy": busy, "card_list": [c["pci"] for c in cs], "host": HOST})
    if _legacy_writer():
        HEARTBEAT.parent.mkdir(exist_ok=True)
        _write_hb(HEARTBEAT, text)
        if not HEARTBEAT_DIR.exists():
            HEARTBEAT_DIR.mkdir()
            os.chmod(HEARTBEAT_DIR, 0o1777)   # other hosts' workers run as other users
    _write_hb(HEARTBEAT_DIR / f"{HOST}.json", text)


def run(interval: float) -> None:
    cs = cards()
    if not cs:
        sys.exit("no Intel xe GPUs with a render node")
    log(f"gpuq on {HOST}: {len(cs)} cards ({', '.join(c['pci'] + ' node ' + str(c['node']) for c in cs)}), image {IMAGE}")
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
    hbs = heartbeats()
    if not hbs:
        print("no worker heartbeat")
    for host, hb in hbs.items():
        try:
            age = time.time() - hb["time"]
            print(f"{host}: worker pid {hb['pid']}, heartbeat {age:.0f} s ago, image {hb['image']}")
            for c in hb["card_list"]:
                print(f"  {c}: {hb['busy'].get(c, 'idle')}")
        except (KeyError, TypeError):
            print(f"{host}: unreadable heartbeat")
    for job in jobs():
        state = "done" if (job / "result.json").exists() else "pending"
        if state != "done" and (job / "claim").exists():
            try:
                state = "running@" + (json.loads((job / "claim").read_text()).get("host") or "?")
            except (OSError, ValueError):
                state = "running"
        print(f"  {state:16s} {job.parent.parent.name}/{job.name}")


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
