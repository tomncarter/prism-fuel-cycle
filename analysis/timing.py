"""Where the time goes in a run, and what a cycle would cost at other statistics.

Sources, best first:
  cycle_NNN/timing.json        written by cycle_runner since 2026-12-16: phases, every search
                               transport (kind, backend, warm, s) and, with rods, every step.
  openmc_simulation_n*.h5      each beginning-of-step solve's own `runtime` group (init, inactive,
                               active, total), particles and batches; the 0.13 fork's (GPU) too.
  depletion_results.h5         'depletion time' per step (the CRAM solves).
  file times                   cycle start (positions.json) and end (newest file) for older runs.

CECM does two transports per step (beginning-of-step + corrector) and one at EOC; only the
beginning-of-step ones are saved, so the corrector is taken as costing the same.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import h5py
import numpy as np
import pandas as pd

from analysis.runs import SIM_RE, config, cycle_dirs, run_path

# Power draw for the energy estimate (W), measured 2026-12-14 on this host (perf RAPL +
# card hwmon, t1 benchmark): a busy CPU socket, and a busy B60 with its host socket mostly idle.
POWER_W = {"cpu": 170.0, "gpu": 93.0 + 64.0}


def _runtime(path: Path) -> Optional[dict]:
    try:
        with h5py.File(path, "r") as h:
            rt = {k: float(v[()]) for k, v in h["runtime"].items()} if "runtime" in h else {}
            ver = tuple(int(x) for x in h.attrs.get("openmc_version", (0, 0, 0)))
            n_part = int(h["n_particles"][()])
            n_bat = int(h["n_batches"][()])
            n_inact = int(h["n_inactive"][()]) if "n_inactive" in h else None
            when = h.attrs.get("date_and_time", b"").decode()
    except (OSError, KeyError, ValueError, TypeError):     # being written, or an odd file
        return None
    return dict(backend="gpu" if ver[:2] == (0, 13) else "cpu", openmc=".".join(map(str, ver)),
                particles=n_part, batches=n_bat, inactive=n_inact, when=when,
                init_s=rt.get("total initialization", np.nan), inactive_s=rt.get("inactive batches", np.nan),
                active_s=rt.get("active batches", np.nan), simulation_s=rt.get("simulation", np.nan),
                total_s=rt.get("total", np.nan))


def solves(run) -> pd.DataFrame:
    """One row per saved transport: depletion solves (and their axial companions)."""
    rows = []
    name = run_path(run).name
    cfg = config(run)
    pins = bool(cfg.get("model_pin_level", "__pins" in name))
    zones = cfg.get("model_axial_zones", 5 if "__z5" in name else 1)
    dirs = cycle_dirs(run) or [run_path(run)]
    for d in dirs:
        cyc = int(d.name[-3:]) if d.name.startswith("cycle_") else None
        for p in d.glob("openmc_*_n*.h5"):
            m = SIM_RE.search(p.name)
            companion = p.name.startswith("openmc_axial_n")
            if not m and not companion:
                continue
            step = int(p.stem.rsplit("_n", 1)[1])
            r = _runtime(p)
            if r is None:
                continue
            if companion:
                r["backend"] = "cpu"
            rows.append(dict(run=name, cycle=cyc, step=step, role="axial" if companion else "depletion",
                             pins=pins, axial_zones=zones, **r))
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["active_histories"] = df["particles"] * (df["batches"] - df["inactive"])
    df["histories"] = df["particles"] * df["batches"]
    df["rate_per_s"] = df["histories"] / df["simulation_s"]
    df["warm"] = df["inactive"] < df.groupby(["run", "role"])["inactive"].transform("max")
    return df.sort_values(["cycle", "role", "step"]).reset_index(drop=True)


def cram_seconds(run) -> pd.DataFrame:
    rows = []
    for d in cycle_dirs(run):
        f = d / "depletion_results.h5"
        try:
            with h5py.File(f, "r") as h:
                t = h["depletion time"][()]
        except (OSError, KeyError):
            continue
        rows.append(dict(cycle=int(d.name[-3:]), cram_s=float(np.nansum(t))))
    return pd.DataFrame(rows, columns=["cycle", "cram_s"])


def _read_timing(d: Path) -> Optional[dict]:
    try:
        return json.loads((d / "timing.json").read_text())
    except (OSError, ValueError):
        return None


def cycle_breakdown(run) -> pd.DataFrame:
    """
    Wall time of each finished cycle split into phases (hours), long format:
    run, cycle, phase, hours, source ("timing.json" exact, "estimate" from statepoints + file times),
    suspect_gap (estimate much longer than its transports: the run was paused, resumed or queued).
    """
    name = run_path(run).name
    sv = solves(run)
    cram = cram_seconds(run).set_index("cycle")["cram_s"]
    rows = []
    for d in cycle_dirs(run):
        cyc = int(d.name[-3:])
        t = _read_timing(d)
        if t is not None:
            for ph, v in t.get("phases", {}).items():
                rows.append(dict(run=name, cycle=cyc, phase=ph, hours=v["seconds"] / 3600, source="timing.json",
                                 suspect_gap=False))
            other = t["wall_s"] - sum(v["seconds"] for v in t.get("phases", {}).values())
            rows.append(dict(run=name, cycle=cyc, phase="other", hours=max(other, 0) / 3600, source="timing.json",
                             suspect_gap=False))
            continue
        # estimate: finished cycles only (reload_search.json or the next cycle exists)
        dep = d / "depletion_results.h5"
        done = (d / "reload_search.json").exists() or (d.parent / f"cycle_{cyc + 1:03d}").exists()
        # cycle start: positions.json (since 2026-12-04), else the first exported model XML
        starts = [f for f in (d / "positions.json", d / "geometry.xml", d / "materials.xml", d / "settings.xml")
                  if f.exists()]
        if not done or not starts or not dep.exists():
            continue
        start = (starts[0] if starts[0].name == "positions.json" else min(starts, key=lambda f: f.stat().st_mtime)).stat().st_mtime
        dep_end = dep.stat().st_mtime
        nxt = d.parent / f"cycle_{cyc + 1:03d}" / "positions.json"
        rs = d / "reload_search.json"
        end = rs.stat().st_mtime if rs.exists() else (nxt.stat().st_mtime if nxt.exists() else dep_end)
        s = sv[(sv["cycle"] == cyc) & (sv["role"] == "depletion")].sort_values("step") if not sv.empty else sv
        if s.empty:
            continue
        tt = s["total_s"].to_numpy()
        transport = 2 * tt[:-1].sum() + tt[-1]        # CECM: BOS + corrector per step, EOC once
        cr = float(cram.get(cyc, 0.0))
        between = max(dep_end - start - transport - cr, 0.0)   # rod searches, I/O, restarts
        after = max(end - dep_end, 0.0)                         # EOC analysis, reload search, refuel
        gap = between + after > 3 * (transport + cr) + 2 * 3600  # paused / resumed / waiting on a queue
        for ph, sec in (("depletion transport", transport), ("depletion CRAM", cr),
                        ("between steps (searches, I/O)", between), ("after depletion (reload search)", after)):
            rows.append(dict(run=name, cycle=cyc, phase=ph, hours=sec / 3600, source="estimate",
                             suspect_gap=gap))
    return pd.DataFrame(rows, columns=["run", "cycle", "phase", "hours", "source", "suspect_gap"])


def cycle_wall(run, drop_gaps: bool = True) -> pd.DataFrame:
    b = cycle_breakdown(run)
    if drop_gaps and not b.empty:
        b = b[~b["suspect_gap"].astype(bool)]
    if b.empty:
        return b
    return b.groupby(["run", "cycle", "source"], as_index=False)["hours"].sum()


def searches(run) -> pd.DataFrame:
    """Every search transport recorded in timing.json (cycle_runner since 2026-12-16)."""
    rows = []
    for d in cycle_dirs(run):
        t = _read_timing(d)
        for s in (t or {}).get("searches", []):
            rows.append(dict(run=run_path(run).name, cycle=int(d.name[-3:]), **s))
    df = pd.DataFrame(rows)
    if not df.empty:
        df["backend_kind"] = df["backend"].str.split(":").str[0]
    return df


def throughput(runs) -> pd.DataFrame:
    """Median histories/s and per-solve setup time by run, role and backend."""
    df = pd.concat([solves(r) for r in runs], ignore_index=True)
    if df.empty:
        return df
    return (df.groupby(["run", "role", "backend", "pins", "axial_zones", "particles"], as_index=False)
              .agg(solves=("step", "size"), rate_per_s=("rate_per_s", "median"),
                   init_s=("init_s", "median"), total_s=("total_s", "median")))


def project_cycle(rate_per_s: float, init_s: float, particles: int, batches: int, n_steps: int,
                  search_s: float = 0.0, searches_per_step: float = 0.0, reload_searches: int = 3,
                  cram_s_per_step: float = 60.0, overhead_s: float = 600.0) -> dict:
    """
    Hours for one cycle at (particles x batches), from a measured rate and setup time:
    CECM transports = 2 n_steps + 1; rod searches per step and the reload search at
    search_s each; CRAM and a fixed overhead (build, export, refuel).
    """
    per_solve = init_s + particles * batches / rate_per_s
    n_solves = 2 * n_steps + 1
    parts = {"depletion transport": n_solves * per_solve,
             "depletion CRAM": 2 * n_steps * cram_s_per_step,
             "rod searches": n_steps * searches_per_step * search_s,
             "reload search": reload_searches * search_s,
             "other": overhead_s}
    return {k: v / 3600 for k, v in parts.items()}


def energy_kwh(hours: float, backend: str) -> float:
    return hours * POWER_W[backend] / 1000.0
