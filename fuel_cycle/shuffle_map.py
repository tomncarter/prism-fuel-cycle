# fuel_cycle/shuffle_map.py
"""
Shuffle figure for one refuelling of a cycle run (reads cycle_NNN/shuffle.json).

    python -m fuel_cycle.shuffle_map runs/<run> [--cycle N] [--compare runs/<in_place run>]

Panels:
  A  end of cycle N: burnup (FIMA) of every driver, discharged assemblies crossed
  B  start of cycle N+1: each driver's batch (fresh / 1 / 2 cycles in core) and an
     arrow from every moved assembly's old slot to its new one; moves starting in
     one 120-degree sector are drawn dark, their symmetric images light
  C  (when earlier cycles exist) the path of a few of the assemblies discharged
     at this refuelling, slot by slot over their life, labelled with cycle and FIMA
  D  (--compare) discharge burnup distribution against another run, e.g. in_place

Writes <run>/shuffle/cycle_NNN_shuffle.png.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from core_maps.loader import load_core
from fuel_cycle.burnup_map import EMPTY_FILL, INK, MUTED, SEQ_RAMP
from geometry.hexmap import axial_to_xy, full_hex_coords, hex_distance

SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600"]   # categorical slots 1-4
BATCH_FILL = [SEQ_RAMP[1], SEQ_RAMP[6], SEQ_RAMP[11], SEQ_RAMP[12]]   # fresh -> oldest
ROD_FILL = "#c9c9c9"
R = 1.0 / math.sqrt(3.0)


def _loadout(run: Path) -> str:
    cfg = run / "run_config.json"
    if cfg.exists():
        return json.loads(cfg.read_text())["loadout"]
    state = json.loads((run / "cycle_state.json").read_text())
    return f"core_loadouts/{state['loadout_name']}.json"


def _sector(q, r) -> int:
    x, y = axial_to_xy(q, r, 1.0)
    ang = math.degrees(math.atan2(y, x))
    return int(((90.0 - ang) % 360.0) // 120.0)


def _core(ax, positions, fill: dict, labels: dict | None = None, max_ring: int = 9):
    from matplotlib.patches import RegularPolygon
    types = {(p.q, p.r): p.type for p in positions}
    for q, r in full_hex_coords(max_ring):
        x, y = axial_to_xy(q, r, 1.0)
        t = types.get((q, r))
        fc, hatch, txt = EMPTY_FILL, None, None
        if (q, r) in fill:
            fc = fill[(q, r)]
        elif t in ("control", "ultimate_shutdown"):
            fc, txt = ROD_FILL, "C" if t == "control" else "S"
        elif t and "blanket" in t:
            hatch = "////"
        ax.add_patch(RegularPolygon((x, y), 6, radius=R * 0.97, orientation=math.pi / 6,
                                    facecolor=fc, edgecolor="white", linewidth=0.6, hatch=hatch))
        if txt:
            ax.text(x, y, txt, ha="center", va="center", fontsize=6, color=INK)
        if labels and (q, r) in labels:
            ax.text(x, y, labels[(q, r)][0], ha="center", va="center", fontsize=5, color=labels[(q, r)][1])
    lim = (max_ring + 0.9) * 0.9
    ax.set_xlim(-lim, lim)
    ax.set_ylim(-lim, lim)
    ax.set_aspect("equal")
    ax.axis("off")


def _paths(run: Path, cycle: int, doc: dict, k: int = 4) -> dict:
    """assembly -> [(cycle, (q, r))] over its life, for up to k assemblies discharged after `cycle`."""
    dis = sorted(doc["discharged"], key=lambda d: (_sector(*d["at"]), -d.get("fima", 0.0)))
    chosen, rings = [], set()
    for d in dis:                     # one per ring band, first sector, for a readable spread
        ring = hex_distance(tuple(d["at"]))
        if _sector(*d["at"]) == 0 and ring not in rings:
            chosen.append(d["assembly"])
            rings.add(ring)
        if len(chosen) == k:
            break
    out = {a: [] for a in chosen}
    for c in range(0, cycle + 1):
        pf = run / f"cycle_{c:03d}" / "positions.json"
        if not pf.exists():
            continue
        pos = json.loads(pf.read_text())
        for a in chosen:
            if a in pos:
                out[a].append((c, (pos[a]["q"], pos[a]["r"])))
    return out


def plot(run: Path, cycle: int, out_png: Path, compare: Path | None = None) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap, Normalize
    from matplotlib.patches import Patch

    doc = json.loads((run / f"cycle_{cycle:03d}" / "shuffle.json").read_text())
    positions, _ = load_core(_loadout(run))
    max_ring = max(hex_distance((p.q, p.r)) for p in positions if p.type not in ("shield", "empty", "reflector")) + 1
    paths = _paths(run, cycle, doc)
    has_paths = any(len(v) > 1 for v in paths.values())
    n = 2 + has_paths + (compare is not None)
    fig, axes = plt.subplots(1, n, figsize=(7.2 * n, 7.6), dpi=150)

    # ---- A: end-of-cycle FIMA + discharges
    cmap = LinearSegmentedColormap.from_list("seq_blue", SEQ_RAMP)
    pts = [(tuple(m["from"]), m["fima"]) for m in doc["moves"]] + \
          [(tuple(s["at"]), s["fima"]) for s in doc["stay"]] + \
          [(tuple(d["at"]), d.get("fima", 0.0)) for d in doc["discharged"]]
    vmax = max(f for _, f in pts) * 100 if pts else 1.0
    norm = Normalize(0.0, vmax)
    fill = {qr: cmap(norm(f * 100)) for qr, f in pts}
    labels = {qr: (f"{f * 100:.1f}", "white" if norm(f * 100) > 0.55 else INK) for qr, f in pts}
    ax = axes[0]
    _core(ax, positions, fill, labels, max_ring)
    for d in doc["discharged"]:
        x, y = axial_to_xy(*d["at"], 1.0)
        ax.plot([x - 0.3, x + 0.3], [y - 0.3, y + 0.3], color=INK, lw=1.3)
        ax.plot([x - 0.3, x + 0.3], [y + 0.3, y - 0.3], color=INK, lw=1.3)
    sm = plt.cm.ScalarMappable(norm=norm, cmap=cmap)
    cb = fig.colorbar(sm, ax=ax, shrink=0.55, pad=0.0, location="bottom")
    cb.set_label("FIMA at end of cycle (%)", color=INK)
    cb.outline.set_visible(False)
    ax.set_title(f"A  End of cycle {cycle}: burnup; ✕ = discharged ({len(doc['discharged'])})",
                 loc="left", fontsize=10, color=INK)

    # ---- B: next-cycle batches + moves
    ax = axes[1]
    nb = {}
    for m in doc["moves"]:
        nb[tuple(m["to"])] = m["cycles_in_core"]
    for s in doc["stay"]:
        nb[tuple(s["at"])] = s["cycles_in_core"]
    for f in doc["fresh"]:
        nb[tuple(f["at"])] = 0
    fill = {qr: BATCH_FILL[min(a, len(BATCH_FILL) - 1)] for qr, a in nb.items()}
    _core(ax, positions, fill, None, max_ring)
    for m in doc["moves"]:
        (x0, y0), (x1, y1) = axial_to_xy(*m["from"], 1.0), axial_to_xy(*m["to"], 1.0)
        main = _sector(*m["from"]) == 0
        ax.annotate("", xy=(x1, y1), xytext=(x0, y0),
                    arrowprops=dict(arrowstyle="-|>", color=INK if main else MUTED, lw=1.0 if main else 0.6,
                                    alpha=1.0 if main else 0.2, shrinkA=3, shrinkB=3,
                                    connectionstyle="arc3,rad=0.15", mutation_scale=7))
    ages = sorted(set(nb.values()))
    names = {0: "fresh", 1: "1 cycle in core", 2: "2 cycles in core"}
    handles = [Patch(facecolor=BATCH_FILL[min(a, 3)], label=names.get(a, f"{a} cycles in core")) for a in ages]
    handles += [Patch(facecolor=ROD_FILL, label="control (C) / shutdown (S)"),
                Patch(facecolor=EMPTY_FILL, hatch="////", label="blanket (not shuffled)")]
    ax.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.5, -0.12), ncol=3, frameon=False,
              fontsize=8, labelcolor=INK)
    ax.set_title(f"B  Start of cycle {cycle + 1}: {doc['strategy']} — {len(doc['moves'])} moves "
                 f"(dark: one 120° sector), {len(doc['fresh'])} fresh", loc="left", fontsize=10, color=INK)

    i = 2
    # ---- C: lifetime paths
    if has_paths:
        ax = axes[i]
        i += 1
        _core(ax, positions, {}, None, max_ring)
        fima_at = {}
        for c in range(cycle + 1):
            sj = run / f"cycle_{c:03d}" / "shuffle.json"
            if sj.exists():
                d = json.loads(sj.read_text())
                for row in d["moves"] + d["stay"] + d["discharged"]:
                    fima_at[(row["assembly"], c)] = row.get("fima", 0.0)
        for color, (asm, path) in zip(SERIES, paths.items()):
            xy = [axial_to_xy(*qr, 1.0) for _, qr in path]
            ax.plot([p[0] for p in xy], [p[1] for p in xy], color=color, lw=2, marker="o", markersize=8,
                    markeredgecolor="white", markeredgewidth=1.5, label=asm.rsplit("_c", 1)[0])
            for (c, _), (x, y) in zip(path, xy):
                f = fima_at.get((asm, c))
                ax.annotate(f"c{c}" + (f" {f * 100:.1f}%" if f is not None else ""), (x, y),
                            xytext=(6, 5), textcoords="offset points", fontsize=7, color=INK)
        ax.legend(loc="lower center", bbox_to_anchor=(0.5, -0.12), ncol=2, frameon=False, fontsize=8,
                  labelcolor=INK)
        ax.set_title(f"C  Life of assemblies discharged after cycle {cycle} (EOC FIMA)",
                     loc="left", fontsize=10, color=INK)

    # ---- D: discharge distribution vs another run
    if compare is not None:
        import numpy as np
        import pandas as pd
        ax = axes[i]
        for color, rd in zip(SERIES, (run, compare)):
            df = pd.read_parquet(rd / "burnup" / "burnup.parquet")
            d = df[df.discharged & ~df.partial_history & df.assembly_type.isin(["inner_fuel", "outer_fuel"])]
            d = d[d.cycle >= d.cycle.max() - 2]
            bins = np.arange(0, max(200, d.burnup_mwd_kg.max() + 10), 5)
            ax.hist(d.burnup_mwd_kg, bins=bins, histtype="step", lw=2, color=color,
                    label=f"{rd.name}: mean {d.burnup_mwd_kg.mean():.0f}, peak {d.burnup_mwd_kg.max():.0f}")
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.set_xlabel("Discharge burnup (MWd/kg HM), last 3 refuellings", color=INK)
        ax.set_ylabel("Driver assemblies", color=INK)
        ax.legend(frameon=False, fontsize=8, loc="upper left", labelcolor=INK)
        ax.set_title("D  Discharge burnup spread", loc="left", fontsize=10, color=INK)

    fig.suptitle(f"{run.name} — refuelling after cycle {cycle}", x=0.01, ha="left", color=INK, fontsize=11)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description="Shuffle map for one refuelling of a cycle run.")
    ap.add_argument("run_dir")
    ap.add_argument("--cycle", type=int, help="refuelling after this cycle (default: last with shuffle.json)")
    ap.add_argument("--compare", help="another run dir for the discharge-burnup panel")
    ap.add_argument("--out")
    opts = ap.parse_args()
    run = Path(opts.run_dir)
    done = sorted(run.glob("cycle_*/shuffle.json"))
    if not done:
        raise SystemExit(f"{run}: no shuffle.json (runs before 2026-12-04 don't record their refuellings)")
    cycle = opts.cycle if opts.cycle is not None else int(done[-1].parent.name.split("_")[1])
    out = Path(opts.out) if opts.out else run / "shuffle" / f"cycle_{cycle:03d}_shuffle.png"
    plot(run, cycle, out, Path(opts.compare) if opts.compare else None)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
