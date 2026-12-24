"""Follow one fuel assembly through a cycle run: slots, power, burnup, isotopes, axial zones, decay heat.

An assembly keeps its name (`<type>_q<q>_r<r>_c<NNN>`: the slot and cycle it was loaded in) when it is
shuffled; cycle_NNN/positions.json says where it sat in each cycle (runs before 2026-12: always its name's slot).
Axial zones are separate materials `<assembly>_z<k>` (k = 0 bottom).

  assemblies(run)          one row per assembly ever loaded: life span, slots, burnup, status (for pickers)
  history(run, a)          one row per depletion step of its life: day, slot, power, burnup, masses
  zone_history(run, a)     the same per axial zone (burnup only)
  by_cycle(run, a)         one row per cycle
  decay_heat(run, a)       kW against cooling time from its last depletion state (decay only)
  days_below(df, kw)       first cooling day below a limit

Power = the assembly's share of the core's fissions in a step (loss of Z >= 90 atoms, as fuel_cycle.burnup_map)
times core power, so it is a step average.  Days count irradiation only: outages are not in the run data.
Files are opened without HDF5 locks, so reading a running cycle can't disturb it.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

import h5py
import numpy as np
import pandas as pd

from analysis.breeding import FISSILE, LOADED_RE, N_A, PU, _is_hm, _json, _masses_per_atom, _slot, _split, _type
from analysis.runs import cycle_dirs, material_names, run_path

MA = ("Np237", "Np239", "Am241", "Am242_m1", "Am243", "Cm242", "Cm243", "Cm244", "Cm245", "Cm246")
NUCLIDES = tuple(dict.fromkeys(("U235", "U238") + FISSILE + PU + MA))
COOLING_DAYS = (0, 1, 3, 7, 14, 30, 45, 60, 90, 120, 150, 180, 240, 300, 365, 545, 730, 1095, 1825)


# ------------------------------------------------------------------ reading a cycle

@lru_cache(maxsize=64)
def _cycle(d: str, mtime: float) -> dict | None:
    """Per-step state of every fuel/blanket material of one cycle (cached until the file changes)."""
    d = Path(d)
    names = material_names(d)
    try:
        with h5py.File(d / "depletion_results.h5", "r", locking=False) as h:
            mats = sorted(h["materials"], key=lambda m: h["materials"][m].attrs["index"])
            nuc = {n: int(g.attrs["atom number index"]) for n, g in h["nuclides"].items()
                   if "atom number index" in g.attrs}
            rows = [i for i, m in enumerate(mats) if _type(_split(names.get(m) or "")[0]) != "other"]
            if not rows:
                return None
            hm = [n for n in nuc if _is_hm(n)]
            hm_cols, hm_w = [nuc[n] for n in hm], _masses_per_atom(hm)
            track = [n for n in NUCLIDES if n in nuc]
            tcols, tw = [nuc[n] for n in track], _masses_per_atom(track)
            t = h["time"][:, 0] / 86400.0
            power = np.asarray(h["source_rate"][()], float).reshape(len(t), -1)[:, 0]
            atoms, kg, tracked = [], [], []
            for s in range(len(t)):
                x = h["number"][s][rows]
                atoms.append(x[:, hm_cols].sum(axis=1))
                kg.append(x[:, hm_cols] @ hm_w)
                tracked.append(x[:, tcols] * tw)
    except (OSError, KeyError):
        return None                                   # being written
    fissions = np.clip(-np.diff(np.array(atoms), axis=0), 0, None)        # (intervals, mats)
    total = fissions.sum(axis=1, keepdims=True)
    share = np.divide(fissions, total, out=np.zeros_like(fissions), where=total > 0)
    split = [_split(names[mats[i]]) for i in rows]
    return dict(days=t - t[0], power_mw=share * power[:-1, None] / 1e6, hm_kg=np.array(kg),
                kg=np.array(tracked), nuclides=track, assembly=np.array([a for a, _ in split]),
                zone=np.array([z for _, z in split]), pos=_json(d / "positions.json") or {})


def _cycles(run) -> list[tuple[int, Path, dict, float]]:
    """(cycle, dir, data, irradiation day at its start) of every readable cycle."""
    out, day = [], 0.0
    for d in cycle_dirs(run):
        f = d / "depletion_results.h5"
        c = _cycle(str(d), f.stat().st_mtime) if f.exists() else None
        if c is None:
            continue
        out.append((int(d.name[-3:]), d, c, day))
        day += float(c["days"][-1])
    return out


def _at(c: dict, a: str) -> tuple[int, int]:
    p = c["pos"].get(a)
    return (int(p["q"]), int(p["r"])) if p else _slot(a)


def _discharged(run, a: str, last: int) -> bool | None:
    """Has `a` left the core?  None = unknown (its last cycle on disk is not refuelled yet)."""
    if last < max(c for c, *_ in _cycles(run)):
        return True
    st = _json(run_path(run) / "cycle_state.json") or {}
    if st.get("current_cycle") == last + 1:
        return a not in {e["material_id"] for e in st.get("in_core", {}).values()}
    return None


# ------------------------------------------------------------------ tables

def assemblies(run) -> pd.DataFrame:
    """One row per assembly: type, loaded, last cycle, cycles, slots visited, burnup, status."""
    life: dict[str, dict] = {}
    for n, _, c, _ in _cycles(run):
        energy = (c["power_mw"] * np.diff(c["days"])[:, None]).sum(axis=0)       # MWd per material
        df = pd.DataFrame(dict(a=c["assembly"], e=energy, hm=c["hm_kg"][0])).groupby("a").sum()
        for a, row in df.iterrows():
            x = life.setdefault(a, dict(first=n, hm=row["hm"], e=0.0, slots=[], cycles=0))
            x["e"] += row["e"]
            x["cycles"] += 1
            x["last"] = n
            at = _at(c, a)
            if not x["slots"] or x["slots"][-1] != at:
                x["slots"].append(at)
    rows = []
    for a, x in life.items():
        gone = _discharged(run, a, x["last"])
        m = LOADED_RE.search(a)
        rows.append(dict(assembly=a, assembly_type=_type(a), cycle_loaded=int(m.group(1)) if m else x["first"],
                         last_cycle=x["last"], cycles=x["cycles"], moves=len(x["slots"]) - 1,
                         slots=" → ".join(f"({q}, {r})" for q, r in x["slots"]), hm_loaded_kg=x["hm"],
                         burnup_mwd_kg=x["e"] / x["hm"],
                         status={True: "discharged", False: "in core", None: "in core (cycle running)"}[gone]))
    return pd.DataFrame(rows)


def history(run, assembly: str) -> pd.DataFrame:
    """
    One row per depletion state.  power_mw / type_mean_mw hold over the step that follows
    (NaN at a cycle's last state); burnup and masses are at the state itself.
    """
    rows, bu, hm0 = [], 0.0, None
    for n, _, c, day in _cycles(run):
        me = c["assembly"] == assembly
        if not me.any():
            continue
        same = np.array([_type(a) == _type(assembly) for a in c["assembly"]])
        n_same = len(set(c["assembly"][same]))
        q, r = _at(c, assembly)
        hm = c["hm_kg"][:, me].sum(axis=1)
        hm0 = hm[0] if hm0 is None else hm0
        power = c["power_mw"][:, me].sum(axis=1)
        mean = c["power_mw"][:, same].sum(axis=1) / n_same
        kg = c["kg"][:, me].sum(axis=1)
        for s, t in enumerate(c["days"]):
            end = s == len(c["days"]) - 1
            rows.append(dict(cycle=n, step=s, day=day + t, q=q, r=r,
                             power_mw=np.nan if end else power[s], type_mean_mw=np.nan if end else mean[s],
                             burnup_mwd_kg=bu, hm_kg=hm[s], fima_pct=100 * (1 - hm[s] / hm0),
                             **{f"{k}_kg": kg[s, j] for j, k in enumerate(c["nuclides"])}))
            if not end:
                bu += power[s] * (c["days"][s + 1] - t) / hm0
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for label, group in (("fissile", FISSILE), ("Pu", PU), ("MA", MA)):
        df[f"{label}_kg"] = sum(df[f"{k}_kg"] for k in group if f"{k}_kg" in df)
    return df


def zone_history(run, assembly: str) -> pd.DataFrame:
    """Burnup of each axial zone gained in each cycle: cycle, zone, burnup_cycle_mwd_kg, burnup_mwd_kg (at EOC)."""
    rows, hm0, bu = [], {}, {}
    for n, _, c, _ in _cycles(run):
        for i in np.flatnonzero(c["assembly"] == assembly):
            z = int(c["zone"][i])
            hm0.setdefault(z, c["hm_kg"][0, i])
            gain = float(c["power_mw"][:, i] @ np.diff(c["days"])) / hm0[z]
            bu[z] = bu.get(z, 0.0) + gain
            rows.append(dict(cycle=n, zone=z, burnup_cycle_mwd_kg=gain, burnup_mwd_kg=bu[z]))
    return pd.DataFrame(rows)


def by_cycle(run, assembly: str) -> pd.DataFrame:
    """One row per cycle of its life: slot, ring, days, mean power, burnup, fissile and Pu at BOC/EOC."""
    from analysis.maps import hex_distance
    rows = []
    for n, g in history(run, assembly).groupby("cycle"):
        b, e = g.iloc[0], g.iloc[-1]
        days = e["day"] - b["day"]
        dt = np.diff(g["day"])
        mean = float(g["power_mw"].to_numpy()[:-1] @ dt) / days if days else np.nan
        typ = float(g["type_mean_mw"].to_numpy()[:-1] @ dt) / days if days else np.nan
        rows.append({"cycle": n, "slot": f"({b.q:.0f}, {b.r:.0f})", "ring": hex_distance((int(b.q), int(b.r))),
                     "days": days, "mean power (MW)": mean, "power / type mean": mean / typ if typ else np.nan,
                     "burnup EOC (MWd/kg)": e["burnup_mwd_kg"], "FIMA EOC (%)": e["fima_pct"],
                     "fissile BOC (kg)": b["fissile_kg"], "fissile EOC (kg)": e["fissile_kg"],
                     "Pu BOC (kg)": b["Pu_kg"], "Pu EOC (kg)": e["Pu_kg"]})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ decay heat

@lru_cache(maxsize=1)
def _decay_chain():
    """(nuclide index, lambda, J per decay, decay matrix, is fission product) from the depletion chain."""
    import openmc.deplete
    import scipy.sparse as sp
    chain = openmc.deplete.Chain.from_xml(os.environ.get("OPENMC_CHAIN_FILE", "/chain/chain_endfb80_fast.xml"))
    idx = {n.name: i for i, n in enumerate(chain.nuclides)}
    lam = np.array([np.log(2) / n.half_life if n.half_life else 0.0 for n in chain.nuclides])
    joule = np.array([n.decay_energy or 0.0 for n in chain.nuclides]) * 1.602176634e-19
    A = sp.lil_matrix((len(lam),) * 2)
    for j, n in enumerate(chain.nuclides):
        if not n.half_life:
            continue
        A[j, j] -= lam[j]
        for m in n.decay_modes:
            if m.target in idx:
                A[idx[m.target], j] += lam[j] * m.branching_ratio
            if "alpha" in m.type and "He4" in idx:
                A[idx["He4"], j] += lam[j] * m.branching_ratio * m.type.count("alpha")
    light = np.array([int(re.match(r"[A-Za-z]+(\d+)", n.name)[1]) < 200 for n in chain.nuclides])
    return idx, lam, joule, A.tocsc(), light


def decay_heat(run, assembly: str, days=COOLING_DAYS) -> pd.DataFrame:
    """
    Cooling time (days) -> kW of the whole assembly, split into fission products and heavy metal, from its
    last depletion state on disk (its discharge if it has left the core).  Same method as bench/decay_heat_check.py.
    """
    from openmc.deplete.cram import CRAM48
    d = [d for _, d, c, _ in _cycles(run) if (c["assembly"] == assembly).any()][-1]
    idx, lam, joule, A, light = _decay_chain()
    names = material_names(d)
    with h5py.File(d / "depletion_results.h5", "r", locking=False) as h:
        rows = sorted(int(h["materials"][m].attrs["index"]) for m in h["materials"]
                      if _split(names.get(m) or "")[0] == assembly)
        x = h["number"][h["number"].shape[0] - 1][rows].sum(axis=0)
        n = np.zeros(len(lam))
        for k, g in h["nuclides"].items():
            if k in idx and "atom number index" in g.attrs:
                n[idx[k]] = x[int(g.attrs["atom number index"])]
    out, t0 = [], 0.0
    for t in days:
        if t > t0:
            n, t0 = CRAM48(A, n, (t - t0) * 86400.0), t
        q = n * lam * joule / 1e3
        out.append(dict(cooling_days=t, kw=q.sum(), fission_products_kw=q[light].sum(), heavy_metal_kw=q[~light].sum()))
    return pd.DataFrame(out)


def days_below(heat: pd.DataFrame, kw: float = 5.0) -> float:
    """First cooling day at or below `kw` (log-log interpolation); inf if not reached in the table."""
    t, q = np.log(heat["cooling_days"].to_numpy() + 1.0), np.log(heat["kw"].to_numpy())
    if q[0] <= np.log(kw):
        return 0.0
    below = np.flatnonzero(q <= np.log(kw))
    if not len(below):
        return float("inf")
    i = below[0]
    return float(np.exp(np.interp(-np.log(kw), [-q[i - 1], -q[i]], [t[i - 1], t[i]])) - 1.0)
