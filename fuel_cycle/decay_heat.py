# fuel_cycle/decay_heat.py
"""
Release of discharged fuel by decay heat, turnaround and plant throughput (campaign 2, S1.3).

An assembly may be reprocessed once its decay heat is at or below a limit (5 kW).  The assemblies
discharged together go through a shared plant as one batch: it starts when the hottest of them is
below the limit and the plant has finished the previous batch, runs at plant_t_per_year, and the
fuel is back `turnaround_days` later (45 days: EBR-II Fuel Cycle Facility average, Plentiful Energy).
The recovered material is then used at the first refuelling after that day.

Decay heat: decay-only Bateman solution (chain file, CRAM48) of each assembly's full inventory,
fission products included, from depletion_results.h5.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

import numpy as np

GRID_DAYS = (0.0, 5, 10, 20, 30, 45, 60, 75, 90, 105, 120, 135, 150, 165, 180, 195, 210, 225, 240, 270, 300,
             330, 365, 450, 545, 730, 1095, 1825, 3650)


@lru_cache(maxsize=2)
def _chain(path: str):
    """(nuclide -> index, decay matrix (1/s), W per atom) of a depletion chain file."""
    import openmc.deplete
    import scipy.sparse as sp
    ch = openmc.deplete.Chain.from_xml(path)
    idx = {n.name: i for i, n in enumerate(ch.nuclides)}
    lam = np.array([np.log(2) / n.half_life if n.half_life else 0.0 for n in ch.nuclides])
    watt = lam * np.array([n.decay_energy or 0.0 for n in ch.nuclides]) * 1.602176634e-19
    a = sp.lil_matrix((len(lam),) * 2)
    for j, n in enumerate(ch.nuclides):
        if not n.half_life:
            continue
        a[j, j] -= lam[j]
        for m in n.decay_modes:
            if m.target in idx:
                a[idx[m.target], j] += lam[j] * m.branching_ratio
            if "alpha" in m.type and "He4" in idx:
                a[idx["He4"], j] += lam[j] * m.branching_ratio * m.type.count("alpha")
    return idx, a.tocsc(), watt


def default_chain() -> str:
    """The depletion chain run_openmc.sh mounts (cycle_runner's CHAIN_FILE)."""
    from build_prism_core import CHAIN_FILE
    return CHAIN_FILE


def chain_nuclides(path: str) -> list[str]:
    return list(_chain(path)[0])


def _decay_step(a, n: np.ndarray, seconds: float) -> np.ndarray:
    """exp(a * seconds) @ n for all columns of n at once (CRAM48, incomplete partial fractions)."""
    import scipy.sparse as sp
    from openmc.deplete.cram import Cram48Solver as c
    from scipy.sparse.linalg import splu
    eye = sp.identity(a.shape[0], format="csc", dtype=complex)
    y = n.astype(float)
    for alpha, theta in zip(c.alpha, c.theta):
        y = y + 2.0 * np.real(alpha * splu((a * seconds - theta * eye).tocsc()).solve(y.astype(complex)))
    return y * c.alpha0


def heat_kw(atoms: np.ndarray, chain_file: str, days=GRID_DAYS) -> np.ndarray:
    """Decay heat (kW), shape (len(days), columns), of the inventories in `atoms` (chain order)."""
    _, a, watt = _chain(chain_file)
    out, n, t0 = [], atoms, 0.0
    for t in days:
        if t > t0:
            n, t0 = _decay_step(a, n, (t - t0) * 86400.0), t
        out.append(watt @ n / 1e3)
    return np.array(out)


def days_to_limit(heat: np.ndarray, limit_kw: float, days=GRID_DAYS) -> float:
    """First day after which the heat stays at or below the limit (log-interpolated); inf if never."""
    above = np.nonzero(heat > limit_kw)[0]
    if above.size == 0:
        return 0.0
    i = above[-1]
    if i == len(days) - 1:
        return float("inf")
    x = np.log(np.array(days[i:i + 2]) + 1.0)
    y = np.log(np.maximum(heat[i:i + 2], 1e-30))
    return float(np.exp(x[0] + (np.log(limit_kw) - y[0]) / (y[1] - y[0]) * (x[1] - x[0])) - 1.0)


def assembly_atoms(cycle_dir, assemblies, chain_file: str) -> tuple[list[str], np.ndarray]:
    """(names, atoms[chain nuclide, assembly]) at the end of a cycle, axial zones summed."""
    import xml.etree.ElementTree as ET

    import openmc.deplete
    idx = _chain(chain_file)[0]
    last = openmc.deplete.Results(os.path.join(cycle_dir, "depletion_results.h5"))[-1]
    name = {m.get("id"): re.sub(r"_z\d+$", "", m.get("name") or "")
            for m in ET.parse(Path(cycle_dir) / "materials.xml").getroot().iter("material")}
    names = sorted(assemblies)
    col = {a: j for j, a in enumerate(names)}
    pairs = [(idx[n], i) for n, i in last.index_nuc.items() if n in idx]
    rows, cols = [p[0] for p in pairs], [p[1] for p in pairs]
    data = np.asarray(last.data)
    data = data.reshape(-1, *data.shape[-2:])[0]      # beginning-of-step inventory
    out, seen = np.zeros((len(idx), len(names))), set()
    for mid, i in last.index_mat.items():
        a = name.get(str(mid))
        if a in col:
            out[rows, col[a]] += data[i, cols]
            seen.add(a)
    if seen != set(names):
        raise KeyError(f"no inventory in {cycle_dir} for {sorted(set(names) - seen)[:3]}")
    return names, out


def cooling_days(cycle_dir, assemblies, limit_kw: float, chain_file: str) -> dict[str, float]:
    """{assembly: days after discharge until its decay heat is at or below limit_kw}."""
    if not assemblies:
        return {}
    names, atoms = assembly_atoms(cycle_dir, assemblies, chain_file)
    heat = heat_kw(atoms, chain_file)
    return {a: days_to_limit(heat[:, j], limit_kw) for j, a in enumerate(names)}


def schedule_batch(cool: dict[str, float], hm_kg: float, discharge_day: float, plant_free_day: float = 0.0,
                   turnaround_days: float = 45.0, plant_t_per_year: float = 100.0) -> dict:
    """Plant start and finish, and the day the batch is available (all in run days)."""
    start = max(discharge_day + max(cool.values(), default=0.0), plant_free_day)
    finish = start + hm_kg / (plant_t_per_year * 1000.0 / 365.25)
    return {"discharge_day": discharge_day, "hottest_cool_days": max(cool.values(), default=0.0),
            "plant_start_day": start, "plant_finish_day": finish, "release_day": finish + turnaround_days,
            "delay_days": finish + turnaround_days - discharge_day}
