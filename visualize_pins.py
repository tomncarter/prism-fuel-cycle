"""
Pin-level geometry slices (OpenMC plot mode, no transport).

    ./run_openmc.sh python visualize_pins.py [loadout] [--insertion 0.5] [--pixels 3000]

Builds the cycle-0 core exactly as `cycle_runner --pins --axial-zones 5` would (per-assembly
pin bundles, axial zones, movable pinned absorbers) and writes to figures/geometry/pins/:

    xy_core.png        whole core at z = +10 cm
    xy_cluster.png     the assemblies around a control rod
    xy_assembly.png    one driver assembly, pin by pin
    yz_rod.png         vertical cut through the control rod at the top of ring 3
                       (axial zones shaded alternately, rod at --insertion)
"""
from __future__ import annotations

import argparse
import colorsys
from pathlib import Path

import openmc

from build_prism_core import build_model_per_assembly
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
from fuel_cycle.state import CycleState
from geometry.absorbers import rods_from_types
from geometry.hexmap import axial_to_xy
from geometry.params import AssemblyGeom

DEFAULT = "core_loadouts/prism_breakeven_k103_rods.json"
FUEL = {"inner_fuel": "#f47230", "outer_fuel": "#f2a600",
        "internal_blanket": "#00b894", "radial_blanket": "#7fd8c0"}
OTHER = [("b4c", "#1f1f1f"), ("rod_plenum", "#d8d8d8"), ("ht9", "#8a8a8a"),
         ("pin_coolant", "#cde2fb"), ("sodium", "#cde2fb"), ("reflector", "#b5b5b5"),
         ("shield", "#9a9a9a"), ("source", "#c66cd6"), ("gem", "#ffffff")]


def _rgb(hex_, zone=0):
    r, g, b = (int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5))
    if zone % 2:   # alternate zones slightly lighter so the axial zoning shows
        h, l, s = colorsys.rgb_to_hls(r, g, b)
        r, g, b = colorsys.hls_to_rgb(h, min(1.0, l + 0.12), s)
    return tuple(int(round(255 * v)) for v in (r, g, b))


def colors_for(model):
    out = {}
    for m in model.materials:
        name = m.name or ""
        fuel = next((t for t in FUEL if name.startswith(t + "_q")), None)
        if fuel:
            zone = int(name.rsplit("_z", 1)[1]) if "_z" in name else 0
            out[m] = _rgb(FUEL[fuel], zone)
            continue
        hit = next((c for key, c in OTHER if key in name), None)
        out[m] = _rgb(hit or "#c8c8c8")   # plena, IHX, end plates: neutral grey
    return out


def main():
    ap = argparse.ArgumentParser(description="Pin-level geometry slices.")
    ap.add_argument("loadout", nargs="?", default=DEFAULT)
    ap.add_argument("--insertion", type=float, default=0.5, help="control bank insertion (0 out, 1 in)")
    ap.add_argument("--zones", type=int, default=5)
    ap.add_argument("--pixels", type=int, default=3000)
    ap.add_argument("--out", default="figures/geometry/pins")
    opts = ap.parse_args()

    r = CycleRunner(opts.loadout, "/tmp/_pins_plot",
                    CycleRunnerConfig(cycle_length_days=1.0, pin_level=True, axial_zones=opts.zones))
    r._load_loadout()
    for t, at in r._asm_types.items():
        if t == "control" and "absorber" in at:
            at["insertion"] = opts.insertion
    state = CycleState.initialize(r._positions, "plot", fuel_types=r._fuel_types)
    model = build_model_per_assembly(
        positions=r._positions_for(state.in_core),
        per_asm_fuel_mats=r._build_per_assembly_mats(state.in_core, 0),
        base_mats_dict=r._base_mats_dict, axial=r._axial,
        pin_lattices=r._pin_lattices, rods=rods_from_types(r._asm_types),
    )
    colors = colors_for(model)
    g = AssemblyGeom()
    pitch = g.assembly_pitch_cm
    rod_x, rod_y = axial_to_xy(0, 3, pitch)        # control rod at the top of ring 3
    drv_x, drv_y = axial_to_xy(0, 2, pitch)        # a driver next to it
    H = r._axial.active_height_cm
    px = opts.pixels

    def plot(name, basis, origin, width):
        p = openmc.Plot(name=name)
        p.filename = name
        p.basis, p.origin, p.width = basis, origin, width
        p.pixels = (px, max(1, int(round(px * width[1] / width[0]))))
        p.color_by = "material"
        p.colors = colors
        p.background = (255, 255, 255)
        return p

    z = 10.0
    model.plots = openmc.Plots([
        plot("xy_core", "xy", (0, 0, z), (2 * 9.6 * pitch, 2 * 9.6 * pitch)),
        plot("xy_cluster", "xy", (rod_x, rod_y, z), (3.3 * pitch, 3.3 * pitch)),
        plot("xy_assembly", "xy", (drv_x, drv_y, z), (1.05 * pitch, 1.05 * pitch)),
        plot("yz_rod", "yz", (rod_x, rod_y, 0.0), (5 * pitch, 1.25 * H)),
    ])
    out = Path(opts.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    model.plot_geometry(cwd=str(out))
    for f in ("geometry.xml", "materials.xml", "settings.xml", "plots.xml", "tallies.xml", "model.xml"):
        (out / f).unlink(missing_ok=True)
    print(f"wrote {sorted(p.name for p in out.glob('*.png'))} to {out}")


if __name__ == "__main__":
    main()
