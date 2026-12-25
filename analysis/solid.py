"""Solid 3-D core viewer: every fuel/blanket assembly as a stack of hex prisms, coloured by power, burnup or content.

    ./run_openmc.sh python -m analysis.solid runs/<cycle run> [--out FILE]     # -> figures/solid/<run>.html

The output is one self-contained HTML file (WebGL2, no libraries, works offline).  Prisms are drawn at the
resolution the run really has, not interpolated:

  power density      20 axial bins (power_axial tally of each step's first transport; GPU runs: the CPU companion),
                     scaled to core power and averaged over the whole assembly cell.  Runs without the tally
                     fall back to each axial zone's fission share over the step that follows.
  burnup, contents   one value per depletion zone (`<assembly>_z<k>`), at the depletion state itself

  collect(run)       {"meta": ..., "values": {quantity: float32 (state, slot, axial cell), bottom to top}}
  html(run)          the viewer page as a string (the notebook puts it in an iframe)

A state is one depletion state of one cycle.  With a rod programme only states with a logged bank position are kept.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
from pathlib import Path

import numpy as np

from analysis import REPO
from analysis import rods, style
from analysis.breeding import FISSILE, PU, _split, _type
from analysis.maps import axial_to_xy
from analysis.runs import SIM_RE, _json, config, run_path
from analysis.tracker import MA, _at, _cycles

TEMPLATE = Path(__file__).with_name("solid_viewer.html")
FUEL_TYPES = ("inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket")
# key -> (label, unit, scale, note)
QUANTITIES = {
    "power": ("Power density", "W/cm³", "seq", "Averaged over the whole assembly cell: fuel, steel and sodium."),
    "burnup": ("Burnup", "MWd/kg", "seq", "Energy released since loading, per kg of heavy metal loaded."),
    "fissile": ("Fissile content", "% of HM", "seq", "U233, U235, Pu239 and Pu241 by weight of heavy metal."),
    "gain": ("Fissile change since loading", "% of loaded HM", "div", "Red: bred more than it burned. Blue: burned more."),
    "pu": ("Plutonium", "% of HM", "seq", "All plutonium by weight of heavy metal."),
    "pu240": ("Pu240 share of plutonium", "%", "seq", "Low in fresh blanket plutonium, high in recycled fuel."),
    "ma": ("Minor actinides", "% of HM", "seq", "Np, Am and Cm by weight of heavy metal."),
}


def _loadout(run):
    """(positions, assembly types, active height) of the run's loadout, or None if it is not on disk."""
    import sys
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from core_maps.loader import load_axial, load_core
    name = config(run).get("loadout") or f"core_loadouts/{run_path(run).name.split('__')[0]}.json"
    p = REPO / name
    if not p.exists():
        return None
    positions, _ = load_core(str(p))
    return positions, json.loads(p.read_text()).get("assembly_types", {}), load_axial(str(p)).active_height_cm


def _tally_files(cycle_dir: Path) -> dict[int, Path]:
    """Step -> the file holding its power_axial tally."""
    out = {}
    for sim in cycle_dir.glob("openmc_simulation_n*.h5"):
        i = int(SIM_RE.search(sim.name).group(1))
        companion = sim.with_name(f"openmc_axial_n{i}.h5")
        out[i] = companion if companion.exists() else sim
    return out


def _axial_power(path: Path, names: dict, slot_of: dict, n_slots: int):
    """Share of core power per (slot, height bin), or None without the tally."""
    t = rods._tally(str(path), path.stat().st_mtime)
    if t is None:
        return None
    ids, _, mean, _ = t
    out = np.zeros((n_slots, mean.shape[1]))
    for i, row in zip(ids, mean):
        s = slot_of.get(_split(names.get(int(i), ""))[0])
        if s is not None:
            out[s] += row                      # a zone's material scores only in its own bins
    total = mean.sum()
    return out / total if total > 0 else None


def _ratio(a, b):
    return 100 * np.divide(a, b, out=np.full_like(a, np.nan), where=b > 0)


def collect(run) -> dict:
    cycles = _cycles(run)
    if not cycles:
        raise ValueError(f"{run}: no readable depletion results")
    loaded = _loadout(run)
    slots = sorted({_at(c, a) for _, _, c, _ in cycles for a in c["assembly"]})
    index = {s: i for i, s in enumerate(slots)}
    nz = max(int(c["zone"].max()) for _, _, c, _ in cycles) + 1

    if loaded:
        height = loaded[2]
    else:
        from geometry.params import Prism3D
        height = Prism3D().active_height_cm
    from geometry.params import AssemblyGeom
    pitch = AssemblyGeom().assembly_pitch_cm
    column_cm3 = math.sqrt(3) / 2 * pitch ** 2 * height

    states, assemblies, layers, tallied = [], [], {q: [] for q in QUANTITIES}, []
    spent, hm0, fiss0 = {}, {}, {}             # per (assembly, zone): MWd, kg HM and kg fissile at loading
    for n, d, c, _ in cycles:
        key = list(zip(c["assembly"], c["zone"]))
        at = np.array([index[_at(c, a)] for a in c["assembly"]])
        col = {k: j for j, k in enumerate(c["nuclides"])}
        mass = lambda s, group: c["kg"][s][:, [col[k] for k in group if k in col]].sum(axis=1)
        for j, k in enumerate(key):
            if k not in hm0:
                hm0[k], fiss0[k] = c["hm_kg"][0, j], mass(0, FISSILE)[j]
        h0 = np.array([hm0[k] for k in key])
        f0 = np.array([fiss0[k] for k in key])
        energy = np.array([spent.get(k, 0.0) for k in key])
        slot_of = {a: int(i) for a, i in zip(c["assembly"], at)}
        here = [None] * len(slots)
        for a, i in slot_of.items():
            here[i] = a
        assemblies.append(here)

        files = _tally_files(d)
        names = rods._names(str(d / "materials.xml"), (d / "materials.xml").stat().st_mtime)
        programme = _json(d / "rod_program.json")
        bank = {s["step"]: s["insertion"] for s in rods._solves(d)} if programme else {}
        core_mw = c["power_mw"].sum(axis=1)

        def grid(x):
            g = np.full((len(slots), nz), np.nan)
            g[at, c["zone"]] = x
            return g

        for s, day in enumerate(c["days"]):
            last = s == len(c["days"]) - 1
            if s:
                energy = energy + c["power_mw"][s - 1] * (day - c["days"][s - 1])
            if programme and s not in bank:
                continue                       # bank position not logged (cycle still running)
            hm, fiss, pu = c["hm_kg"][s], mass(s, FISSILE), mass(s, PU)
            share = _axial_power(files[s], names, slot_of, len(slots)) if s in files else None
            tallied.append(share is not None)
            mw = core_mw[min(s, len(core_mw) - 1)]
            if share is not None:
                power = share * mw * 1e6 / (column_cm3 / share.shape[1])
            else:
                power = grid(np.nan if last else c["power_mw"][s]) * 1e6 / (column_cm3 / nz)
            for q, v in dict(power=power, burnup=grid(energy / h0), fissile=grid(_ratio(fiss, hm)),
                             gain=grid(100 * (fiss - f0) / h0), pu=grid(_ratio(pu, hm)),
                             pu240=grid(_ratio(mass(s, ("Pu240",)), pu)),
                             ma=grid(_ratio(mass(s, MA), hm))).items():
                layers[q].append(v)
            states.append(dict(c=len(assemblies) - 1, cycle=n, day=round(float(day), 1),
                               days=round(float(c["days"][-1]), 1), end=last, bank=bank.get(s)))
        for k, e in zip(key, energy):
            spent[k] = float(e)

    bins = max(p.shape[1] for p in layers["power"])
    layers["power"] = [p if p.shape[1] == bins else np.full((len(slots), bins), np.nan) for p in layers["power"]]
    values = {q: np.asarray(v, np.float32) for q, v in layers.items()}

    absorbers, other = [], []
    if loaded:
        types = loaded[1]
        moving = {b for _, d, _, _ in cycles for b in (_json(d / "rod_program.json") or {}).get("bank", ["control"])}
        for p in loaded[0]:
            x, y = axial_to_xy(p.q, p.r, pitch)
            t = types.get(p.type, {})
            item = dict(q=p.q, r=p.r, x=x, y=y, type=p.type)
            if "absorber" in t:
                absorbers.append({**item, "insertion": float(t.get("insertion") or 0.0),
                                  "bank": p.type in moving and any(s["bank"] is not None for s in states)})
            elif (p.q, p.r) not in index and p.type not in ("empty", "control", "ultimate_shutdown"):
                other.append(item)
    kind = {}
    for here in assemblies:
        for i, a in enumerate(here):
            if a:
                kind[i] = FUEL_TYPES.index(_type(a))
    notes = []
    if rods.bank_suspect(run):
        notes.append("Made before the 2026-12-24 GPU fix: k was 300–1,000 pcm low, so bank positions and "
                     "compositions are off. For trying the viewer, not for results.")
    if not all(tallied):
        notes.append("Some states have no axial power tally." if any(tallied)
                     else "No axial power tally: power is per depletion zone, averaged over the following step.")
    meta = dict(run=run_path(run).name, height=height, pitch=pitch, states=states, assemblies=assemblies,
                slots=[dict(q=q, r=r, x=axial_to_xy(q, r, pitch)[0], y=axial_to_xy(q, r, pitch)[1], kind=kind[i])
                       for i, (q, r) in enumerate(slots)],
                quantities=[dict(key=k, label=l, unit=u, scale=s, note=t, cells=values[k].shape[2])
                            for k, (l, u, s, t) in QUANTITIES.items() if np.isfinite(values[k]).any()],
                absorbers=absorbers, other=other, notes=notes, seq=style.SEQ_BLUE, div=style.DIVERGING)
    return dict(meta=meta, values=values)


def html(run) -> str:
    data = collect(run)
    blob = {q["key"]: base64.b64encode(data["values"][q["key"]].astype("<f4").tobytes()).decode()
            for q in data["meta"]["quantities"]}
    payload = json.dumps(dict(meta=data["meta"], values=blob), allow_nan=False).replace("</", "<\\/")
    return TEMPLATE.read_text().replace("/*DATA*/null", payload)


def main() -> None:
    ap = argparse.ArgumentParser(description="Solid 3-D core viewer of a cycle run (one HTML file)")
    ap.add_argument("run")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    out = a.out or REPO / "figures" / "solid" / f"{run_path(a.run).name}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html(a.run))
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
