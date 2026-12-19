"""Blanket breeding: what each blanket assembly bred, cycle by cycle, from depletion_results.h5.

Every assembly of a cycle run has its own material per axial zone, named
<assembly>_z<k> (k = 0 bottom; no suffix in single-zone runs), and <assembly> ends in
c<NNN>, the cycle it was loaded in.  For each cycle this reads the first (BOC) and last (EOC)
state of the burnable materials and sums each assembly's zones:

  assembly_table(run)   one row per assembly per cycle: masses at BOC/EOC (heavy metal, fissile =
                        U233 + U235 + Pu239 + Pu241, Pu vector), fissile gain, Pu/HM, Pu240/Pu (grade),
                        slot, and from burnup/burnup.parquet when present: discharged, cycles in core,
                        burnup
  zone_totals(run)      per cycle per zone type (internal/radial blanket, inner/outer fuel): fissile at
                        BOC/EOC and net change, kg per cycle and per year; `complete` = the cycle has a
                        record (an in-progress cycle's "EOC" is its latest saved step)
  axial_table(run, c)   per assembly per axial zone at EOC of cycle c (runs with axial zones)

Net change is production minus destruction: in a blanket it is nearly all production (little
fission there), in a driver it is negative in a burner and near zero in a breakeven core.
Pu grade by Pu240/Pu: weapons < 7 %, fuel 7-18 %, reactor >= 18 % (DOE definitions).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

import h5py
import numpy as np
import pandas as pd

from analysis.runs import burnup_table, cycle_dirs, material_names, run_path

BLANKET_TYPES = ("internal_blanket", "radial_blanket")
DRIVER_TYPES = ("inner_fuel", "outer_fuel")
FISSILE = ("U233", "U235", "Pu239", "Pu241")
PU = ("Pu238", "Pu239", "Pu240", "Pu241", "Pu242")
TRACK = ("U235", "U238") + PU + ("Np237", "Am241")
N_A = 6.02214076e23
ZONE_RE = re.compile(r"^(.*)_z(\d+)$")
SLOT_RE = re.compile(r"_q([+-]\d+)_r([+-]\d+)")
LOADED_RE = re.compile(r"_c(\d{3})$")


def grade(pu240_frac: float) -> str:
    if not np.isfinite(pu240_frac):
        return ""
    return "weapons" if pu240_frac < 0.07 else "fuel" if pu240_frac < 0.18 else "reactor"


def _split(name: str) -> tuple[str, int]:
    m = ZONE_RE.match(name)
    return (m.group(1), int(m.group(2))) if m else (name, 0)


def _type(assembly: str) -> str:
    for t in BLANKET_TYPES + DRIVER_TYPES:
        if assembly.startswith(t):
            return t
    return "other"


def _masses_per_atom(nucs: list[str]) -> np.ndarray:
    import openmc.data
    return np.array([openmc.data.atomic_mass(n) for n in nucs]) / N_A / 1000.0   # kg per atom


def _is_hm(nuc: str) -> bool:
    import openmc.data
    try:
        return openmc.data.zam(nuc)[0] >= 90
    except ValueError:
        return False


def has_blankets(run) -> bool:
    st = run_path(run) / "cycle_state.json"
    try:
        doc = json.loads(st.read_text())
    except (OSError, ValueError):
        return False
    return any(k.startswith(BLANKET_TYPES) for k in doc.get("in_core", {}))


def _read_cycle(f: Path, types: tuple[str, ...]) -> Optional[dict]:
    """BOC/EOC atoms of the tracked nuclides and heavy metal for the materials of `types`."""
    names = material_names(f.parent)
    try:
        with h5py.File(f, "r") as h:
            mats = sorted(h["materials"], key=lambda m: h["materials"][m].attrs["index"])
            nuc_idx = {n: int(g.attrs["atom number index"]) for n, g in h["nuclides"].items()
                       if "atom number index" in g.attrs}
            t = h["time"][()]
            n_steps = h["number"].shape[0]
            rows = [i for i, m in enumerate(mats) if _type(_split(names.get(m, ""))[0]) in types]
            if not rows:
                return None
            first = h["number"][0][rows]          # (mats, nucs)
            last = h["number"][n_steps - 1][rows]
    except (OSError, KeyError):
        return None                               # being written
    hm_nucs = [n for n in nuc_idx if _is_hm(n)]
    hm_cols = [nuc_idx[n] for n in hm_nucs]
    w_hm = _masses_per_atom(hm_nucs)
    track = [n for n in TRACK + FISSILE if n in nuc_idx]
    track = list(dict.fromkeys(track))
    tcols = [nuc_idx[n] for n in track]
    w_t = _masses_per_atom(track)
    out = {"materials": [names.get(mats[i], mats[i]) for i in rows],
           "days": float((t[-1, 0] - t[0, 0]) / 86400.0), "n_steps": int(n_steps), "nuclides": track}
    for tag, arr in (("boc", first), ("eoc", last)):
        out[f"hm_{tag}"] = arr[:, hm_cols] @ w_hm
        out[f"nuc_{tag}"] = arr[:, tcols] * w_t                          # (mats, tracked) kg
    return out


def assembly_table(run, types: tuple[str, ...] = BLANKET_TYPES) -> pd.DataFrame:
    """One row per assembly (zones summed) per finished-or-running cycle; masses in kg."""
    rows = []
    for c in cycle_dirs(run):
        f = c / "depletion_results.h5"
        if not f.exists():
            continue
        d = _read_cycle(f, types)
        if d is None:
            continue
        cyc = int(c.name[-3:])
        pos = _json(c / "positions.json") or {}
        df = pd.DataFrame({"material": d["materials"], "hm_boc_kg": d["hm_boc"], "hm_eoc_kg": d["hm_eoc"]})
        for tag in ("boc", "eoc"):
            for j, n in enumerate(d["nuclides"]):
                df[f"{n}_{tag}_kg"] = d[f"nuc_{tag}"][:, j]
        df["assembly"] = df["material"].map(lambda s: _split(s)[0])
        g = df.drop(columns="material").groupby("assembly", as_index=False).sum()
        g.insert(0, "cycle", cyc)
        g["assembly_type"] = g["assembly"].map(_type)
        g["cycle_loaded"] = g["assembly"].map(lambda a: int(m.group(1)) if (m := LOADED_RE.search(a)) else np.nan)
        qr = g["assembly"].map(lambda a: (pos[a]["q"], pos[a]["r"]) if a in pos else _slot(a))
        g["q"], g["r"] = qr.str[0], qr.str[1]
        g["cycle_days"] = d["days"]
        g["steps"] = d["n_steps"]
        rows.append(g)
    if not rows:
        return pd.DataFrame()
    df = pd.concat(rows, ignore_index=True)
    for tag in ("boc", "eoc"):
        df[f"fissile_{tag}_kg"] = sum(df.get(f"{n}_{tag}_kg", 0.0) for n in FISSILE)
        df[f"pu_{tag}_kg"] = sum(df.get(f"{n}_{tag}_kg", 0.0) for n in PU)
    df["fissile_gain_kg"] = df["fissile_eoc_kg"] - df["fissile_boc_kg"]
    df["pu_gain_kg"] = df["pu_eoc_kg"] - df["pu_boc_kg"]
    df["fissile_gain_kg_per_yr"] = df["fissile_gain_kg"] / (df["cycle_days"] / 365.25)
    df["pu_hm_eoc_pct"] = 100.0 * df["pu_eoc_kg"] / df["hm_eoc_kg"]
    df["fissile_hm_eoc_pct"] = 100.0 * df["fissile_eoc_kg"] / df["hm_eoc_kg"]
    with np.errstate(invalid="ignore", divide="ignore"):
        df["pu240_pu_eoc_pct"] = 100.0 * df.get("Pu240_eoc_kg", 0.0) / df["pu_eoc_kg"]
        df["pu239_pu_eoc_pct"] = 100.0 * df.get("Pu239_eoc_kg", 0.0) / df["pu_eoc_kg"]
    df["pu_grade_eoc"] = (df["pu240_pu_eoc_pct"] / 100.0).map(grade)
    bt = burnup_table(run)
    if not bt.empty and "assembly" not in bt:          # burnup tables before positions.json
        bt = bt.rename(columns={"material": "assembly"})
    if not bt.empty and "assembly" in bt:
        keep = ["cycle", "assembly", "discharged", "cycles_in_core", "burnup_mwd_kg", "fima_pct", "relative_power"]
        df = df.merge(bt[[k for k in keep if k in bt]], on=["cycle", "assembly"], how="left")
    if "cycles_in_core" not in df:
        df["cycles_in_core"] = df["cycle"] - df["cycle_loaded"] + 1
    df.insert(0, "run", run_path(run).name)
    return df


def zone_totals(run) -> pd.DataFrame:
    """Per cycle and zone type (blankets and drivers): fissile and Pu at BOC/EOC, net changes."""
    a = assembly_table(run, BLANKET_TYPES + DRIVER_TYPES)
    if a.empty:
        return a
    cols = ["fissile_boc_kg", "fissile_eoc_kg", "fissile_gain_kg", "pu_boc_kg", "pu_eoc_kg", "pu_gain_kg",
            "hm_boc_kg", "hm_eoc_kg"]
    z = a.groupby(["cycle", "assembly_type"], as_index=False).agg(
        assemblies=("assembly", "size"), cycle_days=("cycle_days", "first"), steps=("steps", "first"),
        **{c: (c, "sum") for c in cols})
    z["fissile_gain_kg_per_yr"] = z["fissile_gain_kg"] / (z["cycle_days"] / 365.25)
    z["complete"] = z["cycle"].isin(finished_cycles(run))
    z.insert(0, "run", run_path(run).name)
    return z


def finished_cycles(run) -> set[int]:
    """Cycles with a record in cycle_state.json (depletion finished); the rest are in progress."""
    doc = _json(run_path(run) / "cycle_state.json") or {}
    return {int(r["cycle"]) for r in doc.get("cycle_records", []) if "cycle" in r}


def axial_table(run, cycle: int, types: tuple[str, ...] = BLANKET_TYPES) -> pd.DataFrame:
    """Per assembly per axial zone at EOC (and BOC): fissile, Pu, HM (kg), Pu/HM %."""
    f = run_path(run) / f"cycle_{cycle:03d}" / "depletion_results.h5"
    d = _read_cycle(f, types) if f.exists() else None
    if d is None:
        return pd.DataFrame()
    rows = []
    for i, name in enumerate(d["materials"]):
        asm, z = _split(name)
        rec = {"assembly": asm, "assembly_type": _type(asm), "zone": z,
               "hm_eoc_kg": d["hm_eoc"][i], "hm_boc_kg": d["hm_boc"][i]}
        for j, n in enumerate(d["nuclides"]):
            rec[f"{n}_eoc_kg"] = d["nuc_eoc"][i, j]
            rec[f"{n}_boc_kg"] = d["nuc_boc"][i, j]
        rows.append(rec)
    df = pd.DataFrame(rows)
    df["fissile_eoc_kg"] = sum(df.get(f"{n}_eoc_kg", 0.0) for n in FISSILE)
    df["fissile_gain_kg"] = df["fissile_eoc_kg"] - sum(df.get(f"{n}_boc_kg", 0.0) for n in FISSILE)
    df["pu_hm_eoc_pct"] = 100.0 * sum(df.get(f"{n}_eoc_kg", 0.0) for n in PU) / df["hm_eoc_kg"]
    return df


def _slot(assembly: str) -> tuple[float, float]:
    m = SLOT_RE.search(assembly)
    return (int(m.group(1)), int(m.group(2))) if m else (np.nan, np.nan)


def _json(p: Path) -> Optional[dict]:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None
