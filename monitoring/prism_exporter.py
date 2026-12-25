#!/usr/bin/env python3
"""
Prometheus exporter for the PRISM hosts (standard library only): Intel GPUs, transport
histories (particles per second) and, with --cluster, the job queues and campaign runs.

Runs on every host, in a container (monitoring/compose.*.yml) or on the host:

    python3 monitoring/prism_exporter.py [--port 9101] [--interval 5] [--cluster]

Containers  Memory (working set, peak), CPU and disk I/O per docker container from cgroup v2.
GPU   One series per xe card, read from sysfs/hwmon and DRM fdinfo with the status dashboard's
      code (busy, power, energy, clocks, temperatures, fan, throttle reasons, VRAM per container).
      As root with the host's PID namespace it sees every container's VRAM.
Histories
      Counts the histories OpenMC has finished from the batch lines of every transport log this
      host runs: GPU solves (runs/*/gpu_spool/<job>/openmc.log, owned by the host in the job's
      claim) and the CPU axial companions (runs/<run>/cycle_*/gpu_deplete/axial_n*/openmc.log,
      owned by the host of the jobq job whose argv matches the run's run_config.json).  A batch
      adds `particles` histories.  The totals are kept in monitoring/state/<host>.json, so the
      lifetime counter survives restarts.  rate(prism_histories_total[1m]) = particles per second.
      Spool jobs are deleted once read, so the batches finished in the last poll interval of a
      job can be missed (one interval in ~minutes).  Other CPU transports (CPU searches, CPU
      depletion) are not counted.
--cluster (one host only)
      jobq/gpuq queue sizes; every running, queued and held job with its phase, progress and
      estimated time left (job_progress.py), jobs that ended in the last 3 days, every GPU solve in
      the spool; and each active cycle run's cycle, step, rod bank,
      latest k and stuck-rod margins (cycle_state.json, rod_program.json, stuck_rod.json).
      /results (its own Prometheus job, once a minute): results and test verdicts of every run and
      loading check (run_results.py).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import job_progress  # noqa: E402
import run_results  # noqa: E402
import status_dashboard as sd  # noqa: E402  (stdlib only; GPU sysfs readers)

HOST = os.environ.get("PRISM_HOST") or socket.gethostname().split(".")[0]
RUNS = ROOT / "runs"
STATE_DIR = ROOT / "monitoring" / "state"
DOCKER_SOCK = "/var/run/docker.sock"
BATCH_RE = re.compile(r"^\s+(\d+)/\d+\s+[\d.]+", re.M)
RATE_RE = re.compile(r"Calculation Rate \((\w+)\)\s+=\s+([\d.eE+]+)")
ENDED_JOB_S = 3 * 86400       # finished jobs stay listed this long
ACTIVE_RUN_S = 6 * 3600       # a run is active if its gpu_spool or newest cycle changed this recently


# ------------------------------------------------------------------ helpers

def _json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Metrics:
    """Accumulates Prometheus text exposition, one HELP/TYPE header per metric name."""

    def __init__(self):
        self.lines: list[str] = []
        self.seen: set[str] = set()

    def add(self, name: str, value, labels: dict | None = None, help_: str = "", type_: str = "gauge"):
        if value is None:
            return
        if name not in self.seen:
            self.seen.add(name)
            self.lines.append(f"# HELP {name} {help_ or name}")
            self.lines.append(f"# TYPE {name} {type_}")
        lab = ",".join(f'{k}="{_esc(v)}"' for k, v in (labels or {}).items() if v is not None)
        self.lines.append(f"{name}{{{lab}}} {float(value):.10g}" if lab else f"{name} {float(value):.10g}")

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=5)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self._path)


def container_names() -> dict[str, str]:
    """Full container id -> name, from the docker socket (empty if it isn't mounted/readable)."""
    if not os.access(DOCKER_SOCK, os.R_OK | os.W_OK):
        return sd._gpu_container_names()
    try:
        c = _UnixHTTP(DOCKER_SOCK)
        c.request("GET", "/containers/json")
        doc = json.loads(c.getresponse().read())
        return {d["Id"]: d["Names"][0].lstrip("/") for d in doc}
    except (OSError, ValueError, KeyError, IndexError):
        return {}


# ------------------------------------------------------------------ containers

CGROUP = Path("/sys/fs/cgroup/system.slice")


def _kv(path: Path) -> dict[str, int]:
    out = {}
    try:
        for line in path.read_text().splitlines():
            k, _, v = line.partition(" ")
            if v.strip().isdigit():
                out[k] = int(v)
    except OSError:
        pass
    return out


def container_metrics(m: Metrics, names: dict[str, str]) -> None:
    """Memory (working set and peak), CPU and disk I/O per docker container, from its cgroup v2 files
    (needs the host's cgroup namespace; cAdvisor 0.52 can't read Docker 29's containerd image store)."""
    for cid, name in names.items():
        cg = CGROUP / f"docker-{cid}.scope"
        if not cg.exists():
            continue
        lab = dict(host=HOST, name=name)
        try:
            cur = int((cg / "memory.current").read_text())
            peak = int((cg / "memory.peak").read_text())
        except (OSError, ValueError):
            continue
        stat = _kv(cg / "memory.stat")
        m.add("prism_container_memory_bytes", max(0, cur - stat.get("inactive_file", 0)), lab,
              "Container memory working set (current - inactive file cache)")
        m.add("prism_container_memory_rss_bytes", stat.get("anon"), lab, "Container anonymous memory")
        m.add("prism_container_memory_peak_bytes", peak, lab, "Container memory high-water mark (cgroup memory.peak)")
        cpu = _kv(cg / "cpu.stat")
        if "usage_usec" in cpu:
            m.add("prism_container_cpu_seconds_total", cpu["usage_usec"] / 1e6, lab, "Container CPU time", "counter")
        rd = wr = 0
        try:   # one line per device; dm devices repeat their disk's bytes, so take the largest
            for line in (cg / "io.stat").read_text().splitlines():
                f = dict(x.split("=") for x in line.split()[1:] if "=" in x)
                rd, wr = max(rd, int(f.get("rbytes", 0))), max(wr, int(f.get("wbytes", 0)))
        except (OSError, ValueError):
            pass
        m.add("prism_container_read_bytes_total", rd, lab, "Container disk reads", "counter")
        m.add("prism_container_written_bytes_total", wr, lab, "Container disk writes", "counter")


# ------------------------------------------------------------------ histories

class HistoryCounter:
    """Lifetime histories per (backend, kind) on this host, from OpenMC batch lines."""

    def __init__(self, host: str, state_dir: Path):
        self.host = host
        self.path = state_dir / f"{host}.json"
        doc = _json(self.path) or {}
        self.totals: dict[str, float] = doc.get("totals", {})           # "gpu/solve" -> histories
        self.transports: dict[str, int] = doc.get("transports", {})     # finished transports
        self.logs: dict[str, dict] = doc.get("logs", {})                # path -> {batches, particles, key, off}
        self.running: list[dict] = []
        self.last_rate: dict[str, dict] = doc.get("last_rate", {})      # card -> OpenMC's own rates
        self.phases: dict[str, float] = doc.get("phases", {})           # "gpu/solve/active" -> histories
        self.cpu_rate: dict[str, dict] = doc.get("cpu_rate", {})        # run -> OpenMC's rates, last CPU transport
        self._owner_cache: dict[str, tuple[float, str | None]] = {}

    # -- ownership
    def _gpu_owner(self, job: Path) -> str | None:
        claim = _json(job / "claim")
        if not claim:
            return None
        return claim.get("host") or "compute2"   # claims before multi-host carry no host

    def _run_owner(self, run: Path, jobs: list[dict]) -> str | None:
        key = str(run)
        hit = self._owner_cache.get(key)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        cfg = _json(run / "run_config.json") or {}
        owner = None
        for j in jobs:
            if j.get("state") == "running" and j.get("argv", [])[3:] == cfg.get("argv"):
                owner = j.get("host") or "compute2"
        self._owner_cache[key] = (time.time(), owner)
        return owner

    @staticmethod
    def _settings(log: Path) -> tuple[int, int] | None:
        """(particles per batch, inactive batches) of the transport writing `log`."""
        try:
            text = (log.parent / "settings.xml").read_text()
        except OSError:
            return None
        p = re.search(r"<particles>\s*(\d+)", text)
        i = re.search(r"<inactive>\s*(\d+)", text)
        return (int(p.group(1)), int(i.group(1)) if i else 0) if p else None

    def _count(self, key: str, st: dict, last: int) -> None:
        """Add batches st["batches"]+1 .. last, split at the last inactive batch."""
        first, n = st["batches"], st["particles"]
        self.totals[key] = self.totals.get(key, 0.0) + (last - first) * n
        cut = min(max(st["inactive"], first), last)
        for phase, batches in (("inactive", cut - first), ("active", last - cut)):
            if batches:
                k = f"{key}/{phase}"
                self.phases[k] = self.phases.get(k, 0.0) + batches * n
        st["batches"] = last

    # -- one poll
    def poll(self, active_runs: list[Path], jobs: list[dict]) -> None:
        found: dict[str, tuple[str, str | None]] = {}   # log -> (key, card)
        for run in active_runs:
            for job in (run / "gpu_spool").glob("*"):
                if (job / "openmc.log").exists() and self._gpu_owner(job) == self.host:
                    card = (_json(job / "claim") or {}).get("card")
                    found[str(job / "openmc.log")] = ("gpu/solve", card)
            if self._run_owner(run, jobs) == self.host:
                cycles = sorted(run.glob("cycle_*"))
                for cdir in cycles[-2:]:
                    for log in cdir.glob("gpu_deplete/axial_n*/openmc.log"):
                        found[str(log)] = ("cpu/axial", None)
        running = []
        for path, (key, card) in found.items():
            log = Path(path)
            st = self.logs.get(path)
            if st is None:
                p = self._settings(log)
                if p is None:
                    continue
                st = self.logs[path] = dict(batches=0, particles=p[0], inactive=p[1], key=key, off=0, card=card,
                                            done=False)
            elif "inactive" not in st:               # state saved before the phase split
                st["inactive"] = (self._settings(log) or (0, 0))[1]
            try:
                with open(log, "rb") as f:
                    f.seek(st["off"])
                    chunk = f.read().decode(errors="replace")
            except OSError:
                continue
            cut = chunk.rfind("\n") + 1          # only whole lines
            text, st["off"] = chunk[:cut], st["off"] + len(chunk[:cut].encode())
            last = max((int(b) for b in BATCH_RE.findall(text)), default=st["batches"])
            if last > st["batches"]:
                self._count(key, st, last)
            rates = dict(RATE_RE.findall(text))
            run = log.parts[-4] if key == "gpu/solve" else log.parts[-5]
            if rates and not st["done"]:
                st["done"] = True
                self.transports[key] = self.transports.get(key, 0) + 1
                ok = {k: float(v) for k, v in rates.items() if float(v) > 0}   # 0 = no such batches
                if card:
                    self.last_rate[card] = ok
                elif key.startswith("cpu/"):
                    self.cpu_rate[run] = ok
            if not st["done"]:
                running.append(dict(key=key, card=card, run=run,
                                    batches=st["batches"], particles=st["particles"]))
        for gone in set(self.logs) - set(found):   # job dir deleted: finished
            st = self.logs.pop(gone)
            if not st["done"]:
                self.transports[st["key"]] = self.transports.get(st["key"], 0) + 1
        self.running = running
        names = {r.name for r in active_runs}
        self.cpu_rate = {r: v for r, v in self.cpu_rate.items() if r in names}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(totals=self.totals, transports=self.transports, logs=self.logs,
                                       last_rate=self.last_rate, phases=self.phases, cpu_rate=self.cpu_rate,
                                       time=time.time()), indent=1))
        os.replace(tmp, self.path)

    def emit(self, m: Metrics) -> None:
        for key, v in self.totals.items():
            backend, kind = key.split("/")
            m.add("prism_histories_total", v, dict(host=self.host, backend=backend, kind=kind),
                  "Neutron histories finished (lifetime); rate() = particles per second", "counter")
        for key, v in self.phases.items():
            backend, kind, phase = key.split("/")
            m.add("prism_histories_phase_total", v, dict(host=self.host, backend=backend, kind=kind, phase=phase),
                  "Neutron histories by batch phase (since 2026-12-24); rate() = particles per second", "counter")
        for key, v in self.transports.items():
            backend, kind = key.split("/")
            m.add("prism_transports_total", v, dict(host=self.host, backend=backend, kind=kind),
                  "Transport calculations finished", "counter")
        for r in self.running:
            backend, kind = r["key"].split("/")
            m.add("prism_transport_batches", r["batches"],
                  dict(host=self.host, backend=backend, kind=kind, card=r["card"], run=r["run"]),
                  "Batches done by each running transport")
        for card, rates in self.last_rate.items():
            for phase, v in rates.items():
                m.add("prism_gpu_openmc_rate_particles_per_second", v, dict(host=self.host, card=card, phase=phase),
                      "OpenMC's calculation rate in the last finished solve on the card")
        for run, rates in self.cpu_rate.items():
            for phase, v in rates.items():
                m.add("prism_cpu_openmc_rate_particles_per_second", v, dict(host=self.host, run=run, phase=phase),
                      "OpenMC's calculation rate in the run's last finished CPU transport")


# ------------------------------------------------------------------ GPUs

def gpu_metrics(m: Metrics, c0: dict, c1: dict, names: dict[str, str]) -> None:
    for g in sd.gpu_info(c0, c1):
        lab = dict(host=HOST, card=g["pci"], node=g["node"], name=g["name"])
        m.add("prism_gpu_busy_ratio", None if g["busy"] is None else g["busy"] / 100, lab, "Compute GT busy fraction")
        m.add("prism_gpu_power_watts", g["power"], lab, "Card power")
        m.add("prism_gpu_power_cap_watts", g["cap"], lab, "Card power limit")
        e = c1.get(g["pci"], {}).get("energy")
        m.add("prism_gpu_energy_joules_total", None if e is None else e / 1e6, lab, "Card energy", "counter")
        for sensor, t in g["temps"].items():
            m.add("prism_gpu_temperature_celsius", t, {**lab, "sensor": sensor}, "Package/VRAM temperature")
        m.add("prism_gpu_fan_rpm", g["fan"], lab, "Fan speed")
        m.add("prism_gpu_frequency_mhz", g["freq"], lab, "Actual GT clock")
        m.add("prism_gpu_frequency_max_mhz", g["freq_max"], lab, "Maximum GT clock")
        m.add("prism_gpu_throttled", 1 if g["throttle"] else 0, lab, "1 while any throttle reason is set")
        for reason in g["throttle"]:
            m.add("prism_gpu_throttle_reason", 1, {**lab, "reason": reason}, "Active throttle reasons")
        m.add("prism_gpu_vram_used_bytes", g["vram_used_gib"] * 2**30, lab, "VRAM held by processes")
        if g["vram_gib"]:
            m.add("prism_gpu_vram_total_bytes", g["vram_gib"] * 2**30, lab, "VRAM size")
        for p in g["procs"]:
            cname = names.get(p.get("container_id") or "", p.get("comm"))
            m.add("prism_gpu_process_vram_bytes", p["vram_kib"] * 1024,
                  {**lab, "container": cname, "pid": p["pid"]}, "VRAM per process/container")


# ------------------------------------------------------------------ cluster

def active_runs() -> list[Path]:
    now, out = time.time(), []
    for run in RUNS.iterdir() if RUNS.exists() else []:
        try:
            marks = [run / "gpu_spool", run / "cycle_state.json", run / "run_config.json"]
            t = max((p.stat().st_mtime for p in marks if p.exists()), default=0)
            if now - t < ACTIVE_RUN_S:
                out.append(run)
        except OSError:
            continue
    return out


def queue_jobs() -> list[dict]:
    return (_json(ROOT / "queue" / "queue.json") or {}).get("jobs", [])


_PROGRESS = job_progress.Progress(ROOT)


def job_metrics(m: Metrics, jobs: list[dict]) -> None:
    """The queue, one job per id: labels in prism_jobq_job_info, numbers in series keyed by id only."""
    now = time.time()
    rows = _PROGRESS.rows(jobs, now)
    for pos, r in enumerate(rows, 1):
        j, lab = r["job"], dict(id=r["id"])
        running = r["state"] == "running"
        want = "/".join(str(x) for x in (j.get("host_want") or "any", j.get("node", "any")))
        where = f"{j.get('host') or 'compute2'}:{j.get('node_used')}" if running else \
            "any" if want == "any/any" else want.replace("/", ":")
        m.add("prism_jobq_job_info", 1, dict(id=r["id"], name=j["name"], state=r["state"], kind=r["kind"], where=where,
                                             backend="GPU" if j.get("gpu") else "CPU", status=r["phase"], basis=r["basis"]),
              "Running, queued and held jobq jobs")
        m.add("prism_jobq_job_position", pos, lab, "Order: running first, then by expected start")
        m.add("prism_jobq_job_elapsed_seconds", r["elapsed"], lab, "Time since a running job started")
        m.add("prism_jobq_job_start_in_seconds", r["start_in"], lab, "Expected wait before a queued job starts")
        m.add("prism_jobq_job_left_seconds", r["left"], lab, "Estimated time until the job finishes (wait included)")
        if r["left"] is not None:
            m.add("prism_jobq_job_finish_timestamp_seconds", now + r["left"], lab, "Estimated finish time")
        if running and r["total"]:
            m.add("prism_jobq_job_progress_ratio", r["done"] / r["total"], lab, "Fraction of the job's work done")
            m.add("prism_jobq_job_work_done", r["done"], {**lab, "unit": r["unit"]}, "Solves or depletion steps done")
            m.add("prism_jobq_job_work_total", r["total"], {**lab, "unit": r["unit"]}, "Solves or depletion steps in the job")
    live = [r for r in rows if r["state"] != "held"]
    known = [r["left"] for r in live if r["left"] is not None]
    m.add("prism_jobq_jobs_without_estimate", len(live) - len(known), None, "Running or queued jobs with no time estimate")
    if len(known) == len(live):       # otherwise the end of the queue isn't known
        m.add("prism_jobq_queue_left_seconds", max(known, default=0), None, "Estimated time until the queue is empty")
    for j in jobs:
        end, start = job_progress.ts(j.get("ended_at")), job_progress.ts(j.get("started_at"))
        if j["state"] in ("done", "failed", "cancelled") and end and now - end < ENDED_JOB_S:
            m.add("prism_jobq_job_ended_timestamp_seconds", end,
                  dict(id=j["id"], name=j["name"], state=j["state"], where=f"{j['host']}:{j.get('node_used')}"
                       if j.get("host") else "", exit_code=j.get("exit_code")), "End time of recently finished jobs")
            m.add("prism_jobq_job_duration_seconds", end - start if start else None, dict(id=j["id"]),
                  "Run time of recently finished jobs")


def _solve_progress(d: Path) -> float | None:
    """Fraction of a GPU solve's batches done, from the end of its log."""
    try:
        total = int(re.search(r"<batches>\s*(\d+)", (d / "settings.xml").read_text()).group(1))
        with open(d / "openmc.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            done = [int(b) for b in BATCH_RE.findall(f.read().decode(errors="replace"))]
    except (OSError, AttributeError):
        return None
    return min(done[-1] / total, 1.0) if done and total else 0.0


def solve_metrics(m: Metrics, d: Path, claim: dict | None) -> None:
    job = _json(d / "job.json") or {}
    now, lab = time.time(), dict(solve=d.name)
    m.add("prism_gpuq_solve_info", 1, dict(solve=d.name, run=d.parts[-3], state="running" if claim else "waiting",
                                           where=f"{claim.get('host') or 'compute2'} {claim.get('card', '')}" if claim else ""),
          "GPU solves in the spool")
    if job.get("created"):
        m.add("prism_gpuq_solve_wait_seconds", max((claim or {}).get("time", now) - job["created"], 0), lab,
              "Time a GPU solve waited (so far) for a card")
    if claim:
        m.add("prism_gpuq_solve_elapsed_seconds", now - claim.get("time", now), lab, "Time a GPU solve has been on its card")
        m.add("prism_gpuq_solve_progress_ratio", _solve_progress(d), lab, "Fraction of a GPU solve's batches done")


def cluster_metrics(m: Metrics, runs: list[Path], jobs: list[dict]) -> None:
    counts: dict[str, int] = {}
    for j in jobs:
        counts[j["state"]] = counts.get(j["state"], 0) + 1
        if j["state"] == "running":
            m.add("prism_jobq_job_running", 1, dict(id=j["id"], name=j["name"], host=j.get("host") or "compute2",
                                                    node=j.get("node_used"), gpu=str(bool(j.get("gpu"))).lower()),
                  "Running jobq jobs")
    for state in ("queued", "held", "running", "done", "failed", "cancelled"):
        m.add("prism_jobq_jobs", counts.get(state, 0), dict(state=state), "jobq jobs by state")
    try:
        job_metrics(m, jobs)
    except Exception as e:            # an odd job must not take the queue counts down
        print(f"jobs: {e!r}", flush=True)
    pending = running = 0
    per_host: dict[str, int] = {}
    for job in RUNS.glob("*/gpu_spool/*/job.json"):
        d = job.parent
        if (d / "result.json").exists():
            continue
        claim = _json(d / "claim")
        solve_metrics(m, d, claim)
        if claim:
            running += 1
            h = claim.get("host") or "compute2"
            per_host[h] = per_host.get(h, 0) + 1
        else:
            pending += 1
    m.add("prism_gpuq_pending", pending, None, "GPU solves waiting for a card")
    m.add("prism_gpuq_running", running, None, "GPU solves running")
    for h, n in per_host.items():
        m.add("prism_gpuq_running_host", n, dict(host=h), "GPU solves running per host")
    for f in (ROOT / "queue" / "gpuq").glob("*.json"):
        hb = _json(f) or {}
        m.add("prism_gpuq_heartbeat_age_seconds", time.time() - hb.get("time", 0), dict(host=f.stem),
              "Seconds since the gpuq worker's heartbeat")
    for f in (ROOT / "queue" / "hosts").glob("*.json"):
        hb = _json(f) or {}
        m.add("prism_jobq_heartbeat_age_seconds", time.time() - hb.get("time", 0), dict(host=f.stem),
              "Seconds since the jobq scheduler's heartbeat")
    for run in runs:
        run_metrics(m, run)


def run_metrics(m: Metrics, run: Path) -> None:
    cfg = _json(run / "run_config.json")
    if not cfg:
        return
    state = _json(run / "cycle_state.json") or {}
    lab = dict(run=run.name, loadout=Path(cfg.get("loadout", "")).stem)
    cur = state.get("current_cycle", 0)
    cdir = run / f"cycle_{cur:03d}"
    steps = cfg.get("first_cycle_timesteps_days") if cur == 0 and cfg.get("first_cycle_timesteps_days") \
        else cfg.get("timesteps_days")
    m.add("prism_run_cycle", cur, lab, "Current cycle")
    m.add("prism_run_target_cycles", cfg.get("target_cycles"), lab, "Cycles the run was asked for")
    m.add("prism_run_cycle_transports", len(list(cdir.glob("openmc_simulation_n*.h5"))), lab,
          "Depletion transports written this cycle")
    if steps:
        m.add("prism_run_cycle_transports_needed", len(steps) + 1, lab, "Depletion transports per cycle")
    rp = _json(cdir / "rod_program.json")
    if rp and rp.get("steps"):
        s = rp["steps"][-1]
        m.add("prism_run_bank_insertion", s.get("insertion"), lab, "Control bank insertion (fraction)")
        m.add("prism_run_search_keff", s.get("k_search"), lab, "Latest rod-search k")
        m.add("prism_run_step_keff", s.get("k"), lab, "Latest depletion-step k (pin model)")
    sr = _json(cdir / "stuck_rod.json")
    if sr:
        m.add("prism_run_stuck_rod_margin_pcm", sr.get("margin_pcm"), lab, "T3.6 shutdown margin, fresh absorber")
        m.add("prism_run_stuck_rod_margin_eol_pcm", sr.get("margin_eol_pcm"), lab, "T3.6 margin after EOL allowance")
    recs = state.get("cycle_records", [])
    if recs:
        r = recs[-1]
        for k in ("boec_keff", "eoec_keff", "conversion_ratio", "reload_scale", "tru_mass_kg", "cycle_days"):
            if isinstance(r.get(k), (int, float)):
                m.add(f"prism_run_last_{k}", r[k], lab, f"Last finished cycle's {k}")
        tj = _json(run / f"cycle_{r['cycle']:03d}" / "timing.json") or {}
        for phase, v in (tj.get("phases") or {}).items():
            sec = v.get("seconds") if isinstance(v, dict) else v
            if isinstance(sec, (int, float)):
                m.add("prism_run_last_cycle_phase_seconds", sec, {**lab, "phase": phase},
                      "Wall time per phase in the last finished cycle")
        m.add("prism_run_last_cycle_wall_seconds", tj.get("wall_s"), lab, "Wall time of the last finished cycle")


# ------------------------------------------------------------------ server

class Exporter:
    def __init__(self, interval: float, cluster: bool):
        self.interval, self.cluster = interval, cluster
        self.hist = HistoryCounter(HOST, STATE_DIR)
        self.text = "# starting\n"
        self.lock = threading.Lock()
        self.results = run_results.Results(ROOT, _PROGRESS)
        self.results_lock = threading.Lock()
        self.stop = threading.Event()

    def loop(self) -> None:
        c0 = sd._gpu_counters()
        last_save = time.time()
        while not self.stop.wait(self.interval):
            t0 = time.time()
            m = Metrics()
            c1 = sd._gpu_counters()
            names = container_names()
            try:
                gpu_metrics(m, c0, c1, names)
            except Exception as e:  # keep exporting the rest
                print(f"gpu: {e!r}", flush=True)
            try:
                container_metrics(m, names)
            except Exception as e:
                print(f"containers: {e!r}", flush=True)
            c0 = c1
            runs, jobs = active_runs(), queue_jobs()
            try:
                self.hist.poll(runs, jobs)
            except Exception as e:
                print(f"histories: {e!r}", flush=True)
            self.hist.emit(m)
            if self.cluster:
                try:
                    cluster_metrics(m, runs, jobs)
                except Exception as e:
                    print(f"cluster: {e!r}", flush=True)
            m.add("prism_exporter_scrape_seconds", time.time() - t0, dict(host=HOST), "Time to collect")
            with self.lock:
                self.text = m.text()
            if time.time() - last_save > 60:
                self.save()
                last_save = time.time()

    def results_text(self) -> str:
        m = Metrics()
        with self.results_lock:
            for name, value, labels, help_ in self.results.samples(queue_jobs()):
                m.add(name, value, labels, help_)
        return m.text()

    def save(self) -> None:
        try:
            self.hist.save()
        except OSError as e:
            print(f"save: {e!r}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=9101)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--cluster", action="store_true", help="also export queues and campaign runs")
    a = ap.parse_args([x for x in sys.argv[1:] if x])   # compose passes "" for no flags
    ex = Exporter(a.interval, a.cluster)

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/results" and ex.cluster:
                body = ex.results_text().encode()
            elif path == "/metrics":
                with ex.lock:
                    body = ex.text.encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer((a.bind, a.port), H)

    def shutdown(*_):
        ex.stop.set()
        ex.save()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    threading.Thread(target=ex.loop, daemon=True).start()
    print(f"prism_exporter on {HOST}: :{a.port}/metrics (cluster={a.cluster})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
