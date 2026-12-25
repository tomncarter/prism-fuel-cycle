"""How well the control bank was placed: each step's k-eff against the rod target, and what that means in cm.

Before every depletion step the runner searches the bank position that should give k = rod_k_target
(cycle_NNN/rod_program.json); the step's own transport then says what k that position really gave.

  steps(run)      one row per step: error_pcm = (k - target), split exactly into
                    search_pcm   the search stopped here: its accepted k minus its own target (tolerance: 100 pcm or 2 sigma)
                    offset_pcm   the depletion model read a different k at this position than the search model plus the
                                 correction applied for that; carries the statistical noise of both transports
                  held = the bank was in control.  Not held: `withdrawn` (bank fully out, k below target: the core is
                  short of reactivity) or `inserted`; those are not placement errors.
                  off_cm = how far the bank tip sat from where it should have been, + = too far out
  end_of_cycle(run)  k at each cycle's end, with the bank still where the last step left it
  summary(run)    one row of statistics over the held steps
  worth(run)      bank worth used for off_cm

off_cm is approximate: the worth curve's shape is measured once (SHAPE: breakeven startup core, rod_worth 2026-12, natural
B4C) and scaled to the bank worth of the run's own startup core (loading_check with the same loadout and B-10 enrichment,
else the breakeven core's).  Worth changes somewhat with burnup; that is ignored.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from analysis import RUNS
from analysis.runs import _json, config, cycle_dirs, cycle_records, list_runs, run_path

TOLERANCE_PCM = 200.0                       # T1.2 (a): fuel_cycle.eoc_margin.STEP_TOL_PCM
FALLBACK = "prism_breakeven_k103_rods"
# insertion -> share of bank worth (runs/prism_breakeven_k103_rods__rod_worth__quick/worth.csv, about +-0.03 each)
SHAPE = ((0.0, 0.25, 0.5, 0.75, 1.0), (0.0, 0.190, 0.439, 0.800, 1.0))


def placement_runs() -> pd.DataFrame:
    """list_runs() rows of the runs with rod-programme steps: newest first."""
    cat = list_runs(kinds=("cycle",))
    cat = cat[~cat["run"].str.startswith("_")]
    has = [any((_json(d / "rod_program.json") or {}).get("steps") for d in cycle_dirs(r)) for r in cat["run"]]
    return cat[has].sort_values("last_write", ascending=False).reset_index(drop=True)


# ------------------------------------------------------------------ worth

@lru_cache(maxsize=256)
def _b10(materials_xml: str) -> float | None:
    """B-10 atom fraction of the control rods' B4C (`b4c_control`; plain `b4c` is the old solid rod, unused here)."""
    try:
        text = Path(materials_xml).read_text()
    except OSError:
        return None
    for m in re.findall(r"<material\b.*?</material>", text, re.S):
        if re.search(r'^<material\b[^>]*\bname="b4c_control"', m):
            ao = {}
            for tag in re.findall(r"<nuclide\b[^>]*>", m):
                a = dict(re.findall(r'\b(name|ao|wo)="([^"]*)"', tag))
                if a.get("name") in ("B10", "B11"):
                    ao[a["name"]] = float(a.get("ao", "nan"))
            if len(ao) == 2:
                return ao["B10"] / (ao["B10"] + ao["B11"])
    return None


@lru_cache(maxsize=1)
def _checks() -> list[dict]:
    out = []
    for p in sorted(RUNS.glob("loading_check__*/check.json")):
        d = _json(p) or {}
        if d.get("k_bank_in") and d.get("k_bank_out_search"):
            kin, kout = d["k_bank_in"][0], d["k_bank_out_search"][0]
            out.append(dict(name=p.parent.name, loadout=Path(d["loadout"]).stem, b10=_b10(str(p.parent / "cycle_000/materials.xml")),
                            pcm=(1 / kin - 1 / kout) * 1e5))
    return out


def worth(run) -> dict | None:
    """{pcm, source, own}: the bank's worth fully in vs out; own = measured on this run's startup core."""
    d = run_path(run)
    loadout = Path(config(run).get("loadout") or d.name.split("__")[0]).stem
    first = next(iter(cycle_dirs(run)), None)
    b10 = _b10(str(first / "materials.xml")) if first else None
    if b10 is None:
        return None
    same = [c for c in _checks() if c["b10"] is not None and abs(c["b10"] - b10) < 0.02]
    for name in (loadout, FALLBACK):
        for c in same:
            if c["loadout"] == name:
                return dict(pcm=c["pcm"], source=c["name"], own=name == loadout, b10=b10)
    return None


def _fraction(insertion):
    from scipy.interpolate import PchipInterpolator
    return PchipInterpolator(*SHAPE)(insertion)


def needed_insertion(insertion, error_pcm, worth_pcm: float):
    """Insertion that would have given the target; NaN when the bank could not reach it."""
    x = np.linspace(0, 1, 2001)
    want = _fraction(np.asarray(insertion, float)) + np.asarray(error_pcm, float) / worth_pcm
    return np.interp(want, _fraction(x), x, left=np.nan, right=np.nan)


# ------------------------------------------------------------------ steps

def _height(run) -> float:
    from analysis.solid import _loadout
    from geometry.params import Prism3D
    loaded = _loadout(run)
    return loaded[2] if loaded else Prism3D().active_height_cm


def steps(run) -> pd.DataFrame:
    rows, start = [], 0.0
    for d in cycle_dirs(run):
        doc = _json(d / "rod_program.json") or {}
        target, day = doc.get("rod_k_target", 1.0), 0.0
        for s in doc.get("steps", []):
            if s.get("k"):
                rows.append(dict(cycle=int(d.name[-3:]), step=s["step"], day=day, run_day=start + day, days=s["days"],
                                 insertion=s["insertion"], status=s["status"], held=s["status"] in ("converged", "noise"),
                                 k=s["k"], k_unc=s["k_unc"], target=target, error_pcm=(s["k"] - target) * 1e5,
                                 error_sd=s["k_unc"] * 1e5, search_pcm=(s["k_search"] - s["search_target"]) * 1e5,
                                 noise_pcm=1e5 * np.hypot(s["k_unc"], s["k_search_unc"])))
            day += s["days"]
        start += day
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["offset_pcm"] = df["error_pcm"] - df["search_pcm"]
    df["within"] = df["error_pcm"].abs() <= TOLERANCE_PCM
    w = worth(run)
    height = _height(run)
    df["off_cm"] = np.nan
    if w:
        need = needed_insertion(df["insertion"], 1e5 * (1 / df["target"] - 1 / df["k"]), w["pcm"])
        df["off_cm"] = np.where(df["held"], (need - df["insertion"]) * height, np.nan)
    return df


def end_of_cycle(run) -> pd.DataFrame:
    rec, st = cycle_records(run), steps(run)
    if rec.empty or st.empty:
        return pd.DataFrame()
    last = st.sort_values("step").groupby("cycle").last()
    rec = rec[rec["cycle"].isin(last.index)]
    at = last.loc[rec["cycle"]]
    return pd.DataFrame(dict(cycle=rec["cycle"].to_numpy(), run_day=(at["run_day"] + at["days"]).to_numpy(),
                             insertion=at["insertion"].to_numpy(),
                             error_pcm=(rec["eoec_keff"].to_numpy() - at["target"].to_numpy()) * 1e5,
                             error_sd=rec["eoec_keff_unc"].to_numpy() * 1e5))


def summary(run) -> dict | None:
    df = steps(run)
    h = df[df["held"]] if not df.empty else df
    if h.empty:
        return None
    worst = h.loc[h["error_pcm"].abs().idxmax()]
    rms = lambda x: float(np.sqrt(np.mean(np.square(x))))
    return dict(run=run_path(run).name, steps=len(h), bank_out=int((~df["held"]).sum()), mean_pcm=h["error_pcm"].mean(),
                sd_pcm=h["error_pcm"].std(), rms_pcm=rms(h["error_pcm"]), within_pct=100 * h["within"].mean(),
                worst_pcm=worst["error_pcm"], worst_at=f"cycle {worst['cycle']}, step {worst['step']}",
                search_mean=h["search_pcm"].mean(), search_sd=h["search_pcm"].std(),
                offset_mean=h["offset_pcm"].mean(), offset_sd=h["offset_pcm"].std(), noise_pcm=rms(h["noise_pcm"]),
                median_cm=h["off_cm"].abs().median(), worst_cm=h["off_cm"].abs().max())
