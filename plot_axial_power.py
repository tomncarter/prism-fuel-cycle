"""
Axial power distribution from the `power_axial` tally.

    python plot_axial_power.py runs/prism_breeder_alt__quick
    python plot_axial_power.py runs/prism_breeder_k103__cycles__cycle            # last cycle
    python plot_axial_power.py runs/prism_breeder_k103__cycles__cycle --cycle 5
    python plot_axial_power.py runs/a runs/b --out figures/axial                 # several runs

Writes <out>/<run>[_cNNN]_axial_zones.png: relative axial power per zone
(inner/outer driver, internal/radial blanket) at the first statepoint, each zone
normalised to its own mean, so the curves compare shape; the legend gives each
zone's axial peaking factor Fz = peak / mean and its share of core power.

Depletion and cycle runs (openmc_simulation_n*.h5) also get
<run>[_cNNN]_axial_steps.png: the driver-fuel shape at up to 5 depletion steps (BOC to EOC).

The tally is kappa-fission in AXIAL_BINS equal bins over the active height, for
each Tier-1 zone cell (build_model) or each assembly material
(build_model_per_assembly), summed here by zone.  Runs made before the tally
was added have no power_axial and are skipped with a message.  GPU depletion runs
(__gpudep) score it in a CPU companion run, openmc_axial_n{i}.h5 beside
openmc_simulation_n{i}.h5 (axial_statepoint picks it).
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import numpy as np
import openmc

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# Zones in fixed order; colours are slots 1-4 of the dataviz reference palette
# (validated as adjacent series on a light surface) and follow the zone.
ZONES = ["inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket"]
ZONE_LABEL = {"inner_fuel": "Inner driver", "outer_fuel": "Outer driver",
              "internal_blanket": "Internal blanket", "radial_blanket": "Radial blanket"}
ZONE_COLOR = {"inner_fuel": "#257de0", "outer_fuel": "#f47230",
              "internal_blanket": "#00b894", "radial_blanket": "#f2a600"}
DRIVERS = ("inner_fuel", "outer_fuel")
# Sequential single-hue ramp (fuel_cycle.burnup_map), light -> dark for time
SEQ_RAMP = ["#9ec5f4", "#6da7ec", "#3987e5", "#256abf", "#184f95", "#0d366b"]
INK, MUTED, GRID = "#1f1f1f", "#6b6b6b", "#e4e4e4"
MAX_STEP_LINES = 5
SIM_RE = re.compile(r"openmc_simulation_n(\d+)\.h5$")


def _zone(name: str | None) -> str | None:
    for z in ZONES:
        if name and name.startswith(z):
            return z
    return None


def axial_statepoint(sp_path: Path) -> Path:
    """The file holding sp_path's power_axial tally: its GPU-run companion
    openmc_axial_n{i}.h5 when there is one, else sp_path itself."""
    sp_path = Path(sp_path)
    m = SIM_RE.search(sp_path.name)
    if m:
        companion = sp_path.with_name(f"openmc_axial_n{m.group(1)}.h5")
        if companion.exists():
            return companion
    return sp_path


def axial_by_zone(sp_path: Path) -> tuple[np.ndarray, dict[str, tuple[np.ndarray, np.ndarray]]] | None:
    """Return (z bin edges in cm, {zone: (power, std)}) or None if the tally is absent."""
    with openmc.StatePoint(str(axial_statepoint(sp_path))) as sp:
        try:
            t = sp.get_tally(name="power_axial")
        except LookupError:
            return None
        zone_filter = next(f for f in t.filters if not isinstance(f, openmc.MeshFilter))
        mesh = next(f for f in t.filters if isinstance(f, openmc.MeshFilter)).mesh
        nz = mesh.dimension[2]
        edges = np.linspace(mesh.lower_left[2], mesh.upper_right[2], nz + 1)
        # Filter order is (zone, mesh); with a 1x1xNz mesh the mesh index is z.
        mean = t.mean[:, 0, 0].reshape(len(zone_filter.bins), nz)
        var = t.std_dev[:, 0, 0].reshape(len(zone_filter.bins), nz) ** 2
        s = sp.summary
        if isinstance(zone_filter, openmc.CellFilter):
            lookup = s.geometry.get_all_cells()
        else:
            lookup = {m.id: m for m in s.materials}
        out: dict[str, list[np.ndarray]] = {}
        for i, b in enumerate(zone_filter.bins):
            z = _zone(lookup[int(b)].name)
            if z is None:
                continue
            acc = out.setdefault(z, [np.zeros(nz), np.zeros(nz)])
            acc[0] += mean[i]
            acc[1] += var[i]
    return edges, {z: (m, np.sqrt(v)) for z, (m, v) in out.items() if m.sum() > 0}


def _style(ax, xlabel):
    ax.set_xlabel(xlabel, color=INK)
    ax.set_ylabel("Height above core midplane (cm)", color=INK)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(MUTED)
    ax.tick_params(colors=MUTED)
    ax.axvline(1.0, color=MUTED, linewidth=0.8, linestyle=":")


def plot_zones(edges, zones, title, out_png: Path) -> None:
    zc = 0.5 * (edges[:-1] + edges[1:])
    total = sum(m.sum() for m, _ in zones.values())
    fig, ax = plt.subplots(figsize=(6.4, 6.0))
    for z in ZONES:
        if z not in zones:
            continue
        m, s = zones[z]
        rel, rel_s = m / m.mean(), s / m.mean()
        lbl = f"{ZONE_LABEL[z]}  (Fz {rel.max():.3f}, {100 * m.sum() / total:.1f}% of power)"
        ax.fill_betweenx(zc, rel - rel_s, rel + rel_s, color=ZONE_COLOR[z], alpha=0.18, linewidth=0)
        ax.plot(rel, zc, color=ZONE_COLOR[z], linewidth=2, marker="o", markersize=4, label=lbl)
    _style(ax, "Relative power (zone mean = 1)")
    ax.set_ylim(edges[0], edges[-1])
    ax.set_title(title, color=INK, loc="left")
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, -0.36), frameon=False, labelcolor=INK)
    fig.savefig(out_png, bbox_inches="tight", facecolor="white", dpi=150)
    plt.close(fig)
    print(f"  wrote {out_png}")


def plot_steps(edges, steps, title, out_png: Path) -> None:
    """steps: list of (time_days, {zone: (power, std)}); plots driver fuel only.

    At most MAX_STEP_LINES steps, evenly spaced, always including BOC and EOC.
    """
    zc = 0.5 * (edges[:-1] + edges[1:])
    keep = np.unique(np.linspace(0, len(steps) - 1, min(len(steps), MAX_STEP_LINES)).round().astype(int))
    steps = [steps[i] for i in keep]
    # Spread the ramp over however many steps there are, light (BOC) -> dark (EOC)
    idx = np.linspace(0, len(SEQ_RAMP) - 1, len(steps)).round().astype(int)
    fig, ax = plt.subplots(figsize=(6.4, 6.0))
    for (t, zones), k in zip(steps, idx):
        m = sum(zones[z][0] for z in DRIVERS if z in zones)
        rel = m / m.mean()
        ax.plot(rel, zc, color=SEQ_RAMP[k], linewidth=2,
                label=f"{t:6.0f} d   Fz {rel.max():.3f}")
    _style(ax, "Relative driver power (mean = 1)")
    ax.set_ylim(edges[0], edges[-1])
    ax.set_title(title, color=INK, loc="left")
    ax.legend(loc="center left", bbox_to_anchor=(1.02, 0.5), frameon=False, labelcolor=INK,
              title="Depletion step", title_fontsize=9, prop={"family": "monospace", "size": 8})
    fig.savefig(out_png, bbox_inches="tight", facecolor="white", dpi=150)
    plt.close(fig)
    print(f"  wrote {out_png}")


def _sim_files(d: Path) -> list[Path]:
    return sorted(d.glob("openmc_simulation_n*.h5"), key=lambda p: int(SIM_RE.search(p.name).group(1)))


def _step_times(d: Path, n: int) -> list[float]:
    dep = d / "depletion_results.h5"
    if dep.exists():
        import openmc.deplete
        return list(openmc.deplete.Results(str(dep)).get_times(time_units="d"))[:n]
    return [float(i) for i in range(n)]


def process(run: Path, out: Path, cycle: int | None) -> None:
    tag = run.name
    cycles = sorted(run.glob("cycle_[0-9][0-9][0-9]"))
    d = run
    if cycles:
        d = run / f"cycle_{cycle:03d}" if cycle is not None else cycles[-1]
        # A cycle still running has no simulation files yet; fall back to the last finished one
        if cycle is None and not _sim_files(d) and len(cycles) > 1:
            d = cycles[-2]
        tag = f"{run.name}_c{int(d.name.split('_')[1]):03d}"
    sims = _sim_files(d)
    sps = sims or sorted(d.glob("statepoint.*.h5"))
    if not sps:
        print(f"  {d}: no statepoints, skipped")
        return
    first = axial_by_zone(sps[0])
    if first is None:
        print(f"  {d}: no power_axial tally (run predates it), skipped")
        return
    out.mkdir(parents=True, exist_ok=True)
    edges, zones = first
    when = "BOC" if sims else "transport"
    plot_zones(edges, zones, f"{tag}: axial power by zone ({when})", out / f"{tag}_axial_zones.png")
    if len(sims) > 1:
        times = _step_times(d, len(sims))
        steps = [(t, axial_by_zone(p)[1]) for t, p in zip(times, sims)]
        plot_steps(edges, steps, f"{tag}: driver axial power vs burnup", out / f"{tag}_axial_steps.png")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("runs", nargs="+", type=Path, help="run directories (or cycle-run roots)")
    ap.add_argument("--cycle", type=int, help="cycle number for cycle runs (default: last finished)")
    ap.add_argument("--out", type=Path, default=Path("figures/axial"))
    opts = ap.parse_args()
    for run in opts.runs:
        process(run, opts.out, opts.cycle)


if __name__ == "__main__":
    main()
