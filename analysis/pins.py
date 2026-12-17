"""Pin-level (Tier-3) runs: their smeared twins, the pin/smeared search bias, axial-zone detail.

Pin-level cycle runs (`--pins`, model_detail.json pin_level) search on a smeared copy of the
core and take the measured pin-vs-smeared k bias off the target (CycleRunner._search_bias).
Their depletable materials are split into axial zones named `<assembly>_z<k>` (k = 0 bottom).
"""
from __future__ import annotations

import re
from typing import Optional

import h5py
import numpy as np
import pandas as pd

from analysis import runs

ZONE_RE = re.compile(r"_z(\d+)$")


def pin_runs() -> pd.DataFrame:
    """list_runs() rows of the pin-level cycle runs, each with its best smeared twin."""
    cat = runs.list_runs(kinds=("cycle",))
    pins = cat[cat["pins"] & ~cat["run"].str.startswith("_")].copy()        # _* = scratch smoke runs
    pins["smeared_twin"] = [smeared_twin(r, cat) for r in pins["run"]]
    return pins


def smeared_twin(run, cat: Optional[pd.DataFrame] = None) -> Optional[str]:
    """
    The smeared (not pin-level) cycle run of the same loadout that best matches `run`:
    same rods and shuffle first, then most cycles finished.  None if there is no such run.
    """
    cat = runs.list_runs(kinds=("cycle",)) if cat is None else cat
    me = cat[cat["run"] == runs.run_path(run).name]
    if me.empty:
        return None
    me = me.iloc[0]
    loadout = me["loadout"] or runs.run_path(run).name.split("__")[0]
    c = cat[~cat["pins"] & (cat["run"].str.split("__").str[0] == loadout)].copy()
    c = c[~c["run"].str.contains("gpusearch|rrtest|rrflux|gpudep|kt1", regex=True)]
    if c.empty:
        return None
    c["score"] = ((c["rods"] == me["rods"]) * 4
                  + ((c["shuffle"].fillna("in_place")) == (me["shuffle"] or "in_place")) * 2)
    c = c.sort_values(["score", "cycles_done"], ascending=False)
    return c.iloc[0]["run"]


def search_bias(run) -> pd.DataFrame:
    """
    Per cycle: pin-model BOEC k, the smeared search's prediction for it, the measured bias
    (pcm) and the bias the runner applied to the *next* reload search (mean of the last 3),
    exactly as CycleRunner._search_bias pairs them.
    """
    rec = runs.cycle_records(run)
    if rec.empty:
        return rec
    rows, seen = [], []
    prev = None
    for _, b in rec.iterrows():
        pred, src = np.nan, None
        if pd.notna(b.get("boec_search_keff", np.nan)):
            pred, src = b["boec_search_keff"], "rod search at BOC"
        elif prev is not None and pd.notna(prev.get("predicted_boec_keff", np.nan)) \
                and prev.get("search_model") == "smeared":
            pred, src = prev["predicted_boec_keff"], "previous reload search"
        bias = (b["boec_keff"] - pred) * 1e5 if pd.notna(pred) else np.nan
        if pd.notna(bias):
            seen.append(bias)
        rows.append(dict(cycle=int(b["cycle"]), boec_keff=b["boec_keff"],
                         boec_keff_unc=b.get("boec_keff_unc", np.nan), smeared_prediction=pred,
                         source=src, bias_pcm=bias, unc_pcm=b.get("boec_keff_unc", np.nan) * 1e5,
                         applied_next_pcm=np.mean(seen[-3:]) if seen else np.nan))
        prev = b
    df = pd.DataFrame(rows)
    df.insert(0, "run", runs.run_path(run).name)
    return df


def zone_burnup(run) -> pd.DataFrame:
    """
    burnup_zones.parquet with each axial zone's cycle burnup relative to its assembly's mean
    (`axial_factor`), drivers only.
    """
    bz = runs.burnup_zones(run)
    if bz.empty:
        return bz
    bz = bz[bz["assembly_type"].isin(["inner_fuel", "outer_fuel"])].copy()
    key = ["cycle", "assembly"]
    bz["axial_factor"] = bz["burnup_cycle_mwd_kg"] / bz.groupby(key)["burnup_cycle_mwd_kg"].transform("mean")
    return bz


def axial_peaking(run) -> pd.DataFrame:
    """Per cycle and assembly: mean and peak-zone burnup (MWd/kg), peak/mean, which zone peaks."""
    bz = zone_burnup(run)
    if bz.empty:
        return bz
    g = bz.groupby(["cycle", "assembly", "assembly_type", "q", "r"])
    out = g.agg(mean_bu=("burnup_mwd_kg", "mean"), peak_bu=("burnup_mwd_kg", "max"),
                mean_cycle_bu=("burnup_cycle_mwd_kg", "mean"), peak_cycle_bu=("burnup_cycle_mwd_kg", "max"),
                discharged=("discharged", "first"), cycles_in_core=("cycles_in_core", "first")).reset_index()
    out["peak_zone"] = g.apply(lambda s: int(s.loc[s["burnup_mwd_kg"].idxmax(), "zone"]),
                               include_groups=False).to_numpy()
    out["axial_peaking"] = out["peak_bu"] / out["mean_bu"]
    return out


def axial_inventory(run, nuclides, cycle: int) -> pd.DataFrame:
    """kg of `nuclides` summed over the drivers' axial zone k at every step of one cycle."""
    import openmc.data
    N_A = 6.02214076e23
    f = runs.run_path(run) / f"cycle_{cycle:03d}" / "depletion_results.h5"
    if not f.exists():
        return pd.DataFrame()
    names = runs.material_names(f.parent)
    rows = []
    with h5py.File(f, "r") as h:
        t = h["time"][:, 0] / 86400.0
        mats = sorted(h["materials"], key=lambda m: h["materials"][m].attrs["index"])
        idx = {n: int(h["nuclides"][n].attrs["atom number index"]) for n in nuclides
               if n in h["nuclides"] and "atom number index" in h["nuclides"][n].attrs}
        if not idx:
            return pd.DataFrame()
        cols = sorted(idx.values())
        num = h["number"][:, :, cols]
    zone, driver = [], []
    for m in mats:
        nm = names.get(m) or ""
        z = ZONE_RE.search(nm)
        zone.append(int(z.group(1)) if z else -1)
        driver.append(nm.startswith(("inner_fuel", "outer_fuel")))
    zone, driver = np.array(zone), np.array(driver)
    for nuc, j in idx.items():
        a = num[:, :, cols.index(j)] * openmc.data.atomic_mass(nuc) / N_A / 1000.0
        for k in sorted(set(zone[driver]) - {-1}):
            tot = a[:, driver & (zone == k)].sum(axis=1)
            for i in range(len(t)):
                rows.append(dict(cycle=cycle, step=i, time_days=t[i], nuclide=nuc, zone=k, kg=tot[i]))
    return pd.DataFrame(rows)
