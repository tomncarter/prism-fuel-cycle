"""Axial power shape against control-bank position, for the rod-programme cycle runs (`--rods`).

The runner moves the bank before every depletion step (cycle_NNN/rod_program.json) and the step's first
transport scores power_axial (20 bins over the active height, per material): in openmc_simulation_n<i>.h5, or for
GPU depletion in its CPU companion openmc_axial_n<i>.h5.  File i is step i at its own bank position; the file after
the last step is the end-of-cycle solve, with the bank still where the last step left it.

  rod_runs()        runs that have both, with `bank_suspect` (see below)
  profiles(run)     cycle, step, t_days, insertion, tip_cm, group, z_cm, power (group mean = 1), sd
  shape(prof)       one row per cycle, step and group: axial offset, peaking factor, peak height

Groups: `drivers`, the four zones, and drivers `next_to_rod` (sharing a face with a bank rod) / `away_from_rod`.
Height is from the core midplane.  The bank enters from the top: absorber tip = H/2 - insertion x H.

bank_suspect: pin-level runs depleted on the GPU, started before 2026-12-24 (docs/GPU.md, coordinate-reset bug: k
300-1000 pcm low).  Their shapes are CPU transports and their searches (smeared model) were sound, but the pin/smeared
offset that corrects the searches, and the compositions, came from the bad solves.

The tally is read with h5py: openmc.StatePoint also loads the summary, ~13 s per file on pin-level runs.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import h5py
import numpy as np
import pandas as pd

from analysis import REPO
from analysis.runs import SIM_RE, _json, config, cycle_dirs, list_runs, run_path

ZONES = ("inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket")
DRIVERS = ("inner_fuel", "outer_fuel")
GROUP_LABEL = {"drivers": "all drivers", "next_to_rod": "drivers next to a control rod",
               "away_from_rod": "drivers away from the rods", "inner_fuel": "inner drivers",
               "outer_fuel": "outer drivers", "internal_blanket": "internal blankets",
               "radial_blanket": "radial blankets"}
GPU_FIX = pd.Timestamp("2026-12-24", tz="UTC")
MATERIAL_RE = re.compile(r"<material\b[^>]*>")
ATTR_RE = re.compile(r'\b(id|name)="([^"]*)"')


def rod_runs() -> pd.DataFrame:
    """list_runs() rows of the rod-programme runs with axial tallies: pin-level (better statistics) first, then most cycles."""
    cat = list_runs(kinds=("cycle",))
    cat = cat[~cat["run"].str.startswith("_")].copy()
    cat = cat[[_has_axial(r) for r in cat["run"]]]
    cat["bank_suspect"] = [bank_suspect(r) for r in cat["run"]]
    return cat.sort_values(["pins", "cycles_done"], ascending=False).reset_index(drop=True)


def _has_axial(run) -> bool:
    """Some solve with a known bank position has power_axial (GPU runs before 2026-12-16 have none)."""
    return any(_tally(str(s["file"]), s["file"].stat().st_mtime) is not None
               for d in cycle_dirs(run) for s in _solves(d)[:1])


def bank_suspect(run) -> bool:
    cfg = config(run)
    gpu = cfg.get("depletion_backend", "gpu" if "__gpudep" in run_path(run).name else "cpu") == "gpu"
    pins = cfg.get("model_pin_level", "__pins" in run_path(run).name)
    started = pd.to_datetime(cfg.get("started_at"), utc=True)
    return bool(gpu and pins and not (pd.notna(started) and started >= GPU_FIX))


def _solves(cycle_dir: Path) -> list[dict]:
    """The cycle's solves with a known bank position: step, t_days, days, insertion, eoc, file (the tally's)."""
    steps = (_json(cycle_dir / "rod_program.json") or {}).get("steps", [])
    if not steps:
        return []
    out, day = [], 0.0
    for i, s in enumerate(steps):
        out.append(dict(step=i, t_days=day, days=s["days"], insertion=s["insertion"], eoc=False))
        day += s["days"]
    # In an unfinished cycle, file len(steps) can be a solve whose bank position isn't logged yet
    records = (_json(cycle_dir.parent / "cycle_state.json") or {}).get("cycle_records", [])
    if int(cycle_dir.name[-3:]) in {r["cycle"] for r in records}:
        out.append(dict(step=len(steps), t_days=day, days=0.0, insertion=steps[-1]["insertion"], eoc=True))
    files = {int(SIM_RE.search(p.name).group(1)): p for p in cycle_dir.glob("openmc_simulation_n*.h5")}
    found = []
    for s in out:
        sim = files.get(s["step"])
        if sim is None:
            continue
        companion = sim.with_name(f"openmc_axial_n{s['step']}.h5")
        found.append({**s, "file": companion if companion.exists() else sim})
    return found


@lru_cache(maxsize=64)
def _names(xml: str, mtime: float) -> dict[int, str]:
    """Material id -> name.  Scans the tags only: pin-level materials.xml files are large."""
    out = {}
    for tag in MATERIAL_RE.findall(Path(xml).read_text()):
        a = dict(ATTR_RE.findall(tag))
        out[int(a["id"])] = a.get("name", "")
    return out


@lru_cache(maxsize=2048)
def _tally(path: str, mtime: float):
    """(material ids, bin edges in cm, mean, sd), the last two (material, height); None if the file has no power_axial."""
    try:
        with h5py.File(path, "r", locking=False) as h:
            for key, t in h["tallies"].items():
                if not key.startswith("tally ") or "name" not in t or t["name"][()] != b"power_axial":
                    continue
                first, second = (h[f"tallies/filters/filter {i}"] for i in t["filters"][()])
                if first["type"][()] != b"material" or second["type"][()] != b"mesh":
                    return None
                mesh = h[f"tallies/meshes/mesh {int(second['bins'][()])}"]
                nz = int(mesh["dimension"][2])
                n = int(t["n_realizations"][()])
                total, squares = np.moveaxis(t["results"][:, 0, :].reshape(-1, nz, 2), 2, 0)
                mean = total / n
                sd = np.sqrt(np.clip(squares / n - mean ** 2, 0, None) / max(n - 1, 1))
                edges = np.linspace(mesh["lower_left"][2], mesh["upper_right"][2], nz + 1)
                return first["bins"][()], edges, mean, sd
    except (OSError, KeyError):
        pass                                        # being written
    return None


def _bank_slots(run) -> set[tuple[int, int]]:
    """(q, r) of the bank's rods, from the run's loadout (rod slots are fixed)."""
    import sys
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from core_maps.loader import load_core
    bank = next((d["bank"] for c in cycle_dirs(run) if (d := _json(c / "rod_program.json")) and d.get("bank")), ["control"])
    loadout = config(run).get("loadout")
    if not loadout or not (REPO / loadout).exists():
        return set()
    positions, _ = load_core(str(REPO / loadout))
    return {(p.q, p.r) for p in positions if p.type in bank}


def _groups(ids, names: dict, pos: dict, rods: set) -> dict[str, np.ndarray]:
    """Group -> mask over the tally's materials."""
    from analysis.maps import hex_distance
    from analysis.tracker import _slot
    name = [names.get(int(i), "") for i in ids]
    zone = np.array([next((z for z in ZONES if n.startswith(z)), "") for n in name])
    out = {z: zone == z for z in ZONES}
    out["drivers"] = np.isin(zone, DRIVERS)
    if rods:
        def near(n):
            a = re.sub(r"_z\d+$", "", n)
            q, r = (pos[a]["q"], pos[a]["r"]) if a in pos else _slot(a)
            return any(hex_distance((q - x, r - y)) == 1 for x, y in rods)
        touching = np.array([bool(d) and near(n) for n, d in zip(name, out["drivers"])])
        out["next_to_rod"] = touching
        out["away_from_rod"] = out["drivers"] & ~touching
    return {g: m for g, m in out.items() if m.any()}


def profiles(run) -> pd.DataFrame:
    """Axial shape of every group at every solve with a known bank position (columns: module docstring)."""
    rods, frames = _bank_slots(run), []
    for d in cycle_dirs(run):
        solves = _solves(d)
        if not solves:
            continue
        names = _names(str(d / "materials.xml"), (d / "materials.xml").stat().st_mtime)
        pos, groups, ids0 = _json(d / "positions.json") or {}, None, None
        for s in solves:
            t = _tally(str(s["file"]), s["file"].stat().st_mtime)
            if t is None:
                continue
            ids, edges, mean, sd = t
            if groups is None or not np.array_equal(ids, ids0):
                groups, ids0 = _groups(ids, names, pos, rods), ids
            height = edges[-1] - edges[0]
            for g, m in groups.items():
                p = mean[m].sum(axis=0)
                if p.sum() <= 0:
                    continue
                frames.append(pd.DataFrame(dict(
                    cycle=int(d.name[-3:]), step=s["step"], t_days=s["t_days"], days=s["days"], eoc=s["eoc"],
                    insertion=s["insertion"], tip_cm=edges[-1] - s["insertion"] * height, height_cm=height, group=g,
                    z_cm=0.5 * (edges[1:] + edges[:-1]), power=p / p.mean(),
                    sd=np.sqrt((sd[m] ** 2).sum(axis=0)) / p.mean())))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def shape(prof: pd.DataFrame) -> pd.DataFrame:
    """
    One row per solve and group of profiles():
      axial_offset_pct   (top half - bottom half) / total power, %; negative = power pushed to the bottom
      axial_offset_sd    batch statistics only: batches share their fission source, so the real scatter is larger
                         (1-2 % between steps at one bank position in the `cycle`-profile runs)
      fz                 peak bin / mean
      peak_cm            height of the peak (parabola through the peak bin and its neighbours)
    """
    rows = []
    key = ["cycle", "step", "t_days", "eoc", "insertion", "tip_cm", "group"]
    for k, g in prof.groupby(key, sort=False):
        z, p = g["z_cm"].to_numpy(), g["power"].to_numpy()
        i = int(p.argmax())
        peak = z[i]
        if 0 < i < len(p) - 1:
            a, b, c = p[i - 1:i + 2]
            if a - 2 * b + c < 0:
                peak += 0.5 * (a - c) / (a - 2 * b + c) * (z[1] - z[0])
        rows.append(dict(zip(key, k), axial_offset_pct=100 * (p[z > 0].sum() - p[z < 0].sum()) / p.sum(),
                         axial_offset_sd=100 * np.sqrt((g["sd"] ** 2).sum()) / p.sum(), fz=p.max(), peak_cm=peak))
    return pd.DataFrame(rows)
