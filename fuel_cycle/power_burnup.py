# fuel_cycle/power_burnup.py
"""
Power and burnup of the same assemblies, for a cycle run.

    python -m fuel_cycle.power_burnup runs/<run>                    # last cycle
    python -m fuel_cycle.power_burnup runs/<run> --cycle 12
    python -m fuel_cycle.power_burnup runs/<run> --assembly inner_fuel_q+1_r-2_c010
    python -m fuel_cycle.power_burnup runs/<run> --assembly q+1,r-2

Writes <run>/burnup/:
    cycle_NNN_power_burnup.png        scatter: every fuel assembly's cycle-average
                                      power (relative to the driver mean) against
                                      its end-of-cycle burnup
    cycle_NNN_axial_<assembly>.png    one assembly's axial layout: power and
                                      burnup of each axial zone

Power is cycle-average: the assembly's (or zone's) share of the cycle energy,
apportioned by heavy-metal atoms fissioned (fuel_cycle.burnup_map), over the
cycle length.  The axial chart's default assembly is the driver with the
highest end-of-cycle burnup.

Runs with axial depletion zones (axial_zones > 1) give exact zone values.  For
single-zone runs the split is estimated from the power_axial tally
(kappa-fission per axial bin), time-weighted over every depletion step the
assembly saw, regrouped into --zones zones (default 5); zone heavy metal is
taken as uniform at loading.  The figure says which.
"""
from __future__ import annotations

import argparse
import math
import re
from pathlib import Path

import numpy as np
import pandas as pd

from fuel_cycle.burnup_map import INK, MUTED, SEQ_RAMP, write_tables
from plot_axial_power import axial_statepoint

# Assembly-type colours: slots 1-4 of the dataviz reference palette (as plot_axial_power.py)
TYPE_COLOR = {"inner_fuel": "#257de0", "outer_fuel": "#f47230",
              "internal_blanket": "#00b894", "radial_blanket": "#f2a600"}
TYPE_LABEL = {"inner_fuel": "Inner driver", "outer_fuel": "Outer driver",
              "internal_blanket": "Internal blanket", "radial_blanket": "Radial blanket"}
BAR_COLOR = "#257de0"
GRID = "#e4e4e4"
STRUCT = "#d9d9d9"


def _style(ax, xlabel=None, ylabel=None):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(MUTED)
    ax.tick_params(colors=MUTED, labelcolor=INK, labelsize=8.5)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    if xlabel:
        ax.set_xlabel(xlabel, color=INK)
    if ylabel:
        ax.set_ylabel(ylabel, color=INK)


def _with_power(df: pd.DataFrame) -> pd.DataFrame:
    """Add power_mw (cycle-average) and rel_power (driver-assembly mean = 1)."""
    df = df.copy()
    df["power_mw"] = df["energy_mwd"] / df["cycle_days"]
    return df


# ---------------------------------------------------------------------------
# Scatter
# ---------------------------------------------------------------------------

def plot_scatter(asm: pd.DataFrame, cycle: int, out_png: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D

    c = _with_power(asm[asm["cycle"] == cycle])
    drivers = c[~c["assembly_type"].str.contains("blanket")]
    mean_mw = drivers["power_mw"].mean()
    c["rel_power"] = c["power_mw"] / mean_mw

    fig, ax = plt.subplots(figsize=(8.5, 6), dpi=150)
    types = [t for t in TYPE_COLOR if t in set(c["assembly_type"])]
    types += sorted(set(c["assembly_type"]) - set(types))
    for t in types:
        sub = c[c["assembly_type"] == t]
        color = TYPE_COLOR.get(t, MUTED)
        dis = sub["discharged"] == True   # noqa: E712  (None = unknown)
        ax.scatter(sub.loc[~dis, "rel_power"], sub.loc[~dis, "burnup_mwd_kg"], s=40,
                   facecolor=color, edgecolor="white", linewidth=0.8, zorder=3)
        ax.scatter(sub.loc[dis, "rel_power"], sub.loc[dis, "burnup_mwd_kg"], s=40,
                   facecolor="white", edgecolor=color, linewidth=1.6, zorder=3)

    # Direct labels on the two extremes only
    for idx, what in ((c["burnup_mwd_kg"].idxmax(), "peak burnup"), (c["rel_power"].idxmax(), "peak power")):
        r = c.loc[idx]
        ax.annotate(f"{what}: q{r.q:+d} r{r.r:+d}\n{r.rel_power:.2f}, {r.burnup_mwd_kg:.0f} MWd/kg",
                    (r.rel_power, r.burnup_mwd_kg), xytext=(-10, 0), textcoords="offset points",
                    fontsize=8, color=INK, va="center", ha="right")

    _style(ax, "Cycle-average assembly power / driver mean", "End-of-cycle burnup (MWd/kg HM)")
    ax.set_ylim(bottom=0)
    ax.set_xlim(left=0)
    handles = [Line2D([], [], marker="o", linestyle="", markersize=7, markerfacecolor=TYPE_COLOR.get(t, MUTED),
                      markeredgecolor="white", label=TYPE_LABEL.get(t, t)) for t in types]
    handles.append(Line2D([], [], marker="o", linestyle="", markersize=7, markerfacecolor="white",
                          markeredgecolor=MUTED, markeredgewidth=1.6, label="Discharged at end of cycle"))
    ax.legend(handles=handles, loc="upper left", frameon=False, fontsize=8.5, labelcolor=INK)
    days = c["cycle_days"].iloc[0]
    ax.set_title(f"{asm['run'].iloc[0]}: power and burnup by assembly, cycle {cycle} ({days:.0f} d)\n"
                 f"driver mean {mean_mw:.2f} MWth; burnup is cumulative over each assembly's residence",
                 color=INK, fontsize=10, loc="left")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, bbox_inches="tight", facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------------------
# Axial zones of one assembly
# ---------------------------------------------------------------------------

def _pick_assembly(asm: pd.DataFrame, cycle: int, spec: str | None) -> str:
    c = asm[asm["cycle"] == cycle]
    if spec is None:
        d = c[~c["assembly_type"].str.contains("blanket")]
        return d.loc[d["burnup_mwd_kg"].idxmax(), "assembly"]
    if spec in set(c["assembly"]):
        return spec
    m = re.fullmatch(r"q([+-]?\d+),\s*r([+-]?\d+)", spec)
    if m:
        hit = c[(c.q == int(m[1])) & (c.r == int(m[2]))]
        if len(hit):
            return hit["assembly"].iloc[0]
    raise SystemExit(f"assembly {spec!r} not in core in cycle {cycle}")


def _zone_rows_exact(zones: pd.DataFrame, assembly: str, cycle: int) -> pd.DataFrame:
    z = zones[(zones["assembly"] == assembly) & (zones["cycle"] == cycle)]
    return _with_power(z)[["zone", "power_mw", "burnup_mwd_kg"]].sort_values("zone")


def _axial_share(run: Path, cycle: int, material: str, n_zones: int) -> np.ndarray | None:
    """Time-weighted kappa-fission share per axial zone of one material over a cycle."""
    import openmc
    import openmc.deplete

    d = run / f"cycle_{cycle:03d}"
    times = openmc.deplete.Results(str(d / "depletion_results.h5")).get_times(time_units="d")
    acc = None
    for i, dt in enumerate(np.diff(times)):
        sp_path = d / f"openmc_simulation_n{i}.h5"
        if not sp_path.exists():
            return None
        with openmc.StatePoint(str(axial_statepoint(sp_path))) as sp:
            try:
                t = sp.get_tally(name="power_axial")
            except LookupError:
                return None
            mat_filter = next(f for f in t.filters if isinstance(f, openmc.MaterialFilter))
            ids = {m.name: m.id for m in sp.summary.materials}
            n_bins = len(t.mean) // len(mat_filter.bins)
            row = list(mat_filter.bins).index(ids[material])
            prof = t.mean[:, 0, 0].reshape(len(mat_filter.bins), n_bins)[row]
        if n_bins % n_zones:
            raise SystemExit(f"power_axial has {n_bins} bins; --zones must divide it")
        e = dt * prof.reshape(n_zones, -1).sum(axis=1)
        acc = e if acc is None else acc + e
    return acc / acc.sum()


def _zone_rows_estimated(run: Path, asm: pd.DataFrame, assembly: str, cycle: int,
                         n_zones: int) -> pd.DataFrame | None:
    hist = asm[(asm["assembly"] == assembly) & (asm["cycle"] <= cycle)].sort_values("cycle")
    zone_energy = np.zeros(n_zones)
    for r in hist.itertuples():
        share = _axial_share(run, int(r.cycle), assembly, n_zones)
        if share is None:
            return None
        e = r.energy_mwd * share
        zone_energy += e
        if r.cycle == cycle:
            power = e / r.cycle_days
    hm_zone = hist["hm_loaded_kg"].iloc[-1] / n_zones
    return pd.DataFrame({"zone": range(n_zones), "power_mw": power,
                         "burnup_mwd_kg": zone_energy / hm_zone})


def plot_axial(rows: pd.DataFrame, info: pd.Series, height_cm: float, estimated: bool,
               out_png: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap, Normalize
    from matplotlib.patches import Rectangle

    n = len(rows)
    dz = height_cm / n
    centers = -height_cm / 2 + dz * (np.arange(n) + 0.5)
    plen_lo, plen_hi = 0.18 * height_cm, 0.30 * height_cm   # schematic only, not to scale

    fig, (ax0, ax1, ax2) = plt.subplots(1, 3, figsize=(10.5, 6.4), dpi=150, sharey=True,
                                        gridspec_kw={"width_ratios": [1.15, 1, 1], "wspace": 0.08})
    cmap = LinearSegmentedColormap.from_list("seq_blue", SEQ_RAMP)
    norm = Normalize(0.0, max(rows["burnup_mwd_kg"].max(), 1e-9))

    # Schematic: duct column, fuel zones shaded by burnup, plenum stubs
    w = 1.0
    ax0.add_patch(Rectangle((0, -height_cm / 2 - plen_lo), w, plen_lo, facecolor=STRUCT, edgecolor="white"))
    ax0.add_patch(Rectangle((0, height_cm / 2), w, plen_hi, facecolor=STRUCT, edgecolor="white"))
    ax0.text(w / 2, -height_cm / 2 - plen_lo / 2, "lower structure", ha="center", va="center",
             fontsize=7.5, color=MUTED)
    ax0.text(w / 2, height_cm / 2 + plen_hi / 2, "gas plenum / upper structure", ha="center",
             va="center", fontsize=7.5, color=MUTED)
    for r, zc in zip(rows.itertuples(), centers):
        val = norm(r.burnup_mwd_kg)
        ax0.add_patch(Rectangle((0, zc - dz / 2), w, dz, facecolor=cmap(val), edgecolor="white", linewidth=2))
        ax0.text(w / 2, zc, f"zone {r.zone}\n{r.power_mw:.3f} MW\n{r.burnup_mwd_kg:.1f} MWd/kg",
                 ha="center", va="center", fontsize=8, color="white" if val > 0.55 else INK)
    ax0.set_xlim(-0.05, w + 0.05)
    ax0.set_ylim(-height_cm / 2 - plen_lo, height_cm / 2 + plen_hi)
    ax0.set_xticks([])
    for side in ("top", "right", "bottom"):
        ax0.spines[side].set_visible(False)
    ax0.spines["left"].set_color(MUTED)
    ax0.tick_params(colors=MUTED, labelcolor=INK, labelsize=8.5)
    ax0.set_ylabel("Height from core midplane (cm)", color=INK)
    ax0.set_title("Assembly", color=INK, fontsize=10, loc="left")

    for ax, col, label, fmt in ((ax1, "power_mw", "Cycle-average power (MWth)", "{:.3f}"),
                                (ax2, "burnup_mwd_kg", "End-of-cycle burnup (MWd/kg HM)", "{:.1f}")):
        ax.barh(centers, rows[col], height=dz * 0.86, color=BAR_COLOR, zorder=3)
        for zc, v in zip(centers, rows[col]):
            ax.text(v, zc, " " + fmt.format(v), va="center", ha="left", fontsize=8, color=INK)
        _style(ax, label)
        ax.grid(axis="y", visible=False)
        ax.set_xlim(0, rows[col].max() * 1.25)
        ax.tick_params(axis="y", left=False)
        ax.spines["left"].set_visible(False)
        ax.set_title(label.split(" (")[0], color=INK, fontsize=10, loc="left")
        peak = rows[col].max() / rows[col].mean()
        ax.text(0.98, 0.02, f"peak / mean {peak:.2f}", transform=ax.transAxes, ha="right",
                fontsize=8, color=MUTED)

    how = (f"Zone values estimated: single depletion zone per assembly, split by the time-weighted "
           f"power_axial tally into {n} equal zones (HM taken uniform at loading)."
           if estimated else f"{n} axial depletion zones, each its own depletable material.")
    fig.suptitle(f"{info['run']}: {info['assembly']}  ({TYPE_LABEL.get(info['assembly_type'], info['assembly_type'])}, "
                 f"q{info['q']:+d} r{info['r']:+d})\ncycle {info['cycle']}, in core "
                 f"{info['cycles_in_core']} cycle(s); assembly {info['energy_mwd'] / info['cycle_days']:.2f} MWth, "
                 f"{info['burnup_mwd_kg']:.1f} MWd/kg",
                 x=0.07, ha="left", color=INK, fontsize=10.5)
    fig.text(0.07, -0.01, how + "  Plenum lengths are schematic.", fontsize=8, color=MUTED)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def _active_height(run: Path) -> float:
    """Active height from a cycle's geometry (the zone planes span it)."""
    import xml.etree.ElementTree as ET
    d = sorted(run.glob("cycle_*"))[0]
    root = ET.parse(d / "geometry.xml").getroot()
    names = {c.get("name"): c.get("region") for c in root.iter("cell")}
    surf = {s.get("id"): s for s in root.iter("surface")}
    region = names["active_core"].split()
    zs = sorted(float(surf[tok.lstrip("+-")].get("coeffs"))
                for tok in region if surf[tok.lstrip("+-")].get("type") == "z-plane")
    return zs[-1] - zs[0]


def main():
    ap = argparse.ArgumentParser(description="Power vs burnup scatter and one assembly's axial zones.")
    ap.add_argument("run_dir")
    ap.add_argument("--cycle", type=int, help="cycle (default: last)")
    ap.add_argument("--assembly", help="assembly name or 'q<q>,r<r>' (default: peak-burnup driver)")
    ap.add_argument("--zones", type=int, default=5,
                    help="zones for the estimated split of single-zone runs (default 5)")
    opts = ap.parse_args()

    run = Path(opts.run_dir)
    asm, zones = write_tables(run)
    cycle = int(asm["cycle"].max()) if opts.cycle is None else opts.cycle
    out = run / "burnup"

    png = out / f"cycle_{cycle:03d}_power_burnup.png"
    plot_scatter(asm, cycle, png)
    print(f"  wrote {png}")

    name = _pick_assembly(asm, cycle, opts.assembly)
    info = asm[(asm["assembly"] == name) & (asm["cycle"] == cycle)].iloc[0].copy()
    info["run"] = asm["run"].iloc[0]
    exact = zones["zone"].max() > 0
    rows = (_zone_rows_exact(zones, name, cycle) if exact
            else _zone_rows_estimated(run, asm, name, cycle, opts.zones))
    if rows is None:
        print("  no axial chart: this single-zone run lacks the power_axial tally "
              "(runs before 2026-11-29); rerun with --axial-zones 5")
        return
    png = out / f"cycle_{cycle:03d}_axial_{name}.png"
    plot_axial(rows.reset_index(drop=True), info, _active_height(run), not exact, png)
    print(f"  wrote {png}")


if __name__ == "__main__":
    main()
