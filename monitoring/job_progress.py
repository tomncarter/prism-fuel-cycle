"""
Status, progress and estimated time left of every jobq job (standard library only; read-only).

Used by prism_exporter.py --cluster.  Work is counted in units that take about the same time:

loading_check   depletion solves: 2 per step + 1, from the starts logged in the run's seeds.jsonl.
                Time per solve = median of this job's last solves (the cold first one left out), so
                it follows how many jobs share the cards.
cycle_runner    depletion steps over all cycles left.  Time per step = median of the run's last
                finished cycles (timing.json wall time / steps, so searches and stuck-rod checks are
                included), else of this job so far, else of other runs with the same profile.
anything else   the median duration of finished jobs running the same module or script.

A job that hasn't timed itself yet uses finished jobs of the same kind; with none, it has no estimate
(never a made-up one).  `basis` says which was used.  cycle_runner estimates run to the last requested
cycle; without --no-stop a run can stop earlier at equilibrium.

Queued jobs: `simulate` places them as jobq.tick does (list order, NODE_UNITS per NUMA node, the
fullest node first, dependencies, --node/--host) as the running jobs finish.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from datetime import datetime
from pathlib import Path

NODE_UNITS = 2            # jobq.NODE_UNITS: a GPU-backed job takes 1, any other 2
HOST_STALE_S = 300        # jobq.HOST_STALE_S
LAST_SOLVES = 6
HISTORY_JOBS = 8


def _json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def ts(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except ValueError:
        return None


def opt(argv: list[str], name: str) -> str | None:
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def kind(job: dict) -> str:
    """Module or script a job runs: "loading_check", "cycle_runner", "gpu_batch_search"..."""
    argv = job.get("argv") or []
    mod = opt(argv, "-m")
    if mod:
        return mod.rsplit(".", 1)[-1]
    return next((Path(a).stem for a in argv if a.endswith(".py")), "other")


def n_steps(length: float, max_step: float = 60.0) -> int:
    """Number of depletion steps of a cycle (cycle_runner's default rule: 5 d, 25 d, then <= max_step)."""
    return 1 if length <= 30.0 else 2 + math.ceil((length - 30.0) / max_step)


class Progress:
    """Reads the queue's jobs against runs/; `now` is a parameter so finished jobs can be replayed."""

    def __init__(self, root: Path):
        self.root, self.runs = root, root / "runs"
        self._dirs: dict[int, tuple[float, Path | None]] = {}
        self._history: tuple[float, dict] = (0.0, {})

    # -------------------------------------------------------------- run directories
    def _loadout(self, job: dict) -> dict:
        f = next((a for a in job.get("argv") or [] if a.endswith(".json")), None)
        return (_json(self.root / f) if f else None) or {}

    def run_dir(self, job: dict) -> Path | None:
        """The run directory a job writes to, found by its recorded command for cycle runs."""
        argv, k = job.get("argv") or [], kind(job)
        if k == "loading_check":
            out = opt(argv, "--out")
            f = next((a for a in argv if a.endswith(".json")), None)
            if not out and not f:
                return None
            return self.runs / (Path(out).name if out else f"loading_check__{Path(f).stem}__"
                                f"{opt(argv, '--backend') or 'gpu'}{'__pins' if '--pins' in argv else ''}")
        if k != "cycle_runner":
            return None
        hit = self._dirs.get(job["id"])
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        found = []                    # jobq's predicted run_dir lacks __gpudep etc., so match argv first
        for f in self.runs.glob("*/run_config.json"):
            if (_json(f) or {}).get("argv") == argv[3:]:
                found.append((f.stat().st_mtime, f.parent))
        named = opt(argv, "--run-dir") or job.get("run_dir")
        run = max(found)[1] if found else self.runs / Path(named).name if named else None
        self._dirs[job["id"]] = (time.time(), run)
        return run

    # -------------------------------------------------------------- work in a job
    def _check_solves(self, job: dict) -> int | None:
        """Depletion solves of a loading_check: 2 per step (predictor, corrector) + the last one."""
        argv = job["argv"]
        try:
            days = [float(opt(argv, "--days") or self._loadout(job).get("cycle_length_days", 365.0))]
            days += [float(x) for x in (opt(argv, "--lengths") or "").split(",") if x.strip()]
        except ValueError:
            return None
        return 2 * n_steps(max(days)) + 1

    def _cycle_steps(self, job: dict) -> int | None:
        """Depletion steps a queued cycle_runner job will do."""
        argv, doc = job["argv"], self._loadout(job)
        fc = doc.get("fuel_cycle", {})
        try:
            cycles = int(opt(argv, "--cycles") or 20)
            step = float(opt(argv, "--max-step-days") or 60.0)
            n = n_steps(float(opt(argv, "--cycle-days") or doc.get("cycle_length_days", 365.0)), step)
            first = opt(argv, "--first-cycle-days") or fc.get("first_cycle_days")
            run = self.run_dir(job)
            fresh = not (run and (run / "cycle_state.json").exists())
            n0 = n_steps(float(first), step) if first and fresh else n
        except (TypeError, ValueError):
            return None
        return n0 + (cycles - 1) * n if cycles > 0 else None

    # -------------------------------------------------------------- history
    def history(self, jobs: list[dict]) -> dict:
        """{kind: seconds per unit or per job} from the newest finished jobs and cycles (cached 5 min)."""
        if time.time() - self._history[0] < 300:
            return self._history[1]
        per: dict[str, list[float]] = {}
        for j in sorted(jobs, key=lambda j: j.get("ended_at") or "", reverse=True):
            a, b = ts(j.get("started_at")), ts(j.get("ended_at"))
            if j["state"] != "done" or not a or not b:
                continue
            k, sec = kind(j), b - a
            if k in ("cycle_runner", "other"):
                continue              # cycles are timed below; one-off commands say nothing about each other
            if k == "loading_check":
                n = self._check_solves(j)
                if not n or opt(j["argv"], "--backend") == "cpu":
                    continue
                sec /= n
            per.setdefault(k, []).append(sec)
        cyc: dict[str, list[tuple[float, float]]] = {}
        for f in self.runs.glob("*/cycle_*/timing.json"):
            t = _json(f) or {}
            if t.get("wall_s") and t.get("n_steps") and not t.get("resumed"):
                key = f"cycle_runner/{t.get('profile')}/{t.get('depletion_backend')}"
                cyc.setdefault(key, []).append((f.stat().st_mtime, t["wall_s"] / t["n_steps"]))
        out = {k: statistics.median(v[:HISTORY_JOBS]) for k, v in per.items()}
        out.update({k: statistics.median([x for _, x in sorted(v)[-HISTORY_JOBS:]]) for k, v in cyc.items()})
        self._history = (time.time(), out)
        return out

    def _cycle_history(self, job: dict, hist: dict) -> float | None:
        dep = opt(job["argv"], "--depletion-backend") or \
            self._loadout(job).get("fuel_cycle", {}).get("depletion_backend") or "cpu"
        return hist.get(f"cycle_runner/{opt(job['argv'], '--profile') or 'standard'}/{dep}")

    # -------------------------------------------------------------- estimates
    def full_duration(self, job: dict, hist: dict) -> tuple[float | None, str]:
        """(seconds a job takes from its start, basis) before it has timed itself."""
        k = kind(job)
        if k == "loading_check":
            n = self._check_solves(job)
            per = hist.get(k) if opt(job["argv"], "--backend") != "cpu" else None
        elif k == "cycle_runner":
            n, per = self._cycle_steps(job), self._cycle_history(job, hist)
        else:
            n, per = 1, hist.get(k)
        return (n * per, "similar jobs") if n and per else (None, "no estimate")

    def running(self, job: dict, hist: dict, now: float) -> dict:
        """{phase, done, total, unit, left, basis} of a running job."""
        start = ts(job.get("started_at")) or now
        k = kind(job)
        r = None
        if job.get("backend", "local") != "local":
            pass                      # a cloud job's run directory is only copied home at the end
        elif k == "loading_check":
            r = self._running_check(job, hist, start, now)
        elif k == "cycle_runner":
            r = self._running_cycles(job, hist, start, now)
        if r is None:
            total, basis = self.full_duration(job, hist)
            r = dict(phase="running", done=None, total=None, unit=None, basis=basis,
                     left=total - (now - start) if total else None)
        if r["left"] is not None and r["left"] <= 0:       # past its estimate: say so, don't show 0
            r.update(left=None, basis="longer than " + ("estimated" if r["done"] is not None else "similar jobs"))
        return r

    def _running_check(self, job: dict, hist: dict, start: float, now: float) -> dict | None:
        run, total = self.run_dir(job), self._check_solves(job)
        if run is None or not total:
            return None
        all_solves, phase = [], "starting"
        try:
            lines = (run / "seeds.jsonl").read_text().splitlines()
        except OSError:
            return None
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = ts(d.get("time"))
            if t is None or t > now:
                continue
            if t >= start - 1:
                phase = {"search": "bank worth", "stuck_rod": "stuck rod"}.get(d.get("kind"), d.get("kind"))
            if d.get("kind") == "depletion":
                all_solves.append(t)
        solves = [t for t in all_solves if t >= start - 1]
        # a resumed check continues after its last complete step; count what was on disk before it
        before = 0
        for f in run.glob("cycle_000/openmc_simulation_n*.h5"):
            try:
                before += f.stat().st_mtime < start
            except OSError:
                pass
        done = min(max(2 * before - 1, 0) + max(len(solves) - 1, 0), total)
        gaps = [b - a for a, b in zip(solves, solves[1:])]
        gaps = (gaps[1:] or gaps)[-LAST_SOLVES:]
        per = statistics.median(gaps) if len(gaps) >= 2 else hist.get("loading_check") or \
            (gaps[0] if gaps else None)
        if per is None:
            return dict(phase=phase, done=done, total=total, unit="solves", left=None, basis="no estimate")
        partial = min(now - solves[-1], per) if solves else 0.0
        return dict(phase=phase, done=done, total=total, unit="solves", left=(total - done) * per - partial,
                    basis="this job's solves" if len(gaps) >= 2 else "similar jobs")

    def _running_cycles(self, job: dict, hist: dict, start: float, now: float) -> dict | None:
        run = self.run_dir(job)
        cfg = _json(run / "run_config.json") if run else None
        if not cfg or not cfg.get("target_cycles") or not cfg.get("timesteps_days"):
            return None
        state = _json(run / "cycle_state.json") or {}
        cur, target = state.get("current_cycle", 0), cfg["target_cycles"]
        n = len(cfg["timesteps_days"])
        n0 = len(cfg.get("first_cycle_timesteps_days") or cfg["timesteps_days"])
        steps = [n0 if c == 0 else n for c in range(max(target, cur + 1))]
        cdir = run / f"cycle_{cur:03d}"
        files, new = 0, 0
        for f in cdir.glob("openmc_simulation_n*.h5"):
            try:
                files, new = files + 1, new + (f.stat().st_mtime >= start)
            except OSError:
                pass
        in_cycle = min(max(files - 0.5, 0.0), steps[cur])       # n_i is written halfway through step i
        done, total = sum(steps[:cur]) + in_cycle, sum(steps[:target])

        per, basis = None, "no estimate"
        own = []
        for c in range(cur):
            t = _json(run / f"cycle_{c:03d}" / "timing.json") or {}
            if t.get("wall_s") and t.get("n_steps") and not t.get("resumed"):
                own.append(t["wall_s"] / t["n_steps"])
        if own:
            per, basis = statistics.median(own[-3:]), "this run's cycles"
        elif new >= 3:
            per, basis = (now - start) / (new - 0.5), "this job so far"
        elif self._cycle_history(job, hist):
            per, basis = self._cycle_history(job, hist), "similar jobs"
        phase = ("reload search" if (cdir / "reload_search").exists() else
                 "depletion" if files else "stuck rod" if (cdir / "stuck_rod").exists() else "starting")
        return dict(phase=f"cycle {cur + 1}/{target}, {phase}", done=done, total=total, unit="steps",
                    left=(total - done) * per if per else None, basis=basis)

    # -------------------------------------------------------------- queue
    def hosts(self, now: float) -> dict[str, list[int]]:
        out = {}
        for f in sorted((self.root / "queue" / "hosts").glob("*.json")):
            hb = _json(f) or {}
            if hb.get("host") and now - hb.get("time", 0) < HOST_STALE_S:
                out[hb["host"]] = hb.get("nodes", [])
        return out

    def rows(self, jobs: list[dict], now: float | None = None) -> list[dict]:
        """One dict per running, queued or held job, in the order they (should) finish waiting."""
        now = now or time.time()
        hist = self.history(jobs)
        paused = (self.root / "queue" / "PAUSED").exists()
        state = {j["id"]: j["state"] for j in jobs}
        live = [j for j in jobs if j["state"] in ("running", "queued", "held")]
        rows = []
        for j in live:
            r = dict(job=j, id=j["id"], state=j["state"], kind=kind(j), phase="", done=None, total=None, unit=None,
                     left=None, basis="", start_in=None, elapsed=None, duration=None, blocked=False)
            if j["state"] == "running":
                r["elapsed"] = now - (ts(j.get("started_at")) or now)
                r.update(self.running(j, hist, now))
            else:
                r["duration"], r["basis"] = self.full_duration(j, hist)
                bad = [d for d in j.get("after") or [] if state.get(d) != "done" and
                       state.get(d) not in ("queued", "held", "running")]
                wait = [d for d in j.get("after") or [] if state.get(d) in ("queued", "held", "running")]
                cloud = j.get("target", "local") == "cloud"
                r["phase"] = ("held" if j["state"] == "held" else
                              "blocked: " + ", ".join(f"#{d}" for d in bad) + " did not finish" if bad else
                              "queue paused" if paused else
                              "after " + ", ".join(f"#{d}" for d in wait) if wait else
                              j.get("note") or "waiting for a cloud VM" if cloud else "waiting for a free node")
                r["blocked"] = bool(j["state"] == "held" or bad or paused or cloud)
            rows.append(r)
        simulate(rows, self.hosts(now))
        rank = {"running": 0, "queued": 1, "held": 2}
        rows.sort(key=lambda r: (rank[r["state"]], r["start_in"] if r["start_in"] is not None else math.inf))
        return rows


def simulate(rows: list[dict], hosts: dict[str, list[int]]) -> None:
    """Fill `start_in` and `left` (seconds from now) of queued rows; unknown durations never free a node."""
    free = {(h, n): NODE_UNITS for h, nodes in hosts.items() for n in nodes}
    units = lambda r: 1 if r["job"].get("gpu") else NODE_UNITS  # noqa: E731
    ends: list[tuple[float, tuple, int]] = []      # (time, slot, units)
    end = {}                                       # job id -> finish time
    for r in rows:
        if r["state"] == "running":
            slot = (r["job"].get("host"), r["job"].get("node_used"))
            end[r["id"]] = r["left"] if r["left"] is not None else math.inf
            if slot in free:
                free[slot] -= units(r)
                ends.append((end[r["id"]], slot, units(r)))
    live = {r["id"] for r in rows}
    waiting = [r for r in rows if r["state"] == "queued" and not r["blocked"]]
    t = 0.0
    while waiting:
        for r in list(waiting):
            j = r["job"]
            if any(d in live and end.get(d, math.inf) > t for d in j.get("after") or []):
                continue
            want, host = str(j.get("node", "any")), j.get("host_want") or "any"
            fit = [s for s, u in free.items() if u >= units(r) and host in ("any", s[0]) and want in ("any", str(s[1]))]
            if not fit:
                continue
            slot = min(fit, key=lambda s: (free[s], s))
            free[slot] -= units(r)
            r["start_in"] = t
            fin = t + r["duration"] if r["duration"] else math.inf
            r["left"] = fin if fin < math.inf else None
            end[r["id"]] = fin
            ends.append((fin, slot, units(r)))
            waiting.remove(r)
        later = [e for e in ends if t < e[0] < math.inf]
        later_deps = [e for e in end.values() if t < e < math.inf]
        if not later and not later_deps:
            break
        t = min([e[0] for e in later] + later_deps)
        for e in [e for e in ends if e[0] <= t]:
            free[e[1]] += e[2]
            ends.remove(e)
