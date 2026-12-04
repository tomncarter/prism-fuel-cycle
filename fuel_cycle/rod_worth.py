# fuel_cycle/rod_worth.py
"""
Rod worth curves: k-eff of the fresh (BOC) core against absorber insertion.

    python -m fuel_cycle.rod_worth core_loadouts/prism_breakeven_k103_rods.json
    python -m fuel_cycle.rod_worth <loadout> --types control --insertions 0,0.1,0.2,0.5,1 --profile quick
    python -m fuel_cycle.rod_worth <loadout> --bank            # all listed types moved together

Each assembly type with an "absorber" entry (geometry/absorbers.py) is a bank:
every assembly of that type sits at the same insertion, set by the translation
of its moving part.  By default each bank is driven separately with the others
at their loadout insertion; --bank drives them together.  Transport only, on
the Tier-1 model (build_model).

Writes runs/<loadout>__rod_worth[__<profile>]/:
    worth.csv    bank, insertion, k, k_unc, worth_pcm, worth_unc_pcm
    worth.png    integral worth curves
    <bank>_<insertion>/   the OpenMC run for each point (reused if present)

Worth is the reactivity removed relative to the same bank fully withdrawn:
rho = 1e5 (1/k - 1/k_out), positive when the rods remove reactivity.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
from pathlib import Path

import openmc
import pandas as pd

from build_prism_core import RUN_PROFILES, _working_dir, build_model

INK, MUTED, GRID = "#1f1f1f", "#6b6b6b", "#e4e4e4"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600"]   # dataviz reference slots 1-4


def _point(doc: dict, banks: list[str], insertion: float, run: Path, tag: str, profile: str):
    d = (run / f"{tag}_{insertion:.3f}").resolve()
    sp_files = sorted(d.glob("statepoint.*.h5"))
    if not sp_files:
        d.mkdir(parents=True, exist_ok=True)
        trial = copy.deepcopy(doc)
        for b in banks:
            trial["assembly_types"][b]["insertion"] = insertion
        path = d / "loadout.json"
        path.write_text(json.dumps(trial, indent=2))
        with _working_dir(str(d)):   # build_model drops its plots/CSV in cwd
            model = build_model(str(path), profile=profile)
        sp_files = [Path(model.run(cwd=str(d)))]
    with openmc.StatePoint(str(sp_files[-1])) as sp:
        k = sp.keff
    print(f"  {tag:>24s}  insertion {insertion:5.3f}  k = {k.n:.5f} ± {k.s:.5f}")
    return k.n, k.s


def plot(df: pd.DataFrame, title: str, out_png: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(8, 5.2), dpi=150)
    for color, (bank, g) in zip(SERIES, df.groupby("bank", sort=False)):
        g = g.sort_values("insertion")
        ax.errorbar(g["insertion"], g["worth_pcm"], yerr=2 * g["worth_unc_pcm"], color=color,
                    linewidth=2, marker="o", markersize=6, markeredgecolor="white", capsize=0,
                    elinewidth=1, label=bank)
        last = g.iloc[-1]
        ax.annotate(f"{bank}\n{last.worth_pcm:,.0f} pcm", (last.insertion, last.worth_pcm),
                    xytext=(8, 0), textcoords="offset points", va="center", fontsize=8.5, color=INK)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(MUTED)
    ax.tick_params(colors=MUTED, labelcolor=INK, labelsize=8.5)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.set_xlim(0, 1.18)
    ax.set_xlabel("Insertion (fraction of active height covered by B4C)", color=INK)
    ax.set_ylabel("Integral worth (pcm)", color=INK)
    ax.legend(loc="upper left", frameon=False, fontsize=8.5, labelcolor=INK)
    ax.set_title(title + "\nerror bars 2σ; worth = 1e5 (1/k − 1/k_withdrawn)",
                 color=INK, fontsize=10, loc="left")
    fig.savefig(out_png, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description="Rod worth vs insertion (transport only, BOC).")
    ap.add_argument("loadout")
    ap.add_argument("--types", help="comma-separated absorber types (default: every type with an absorber)")
    ap.add_argument("--insertions", default="0,0.2,0.4,0.6,0.8,1.0")
    ap.add_argument("--bank", action="store_true", help="move the listed types together")
    ap.add_argument("--profile", choices=RUN_PROFILES, default="quick")
    ap.add_argument("--run-dir")
    opts = ap.parse_args()

    loadout = os.path.abspath(opts.loadout)
    doc = json.loads(Path(loadout).read_text())
    absorbers = [t for t, at in doc["assembly_types"].items() if "absorber" in at]
    types = opts.types.split(",") if opts.types else absorbers
    bad = [t for t in types if t not in absorbers]
    if not types or bad:
        raise SystemExit(f"no absorber types to move (asked {types}; loadout has {absorbers})")
    insertions = sorted({0.0, *(float(x) for x in opts.insertions.split(","))})

    name = Path(loadout).stem
    run = Path(opts.run_dir or (f"runs/{name}__rod_worth" if opts.profile == "standard"
                                else f"runs/{name}__rod_worth__{opts.profile}"))
    run.mkdir(parents=True, exist_ok=True)
    groups = {"+".join(types): types} if opts.bank else {t: [t] for t in types}

    rows = []
    for tag, banks in groups.items():
        pts = [(x, *_point(doc, banks, x, run, tag, opts.profile)) for x in insertions]
        k0, s0 = pts[0][1], pts[0][2]
        for x, k, s in pts:
            rows.append(dict(bank=tag, insertion=x, k=k, k_unc=s,
                             worth_pcm=1e5 * (1 / k - 1 / k0),   # positive = reactivity removed
                             worth_unc_pcm=0.0 if x == 0 else 1e5 * math.hypot(s0 / k0 ** 2, s / k ** 2)))
    df = pd.DataFrame(rows)
    df.to_csv(run / "worth.csv", index=False)
    plot(df, f"{name}: rod worth at BOC ({opts.profile})", run / "worth.png")
    print(df.to_string(index=False, float_format=lambda v: f"{v:.5g}"))
    print(f"  wrote {run / 'worth.csv'}, {run / 'worth.png'}")


if __name__ == "__main__":
    main()
