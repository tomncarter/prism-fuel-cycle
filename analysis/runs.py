"""Run discovery and the per-run data the notebooks plot.

A run is a directory under runs/:
  cycle run     cycle_state.json + cycle_NNN/ (fuel_cycle.cycle_runner)
  depletion     depletion_results.h5 at top level (build_prism_core --deplete)
  transport     statepoint.*.h5 only (k screens, searches, rod worth)
"""
from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Optional

import h5py
import numpy as np
import pandas as pd

from analysis import RUNS

CYCLE_RE = re.compile(r"cycle_(\d{3})$")
SIM_RE = re.compile(r"openmc_simulation_n(\d+)\.h5$")
ACTIVE_S = 15 * 60          # a run touched this recently counts as running


def run_path(run) -> Path:
    p = Path(run)
    return p if p.is_absolute() or p.exists() else RUNS / str(run)


def _json(p: Path) -> Optional[dict]:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def cycle_dirs(run) -> list[Path]:
    return sorted(d for d in run_path(run).iterdir() if d.is_dir() and CYCLE_RE.search(d.name))


def kind(run) -> str:
    d = run_path(run)
    if (d / "cycle_state.json").exists() or cycle_dirs(d):
        return "cycle"
    if (d / "depletion_results.h5").exists():
        return "depletion"
    if any(d.glob("statepoint.*.h5")) or any(d.glob("*/statepoint.*.h5")):
        return "transport"
    return "other"


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:          # renamed or removed by a running job between listing and stat
        return 0.0


def _last_mtime(d: Path) -> float:
    newest = _mtime(d)
    try:
        for p in d.iterdir():
            newest = max(newest, _mtime(p))
            if p.is_dir() and CYCLE_RE.search(p.name):
                newest = max(newest, max((_mtime(q) for q in p.iterdir()), default=0))
    except OSError:
        pass
    return newest


def config(run) -> dict:
    """run_config.json (cycle runs since 2026-12) merged with model_detail.json."""
    d = run_path(run)
    cfg = _json(d / "run_config.json") or {}
    cfg.update({f"model_{k}": v for k, v in (_json(d / "model_detail.json") or {}).items()})
    return cfg


def list_runs(kinds=("cycle", "depletion", "transport")) -> pd.DataFrame:
    """One row per run: kind, loadout, statistics, backends, model detail, progress."""
    rows = []
    now = time.time()
    for d in sorted(p for p in RUNS.iterdir() if p.is_dir() and not p.name.startswith(".")):
        k = kind(d)
        if k not in kinds:
            continue
        cfg = config(d)
        argv = cfg.get("argv", [])
        last = _last_mtime(d)
        done = len((_json(d / "cycle_state.json") or {}).get("cycle_records", [])) if k == "cycle" else None
        rows.append(dict(
            run=d.name, kind=k,
            loadout=Path(cfg.get("loadout", "")).stem or None,
            profile=cfg.get("profile") or _profile_from_name(d.name),
            depletion_backend=cfg.get("depletion_backend", "cpu" if k != "transport" else None),
            search_backend=cfg.get("search_backend"),
            pins=bool(cfg.get("model_pin_level", "__pins" in d.name)),
            axial_zones=cfg.get("model_axial_zones", 5 if "__z5" in d.name else 1),
            rods=bool(cfg.get("rod_program", "__rods" in d.name)),
            shuffle=cfg.get("shuffle") or _shuffle_from_name(d.name),
            cycles_done=done, cycles_target=cfg.get("target_cycles") or _cycles_arg(argv),
            started=cfg.get("started_at"),
            last_write=pd.Timestamp(last, unit="s", tz="UTC").tz_convert(None),
            active=(now - last) < ACTIVE_S,
        ))
    return pd.DataFrame(rows)


def _profile_from_name(name: str) -> Optional[str]:
    tail = name.split("__")[-1]
    return tail if tail in ("smoke", "quick", "cycle", "burnup", "standard", "production") else None


def _shuffle_from_name(name: str) -> Optional[str]:
    m = re.search(r"__sh-([a-z_]+)", name)
    return m.group(1) if m else None


def _cycles_arg(argv) -> Optional[int]:
    if "--cycles" in argv:
        try:
            return int(argv[argv.index("--cycles") + 1])
        except (IndexError, ValueError):
            return None
    return None


# ----------------------------------------------------------------- cycle runs

def cycle_records(run) -> pd.DataFrame:
    """cycle_state.json's per-cycle records (k, CR, TRU, feed, reload scale, rods)."""
    st = _json(run_path(run) / "cycle_state.json") or {}
    df = pd.DataFrame(st.get("cycle_records", []))
    if df.empty:
        return df
    df.insert(0, "run", run_path(run).name)
    df["rod_insertion_boc"] = df.get("rod_insertion", pd.Series([[]] * len(df))).map(
        lambda v: v[0] if isinstance(v, list) and v else np.nan)
    return df


def rod_steps(run) -> pd.DataFrame:
    """Per-step bank position and k (rod_program.json of every cycle)."""
    rows = []
    for c in cycle_dirs(run):
        doc = _json(c / "rod_program.json")
        for s in (doc or {}).get("steps", []):
            rows.append(dict(run=run_path(run).name, cycle=int(c.name[-3:]), **{
                k: s.get(k) for k in ("step", "days", "insertion", "k", "k_unc", "k_search", "status",
                                      "evaluations", "warm_starts")}))
    df = pd.DataFrame(rows)
    if not df.empty:
        df["t_days"] = df.groupby("cycle")["days"].cumsum() - df["days"]
    return df


# ----------------------------------------------------------- depletion results

def results_files(run) -> list[tuple[Optional[int], Path]]:
    d = run_path(run)
    if (d / "depletion_results.h5").exists():
        return [(None, d / "depletion_results.h5")]
    return [(int(c.name[-3:]), c / "depletion_results.h5") for c in cycle_dirs(d)
            if (c / "depletion_results.h5").exists()]


def step_keff(run) -> pd.DataFrame:
    """k-eff of every depletion step: run, cycle, step, time_days (within the cycle), keff, keff_unc."""
    rows = []
    for cyc, f in results_files(run):
        try:
            with h5py.File(f, "r") as h:
                ev, t = h["eigenvalues"][()], h["time"][()]
        except (OSError, KeyError):
            continue            # being written
        ev = ev.reshape(len(ev), -1)
        for i in range(len(ev)):
            rows.append(dict(run=run_path(run).name, cycle=cyc, step=i, time_days=t[i, 0] / 86400.0,
                             keff=ev[i, 0], keff_unc=ev[i, 1]))
    return pd.DataFrame(rows)


@lru_cache(maxsize=1)
def _atomic_mass():
    import openmc.data
    return openmc.data.atomic_mass


def material_names(cycle_dir: Path) -> dict:
    """Material id (str) -> name, from the cycle's materials.xml."""
    import xml.etree.ElementTree as ET
    p = Path(cycle_dir) / "materials.xml"
    if not p.exists():
        return {}
    return {m.get("id"): m.get("name") for m in ET.parse(p).getroot().iter("material")}


def inventory(run, nuclides, cycle: Optional[int] = None, by: str = "core") -> pd.DataFrame:
    """
    Masses (kg) of `nuclides` at every step: run, cycle, step, time_days, nuclide, [zone], kg.
    by="core" sums every depletable material; by="zone" groups by the material name's
    assembly type (inner_fuel, outer_fuel, ...).  Reads only the needed columns.
    """
    import openmc.data
    rows = []
    N_A = 6.02214076e23
    for cyc, f in results_files(run):
        if cycle is not None and cyc != cycle:
            continue
        names = material_names(f.parent) if by == "zone" else {}
        with h5py.File(f, "r") as h:
            t = h["time"][:, 0] / 86400.0
            mats = sorted(h["materials"], key=lambda m: h["materials"][m].attrs["index"])
            idx = {n: int(h["nuclides"][n].attrs["atom number index"]) for n in nuclides
                   if n in h["nuclides"] and "atom number index" in h["nuclides"][n].attrs}
            if not idx:
                continue
            cols = sorted(idx.values())
            num = h["number"][:, :, cols]            # (steps, mats, nucs) atoms
        groups = (pd.Series([_zone(names.get(m)) for m in mats]) if by == "zone"
                  else pd.Series(["core"] * len(mats)))
        for nuc, j in idx.items():
            a = num[:, :, cols.index(j)]
            kg_per_atom = openmc.data.atomic_mass(nuc) / N_A / 1000.0
            for g in groups.unique():
                sel = (groups == g).to_numpy()
                tot = a[:, sel].sum(axis=1) * kg_per_atom
                for i in range(len(t)):
                    rows.append(dict(run=run_path(run).name, cycle=cyc, step=i, time_days=t[i],
                                     nuclide=nuc, zone=g, kg=tot[i]))
    return pd.DataFrame(rows)


def _zone(name: Optional[str]) -> str:
    for z in ("inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket"):
        if name and name.startswith(z):
            return z
    return "other"


# ------------------------------------------------------------- burnup / power

def burnup_table(run) -> pd.DataFrame:
    """burnup/burnup.parquet (fuel_cycle.burnup_map), with power per assembly (MW) added."""
    p = run_path(run) / "burnup" / "burnup.parquet"
    if not p.exists():
        return pd.DataFrame()
    df = pd.read_parquet(p)
    df["power_mw"] = df["energy_mwd"] / df["cycle_days"]
    core = df.groupby("cycle")["power_mw"].transform("mean")
    df["relative_power"] = df["power_mw"] / core
    return df


def burnup_zones(run) -> pd.DataFrame:
    p = run_path(run) / "burnup" / "burnup_zones.parquet"
    return pd.read_parquet(p) if p.exists() else pd.DataFrame()


def axial_profiles(run, cycle: int) -> pd.DataFrame:
    """Axial power per zone at every step of a cycle (power_axial, or the GPU-run companion)."""
    import sys
    from analysis import REPO
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from plot_axial_power import axial_by_zone
    d = run_path(run) / f"cycle_{cycle:03d}"
    rows = []
    sims = sorted(d.glob("openmc_simulation_n*.h5"), key=lambda p: int(SIM_RE.search(p.name).group(1)))
    for sp in sims:
        res = axial_by_zone(sp)
        if res is None:
            continue
        edges, zones = res
        mid = 0.5 * (edges[1:] + edges[:-1])
        for z, (m, s) in zones.items():
            for i in range(len(m)):
                rows.append(dict(step=int(SIM_RE.search(sp.name).group(1)), zone=z, z_cm=mid[i],
                                 relative_power=m[i] / m.mean(), rel_sd=s[i] / m.mean()))
    return pd.DataFrame(rows)
