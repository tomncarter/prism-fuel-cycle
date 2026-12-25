"""
Results of every cycle run and loading check as Prometheus gauges (standard library only; read-only).

prism_exporter.py --cluster serves them at /results, which Prometheus scrapes once a minute: they
change once per cycle, and there are thousands of series.  The test verdicts come from
status_dashboard.tests, the only place they are defined (PRISM_Simulation_Testing_Requirements.md).

prism_run_info / _cycles_done / _cycles_target / _last_write_timestamp_seconds   one per run
prism_run_test{run,mission,test,status,detail}     0 fail, 1 pass, 2 pending, 3 not applicable
prism_run_record{run,cycle,field}                  numbers of each finished cycle (RECORD_FIELDS)
prism_check_*{check}, prism_check_length{check,days,field}, prism_check_k{check,day}   loading checks
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import job_progress
import status_dashboard as sd

CODES = {"fail": 0, "pass": 1, "pending": 2, "na": 3}
RECORD_FIELDS = ("boec_keff", "eoec_keff", "boec_keff_unc", "conversion_ratio", "tru_mass_kg", "external_tru_kg",
                 "enriched_u_kg", "reload_scale", "cycle_days", "stuck_rod_margin_pcm", "stuck_rod_margin_eol_pcm")
LENGTH_FIELDS = ("k_eoc", "swing_pcm", "k_boc_needed", "eoc_ok", "bank_can_hold", "stuck_rod_ok", "within_k_max")
CHECK_FIELDS = ("k_boc_out", "bank_worth_pcm", "max_days_at_limit", "stuck_rod_margin_pcm", "stuck_rod_margin_eol_pcm")

Sample = tuple[str, float, dict, str]      # name, value, labels, help


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def mission_of(run: str, missions: list[dict]) -> dict:
    """The mission a run belongs to, by the status dashboard's naming rule; {} if none."""
    for m in missions:
        stem = Path(m["loadout"]).stem
        if run.startswith((stem + "__", stem + "_rods__")):
            return m
    return {}


def variant(r: dict) -> str:
    d, cfg = r["detail"], r["cfg"]
    z = d.get("axial_zones", 1)
    out = ["pins" if d.get("pin_level") else "smeared", f"{z} zone" + ("s" if z > 1 else "")]
    prof = cfg.get("profile") or next((p for p in ("smoke", "quick", "cycle", "burnup", "production")
                                       if r["name"].endswith("__" + p)), "standard")
    out.append(prof)
    if cfg.get("shuffle", "in_place") != "in_place":
        out.append(f"{cfg['shuffle']} shuffle")
    if r.get("rod"):
        out.append("rods")
    return ", ".join(out)


def run_samples(run: Path, job: dict | None, missions: list[dict]) -> list[Sample]:
    r = sd.run_info(run, job)
    m = mission_of(run.name, missions)
    targets, mission = m.get("targets", {}), m.get("id", "other")
    lab = dict(run=run.name)
    out: list[Sample] = [
        ("prism_run_info", 1, {**lab, "mission": mission, "status": r["status"], "variant": variant(r)}, "Cycle runs"),
        ("prism_run_cycles_done", len(r["records"]), lab, "Finished cycles"),
        ("prism_run_last_write_timestamp_seconds", r["last_mtime"], lab, "Last write to the run directory")]
    if r["target_cycles"]:
        out.append(("prism_run_cycles_target", r["target_cycles"], lab, "Cycles asked for"))
    for test, status, detail in sd.tests(r, targets):
        out.append(("prism_run_test", CODES[status], {**lab, "mission": mission, "test": test, "status": status,
                                                      "detail": detail}, "0 fail, 1 pass, 2 pending, 3 not applicable"))
    burnup = {b["cycle"]: b for b in r["burnup"] or []}
    for rec in r["records"]:
        c = rec["cycle"]
        v = {k: rec.get(k) for k in RECORD_FIELDS}
        ins = rec.get("rod_insertion") or []
        if ins:
            v.update(bank_insertion_boc=ins[0], bank_insertion_eoc=ins[-1])
        eoc = sd._read_json(run / f"cycle_{c:03d}" / "eoc_margin.json") or {}
        v["eoc_bank_out_k"] = eoc.get("k_bank_out")
        v["k_target"] = r["rod"]["k_target"] if r.get("rod") else r["k_target"]
        v["cr_target"] = targets.get("cr")
        if c in burnup:
            v.update(burnup_avg=burnup[c]["avg_mwd_kg"], burnup_peak=burnup[c]["peak_mwd_kg"],
                     burnup_avg_target=targets.get("avg_burnup"))
        out += [("prism_run_record", float(x), {**lab, "cycle": c, "field": k}, "Per-cycle results")
                for k, x in v.items() if isinstance(x, (int, float))]
    return out


def check_samples(path: Path, running: bool) -> list[Sample]:
    doc = sd._read_json(path)
    if not doc:
        return []
    name = path.parent.name.removeprefix("loading_check__")
    lab, a = dict(check=name), doc.get("analysis") or {}
    state = "running" if running else "done" if a else "stopped"
    stuck = doc.get("stuck_rod") or {}
    a = {"stuck_rod_margin_pcm": stuck.get("margin_pcm"), "stuck_rod_margin_eol_pcm": stuck.get("margin_eol_pcm"), **a}
    out: list[Sample] = [
        ("prism_check_info", 1, {**lab, "state": state, "fuel": "pins" if doc.get("pins") else "smeared"}, "Loading checks"),
        ("prism_check_last_write_timestamp_seconds", _mtime(path), lab, "Last write of check.json")]
    out += [("prism_check_value", float(a[k]), {**lab, "field": k}, "Loading-check results")
            for k in CHECK_FIELDS if isinstance(a.get(k), (int, float))]
    for row in a.get("by_length", []):
        out += [("prism_check_length", float(row[k]), {**lab, "days": f"{row['days']:g}", "field": k},
                 "Loading-check results per cycle length") for k in LENGTH_FIELDS if isinstance(row.get(k), (int, float))]
    kt = doc.get("k_t") or {}
    out += [("prism_check_k", k, {**lab, "day": f"{d:.1f}"}, "Bank-out k over the first cycle")
            for d, k in zip(kt.get("days", []), kt.get("k", []))]
    return out


class Results:
    """Samples of all runs; a run is re-read only when its files or its job changed."""

    def __init__(self, root: Path, progress: job_progress.Progress):
        self.root, self.runs, self.progress = root, root / "runs", progress
        self._cache: dict[str, tuple[tuple, list[Sample]]] = {}

    def _cached(self, key: str, sig: tuple, make) -> list[Sample]:
        hit = self._cache.get(key)
        if not hit or hit[0] != sig:
            try:
                hit = (sig, make())
            except Exception as e:        # one odd run must not hide the others
                print(f"results {key}: {e!r}", flush=True)
                hit = (sig, [])
            self._cache[key] = hit
        return hit[1]

    def _running(self, jobs: list[dict]) -> dict[str, dict]:
        """{run directory name: job} from the queue (both hosts) and this host's hand-started containers."""
        out = {j["run_dir"]: j for j in sd.jobs() if j.get("run_dir")}
        for j in jobs:
            if j["state"] == "running":
                d = self.progress.run_dir(j)
                if d:
                    out[d.name] = dict(started=job_progress.ts(j.get("started_at")) or time.time())
        return out

    def samples(self, jobs: list[dict]) -> list[Sample]:
        mfile = self.root / "missions.json"
        missions = (sd._read_json(mfile) or {}).get("missions", [])
        busy = self._running(jobs)
        out: list[Sample] = []
        seen = set()
        for run in sorted({p.parent for pat in ("*/cycle_state.json", "*/run_config.json") for p in self.runs.glob(pat)}):
            job = busy.get(run.name)
            files = [run, mfile, *(run / f for f in ("cycle_state.json", "run_config.json", "burnup/burnup_summary.json")),
                     *sorted(run.glob("cycle_*"))]
            seen.add(run.name)
            out += self._cached(run.name, (bool(job), *map(_mtime, files)), lambda: run_samples(run, job, missions))
        for path in sorted(self.runs.glob("loading_check__*/check.json")):
            name = path.parent.name
            seen.add(name)
            out += self._cached(name, (name in busy, _mtime(path)), lambda: check_samples(path, name in busy))
        for gone in set(self._cache) - seen:
            del self._cache[gone]
        bk = sd._read_json(self.root / "logs" / "backup_status.json")      # written by backup_nas.sh
        if bk and job_progress.ts(bk.get("time")):
            out.append(("prism_backup_timestamp_seconds", job_progress.ts(bk["time"]), {}, "Last NAS backup"))
            out.append(("prism_backup_ok", float(bk.get("state") == "ok"), {}, "Whether the last NAS backup succeeded"))
        out.sort(key=lambda s: s[0])       # the text format wants each metric's samples together
        return out
