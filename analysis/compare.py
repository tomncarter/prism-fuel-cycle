"""Side-by-side checks of two runs of the same core (e.g. CPU direct vs GPU hybrid depletion)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.runs import inventory, step_keff

ACTINIDES = ["U234", "U235", "U236", "U238", "Np237", "Pu238", "Pu239", "Pu240", "Pu241", "Pu242",
             "Am241", "Am242_m1", "Am243", "Cm242", "Cm244"]
FISSION_PRODUCTS = ["Xe135", "Sm149", "Cs137", "Sr90", "Nd148"]


def keff_diff(ref, test) -> pd.DataFrame:
    """Per-step k of two runs, difference in pcm and in combined sigma."""
    a, b = step_keff(ref), step_keff(test)
    m = a.merge(b, on=["cycle", "step"], suffixes=("_ref", "_test"))
    m["time_days"] = m["time_days_ref"]
    m["diff_pcm"] = (m["keff_test"] - m["keff_ref"]) * 1e5
    m["sigma_pcm"] = np.hypot(m["keff_unc_ref"], m["keff_unc_test"]) * 1e5
    m["n_sigma"] = m["diff_pcm"] / m["sigma_pcm"]
    return m


def inventory_diff(ref, test, nuclides=ACTINIDES, cycle=None) -> pd.DataFrame:
    """Core inventory of each nuclide in both runs at every step, and the relative difference."""
    a = inventory(ref, nuclides, cycle=cycle)
    b = inventory(test, nuclides, cycle=cycle)
    m = a.merge(b, on=["cycle", "step", "nuclide", "zone"], suffixes=("_ref", "_test"))
    m["time_days"] = m["time_days_ref"]
    m["diff_pct"] = np.where(m["kg_ref"] > 0, 100 * (m["kg_test"] / m["kg_ref"] - 1), np.nan)
    return m


def eoc_table(inv: pd.DataFrame) -> pd.DataFrame:
    """Last step of each cycle: kg in both runs and the % difference, one row per nuclide."""
    last = inv[inv["step"] == inv.groupby("cycle")["step"].transform("max")]
    return (last[["cycle", "nuclide", "kg_ref", "kg_test", "diff_pct"]]
            .sort_values(["cycle", "diff_pct"], key=lambda s: s.abs() if s.name == "diff_pct" else s,
                         ascending=[True, False])
            .reset_index(drop=True))
