# fuel_cycle/nuclide_trim.py
"""
Per-material nuclide trimming of GPU depletion transports (GPUCoupledOperator(trim_eps=...)).

After a cycle of depletion every burnable material carries ~530 nuclides and the GPU fork's
transport slows ~4x against fresh fuel.  Most of those nuclides are traces.  Trimming drops, per
material, the nuclides that together take at most `eps` of the material's absorption AND of its
total reaction rate, from the transport input only: CRAM still depletes every nuclide, their
reaction rates still come from the flux collapse over the full list (hybrid flux mode), and the
direct nuclides are never dropped (they are tallied, and the fork aborts on a tally nuclide no
material holds).

The ranking uses one-group rates N_i x sigma_i from a previous solve's multigroup flux per material,
collapsed with the pointwise cross sections (gpu_deplete.collapse_matrix, the operator's own).

Benchmark (bench/nuclide_trim.py, 2026-12-20; pins + 5 axial zones, cycle-2 EOC, one B60, 500k x 100
active): eps 1e-4 keeps 123 of 534 nuclides per material, 2.29x faster, k +16 +- 13 pcm, direct
actinide rates within ~0.1 %, per-material flux within noise, cross-section read 40 -> 11 s.
eps 1e-3 (+46 +- 13 pcm) is a real bias; 1e-5 is 2.07x at +11 +- 13 pcm.

Search transports (CycleRunnerConfig.gpu_trim_searches, 2026-12-24): the operator writes what it
dropped per material to <cycle>/gpu_deplete/trim_dropped.json at each solve, and the search model
leaves out the same nuclides (trim_materials).  Only nuclides on a material's list go, so fuel the
operator hasn't seen yet and products that appeared since stay in; so do the structural nuclides
the smeared mix shares with steel and sodium.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np

# Collapsed reactions.  collapse_rate only evaluates stored reactions (MT 1, 4, 101 give 0), so
# "total" is their sum: elastic, (n,2n), fission, inelastic (first level + continuum), (n,gamma),
# (n,p), (n,a); absorption = fission + (n,gamma) + (n,p) + (n,a).
MTS = (2, 16, 18, 51, 91, 102, 103, 107)
ABS_ROWS = [2, 5, 6, 7]


def keep_from_rates(rates: np.ndarray, nuclides: list[str], present: Iterable[str], eps: float,
                    never_drop: Iterable[str]) -> set[str]:
    """
    One material: rates (n_nuc, len(MTS)) per nuclide in `nuclides` (N_i x sigma, any common
    scale).  Drop the smallest (by the larger of their absorption and total shares) while the
    dropped absorption and total shares both stay <= eps; return the nuclides of `present` kept.
    A present nuclide without a row in `nuclides` is kept.
    """
    present = set(present)
    never = set(never_drop)
    a = rates[:, ABS_ROWS].sum(axis=1)
    t = rates.sum(axis=1)
    A, T = a.sum(), t.sum()
    if not (A > 0.0 and T > 0.0):                # no flux here: keep everything
        return present
    cand = [j for j, n in enumerate(nuclides) if n in present and n not in never]
    cand.sort(key=lambda j: max(a[j] / A, t[j] / T))    # stable: ties keep nuclide order
    da = dt = 0.0
    drop = set()
    for j in cand:
        if da + a[j] / A > eps or dt + t[j] / T > eps:
            break
        da += a[j] / A
        dt += t[j] / T
        drop.add(nuclides[j])
    return present - drop


def keep_sets(dens: Mapping[str, Mapping[str, float]], flux: Mapping[str, np.ndarray],
              nuclides: list[str], temps: Mapping[str, float], energies: np.ndarray, eps: float,
              never_drop: Iterable[str]) -> dict[str, set[str]]:
    """
    {material: nuclides to keep} for the materials in `dens` ({material: {nuclide: atom/b-cm}}).
    flux: {material: group flux (len(energies) - 1)} from a previous solve; a material without one
    keeps everything.  nuclides: the nuclides openmc.lib has loaded (rows of the collapse).
    temps: {material: K} for the collapse.  Needs openmc.lib initialised (collapse_matrix).
    """
    from fuel_cycle.gpu_deplete import collapse_matrix
    never = tuple(never_drop)
    out: dict[str, set[str]] = {}
    by_temp: dict[float, list[str]] = {}
    for m in dens:
        if m in flux:
            by_temp.setdefault(float(temps[m]), []).append(m)
        else:
            out[m] = set(dens[m])
    for temp, mats in by_temp.items():
        w = collapse_matrix(nuclides, MTS, temp, np.asarray(energies, dtype=float))  # (n_nuc, n_rx, n_grp)
        flat = w.reshape(-1, w.shape[2])
        sig = (flat @ np.stack([flux[m] for m in mats], axis=1)).T.reshape(len(mats), *w.shape[:2])
        for k, m in enumerate(mats):
            n = np.array([dens[m].get(x, 0.0) for x in nuclides])
            out[m] = keep_from_rates(sig[k] * n[:, None], nuclides, dens[m], eps, never)
    return out


# ---------------------------------------------------------------------------
# Search transports: reuse the operator's lists
# ---------------------------------------------------------------------------

DROPPED_FILE = "trim_dropped.json"


def write_dropped(path: Path, dens: Mapping[str, Mapping[str, float]], keep: Mapping[str, set[str]],
                  names: Mapping[str, str]) -> None:
    """{material name: nuclides dropped} of one solve; atomic, a search may read it any time."""
    doc = {names[m]: sorted(set(d) - keep[m]) for m, d in dens.items()}
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


def latest_dropped(run_dir: Path) -> Path | None:
    """The newest cycle's list (every assembly still in core is on it), None before the first one."""
    files = sorted(Path(run_dir).glob(f"cycle_*/gpu_deplete/{DROPPED_FILE}"))
    return files[-1] if files else None


def trim_material(mat, drop: set[str], protected: set[str]):
    """Copy of an openmc.Material without `drop` (except `protected`), the other atom densities
    unchanged: a mass-density material would renormalise if its nuclides were just removed."""
    import openmc
    drop = drop - protected
    if not drop:
        return mat
    dens = mat.get_nuclide_atom_densities()
    if not drop & set(dens):
        return mat
    out = openmc.Material(name=mat.name, temperature=mat.temperature)
    out.depletable = mat.depletable
    out.volume = mat.volume
    for n, v in dens.items():
        if n not in drop:
            out.add_nuclide(n, v, "ao")
    out.set_density("sum")
    return out


def trim_materials(per_asm: Mapping[str, list], dropped: Mapping[str, Iterable[str]],
                   protected: set[str]) -> dict[str, list]:
    """{assembly: [zone materials]} with each zone's listed nuclides left out."""
    return {a: [trim_material(z, set(dropped.get(z.name, ())), protected) for z in zones]
            for a, zones in per_asm.items()}
