"""
Article figures from the k103 cycle runs (and matched-k startup searches).

    python article_figures.py                 # every figure -> figures/article/
    python article_figures.py fig1 fig3       # a subset
    python article_figures.py --allow-stale   # also plot matched-k searches made before
                                              # the 2026-11-15 hex-frame / hot-library fixes

Key figures
  fig1_equilibrium      conversion ratio, reload TRU/HM, in-core TRU, MA/TRU vs cycle
  fig2_mass_flows       equilibrium flows (kg/yr): net in-core TRU change, external TRU
                        feed, surplus TRU to stock, makeup U
  fig3_isotopics        (a) in-core TRU vector at the last EOC, by mission
                        (b) Pu-240 / Pu vs cycle, with the weapons-grade (<7 %) and
                            reactor-grade (>=19 %) thresholds (DOE grade definitions)
Supporting figures
  fig5_radial_power_*   per-assembly relative power at BOC (fission_by_assembly)
  fig6_reactivity_swing BOEC - EOEC k-eff per cycle
  fig7_spectrum         driver flux per unit lethargy at BOC of the last cycle
  fig8_startup          fissile loading each startup source needs at matched k

Data: runs/<loadout>__cycles__cycle/ (cycle_state.json, cycle_NNN/depletion_results.h5,
openmc_simulation_n0.h5, materials.xml).  Missing or still-running runs are drawn with
whatever cycles have finished; the legend gives the cycle count.  "Equilibrium" means the
mean of the last EQ_CYCLES finished cycles.

Not every run uses the same reload target: the breakeven/breeder runs search reloads to
BOEC k = 1.03, the UNF-recycle and weapons-Pu runs to 1.005 (see each cycle's
reload_search.json).  fig1/fig2 print the target per run; compare reload TRU fractions
across those groups with care.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import h5py
import numpy as np
import openmc
import openmc.data

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap, Normalize
from matplotlib.patches import RegularPolygon
from matplotlib.ticker import MaxNLocator

OUT = Path("figures/article")
EQ_CYCLES = 3
MIN_EQ_RUN = 8      # fig2/fig3a leave out runs with fewer finished cycles (not at equilibrium)
DAYS_PER_YEAR = 365.25
FRAME_FIX_DATE = "2026-11-15"   # hex-frame fix + operating-temperature library

# Missions in fixed order; colours are slots 1-5 of the dataviz reference palette
# (validated as adjacent line series on a light surface) and follow the mission.
MISSIONS = [
    ("unf_recycle", "UNF recycle", "#257de0"),
    ("breakeven",   "Breakeven",   "#f47230"),
    ("breeder",     "Breeder",     "#00b894"),
    ("breeder_alt", "Breeder (alt. inner drivers)", "#f2a600"),
    ("weapons_pu",  "Weapons Pu",  "#ee7fac"),
]
# Isotope groups for fig3a, slots 1-8 in fixed order
ISO_GROUPS = [
    ("Np",    "#257de0"), ("Pu238", "#f47230"), ("Pu239", "#00b894"), ("Pu240", "#f2a600"),
    ("Pu241", "#ee7fac"), ("Pu242", "#008a17"), ("Am",    "#6a4ce2"), ("Cm",    "#ec4647"),
]
SEQ_RAMP = ["#cde2fb", "#b7d3f6", "#9ec5f4", "#86b6ef", "#6da7ec", "#5598e7", "#3987e5",
            "#2a78d6", "#256abf", "#1c5cab", "#184f95", "#104281", "#0d366b"]
INK, MUTED, GRID, EMPTY_FILL = "#1f1f1f", "#6b6b6b", "#e4e4e4", "#ececec"
WG_LIMIT, RG_LIMIT = 7.0, 19.0     # Pu-240 / Pu, wt %
NAME_RE = re.compile(r"^(?P<type>.+)_q(?P<q>[+-]?\d+)_r(?P<r>[+-]?\d+)_c(?P<c>\d+)(?:_z\d+)?$")
NUC_RE = re.compile(r"^([A-Z][a-z]?)(\d+)")
TRU_Z = {"Np": 93, "Pu": 94, "Am": 95, "Cm": 96, "Bk": 97, "Cf": 98}
AVOGADRO = 6.02214076e23


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

class Run:
    """One mission's cycle run: records plus per-cycle TRU inventories from depletion."""

    def __init__(self, key: str, label: str, color: str):
        self.key, self.label, self.color = key, label, color
        self.dir = Path(f"runs/prism_{key}_k103__cycles__cycle")
        st = json.loads((self.dir / "cycle_state.json").read_text())
        self.records = st["cycle_records"]
        self.tru_stock_g = st["tru_stock_g"]
        lo = json.loads(Path(f"core_loadouts/prism_{key}_k103.json").read_text())
        self.cycle_days = float(lo["cycle_length_days"])
        counts = lo.get("expected_counts", {})
        self.drv_weights = {t: counts.get(t, 1) for t in ("inner_fuel", "outer_fuel")}
        self.k_target = self._k_target()
        self._inv: dict[int, dict] = {}

    @property
    def n(self) -> int:
        return len(self.records)

    @property
    def legend(self) -> str:
        return f"{self.label} ({self.n} cycles, reload k {self.k_target:g})"

    def _k_target(self) -> float:
        for c in range(self.n):
            p = self.dir / f"cycle_{c:03d}" / "reload_search.json"
            if p.exists():
                return json.loads(p.read_text())["k_target"]
        return float("nan")

    def col(self, field: str) -> np.ndarray:
        return np.array([r[field] for r in self.records], dtype=float)

    def cycles(self) -> np.ndarray:
        return self.col("cycle").astype(int)

    def reload_tru_pct(self) -> np.ndarray:
        w = self.drv_weights
        return np.array([100 * sum(r["reload_tru_frac"].get(t, 0) * w[t] for t in w) /
                         sum(w[t] for t in w if t in r["reload_tru_frac"]) for r in self.records])

    def inventory(self, cycle: int) -> dict:
        """{('boc'|'eoc', 'driver'|'blanket'): {nuclide: grams}} for TRU + total HM grams."""
        if cycle in self._inv:
            return self._inv[cycle]
        d = self.dir / f"cycle_{cycle:03d}"
        names = {e.get("id"): e.get("name") for e in ET.parse(d / "materials.xml").getroot().iter("material")}
        out: dict = {}
        with h5py.File(d / "depletion_results.h5", "r") as f:
            nuc_idx = {n: int(g.attrs["atom number index"]) for n, g in f["nuclides"].items()
                       if "atom number index" in g.attrs}
            mats = {m: int(g.attrs["index"]) for m, g in f["materials"].items()}
            hm = {n: i for n, i in nuc_idx.items()
                  if (m := NUC_RE.match(n)) and (m.group(1) in TRU_Z or m.group(1) in ("U", "Th"))}
            cols = sorted(hm.values())
            col_nuc = {i: n for n, i in hm.items()}
            mass = np.array([openmc.data.atomic_mass(col_nuc[i]) for i in cols]) / AVOGADRO
            num = f["number"]
            for step, tag in ((0, "boc"), (num.shape[0] - 1, "eoc")):
                block = num[step][:, cols] * mass          # grams [material, nuclide]
                for mid, row in mats.items():
                    nm = names.get(mid) or ""
                    grp = "blanket" if "blanket" in nm else "driver"
                    acc = out.setdefault((tag, grp), {})
                    for j, i in enumerate(cols):
                        acc[col_nuc[i]] = acc.get(col_nuc[i], 0.0) + block[row, j]
        self._inv[cycle] = out
        return out


def _elem(n: str) -> str:
    return NUC_RE.match(n).group(1)


def tru_g(comp: dict) -> float:
    return sum(g for n, g in comp.items() if _elem(n) in TRU_Z)


def merged(inv: dict, step: str) -> dict:
    out: dict = {}
    for (s, _), comp in inv.items():
        if s == step:
            for n, g in comp.items():
                out[n] = out.get(n, 0.0) + g
    return out


def pu240_pct(comp: dict) -> float:
    pu = sum(g for n, g in comp.items() if _elem(n) == "Pu")
    return 100 * comp.get("Pu240", 0.0) / pu if pu else float("nan")


def iso_groups(comp: dict) -> dict:
    tot = tru_g(comp)
    g = {k: 0.0 for k, _ in ISO_GROUPS}
    for n, m in comp.items():
        e = _elem(n)
        key = n.split("_")[0] if e == "Pu" else e
        if key in g:
            g[key] += m
        elif e in ("Bk", "Cf", "Pu"):
            g["Cm" if e != "Pu" else "Pu242"] += m   # trace Bk/Cf with Cm; Pu-236/243/244 with Pu-242
    return {k: 100 * v / tot for k, v in g.items()}


def load_runs(exclude=()) -> list[Run]:
    runs = []
    for key, label, color in MISSIONS:
        if key in exclude:
            print(f"  {key}: excluded")
            continue
        try:
            r = Run(key, label, color)
        except FileNotFoundError:
            print(f"  {key}: no cycle run, skipped")
            continue
        if r.n:
            runs.append(r)
    return runs


# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------

def style(ax, xlabel=None, ylabel=None, cycles=False):
    if xlabel:
        ax.set_xlabel(xlabel, color=INK)
    if ylabel:
        ax.set_ylabel(ylabel, color=INK)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(MUTED)
    ax.tick_params(colors=MUTED)
    if cycles:
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))


def save(fig, name: str):
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / f"{name}.png"
    fig.savefig(p, bbox_inches="tight", facecolor="white", dpi=200)
    plt.close(fig)
    print(f"  wrote {p}")


def line(ax, x, y, run: Run, **kw):
    ax.plot(x, y, color=run.color, linewidth=2, marker="o", markersize=3.5, label=run.legend, **kw)


def mission_legend(fig, runs, y=1.0):
    h = [plt.Line2D([], [], color=r.color, linewidth=2, marker="o", markersize=4) for r in runs]
    fig.legend(h, [r.legend for r in runs], loc="lower center", bbox_to_anchor=(0.5, y),
               ncol=min(3, len(runs)), frameon=False, labelcolor=INK, fontsize=9)


# ---------------------------------------------------------------------------
# Key figures
# ---------------------------------------------------------------------------

def fig1(runs):
    panels = [
        ("Conversion ratio", lambda r: r.col("conversion_ratio"), None),
        ("Reload driver TRU/HM (%)", lambda r: r.reload_tru_pct(), None),
        ("In-core TRU at BOC (t)", lambda r: r.col("tru_mass_kg") / 1000, None),
        ("MA/TRU in core (%)", lambda r: 100 * r.col("ma_tru_frac"), None),
    ]
    fig, axes = plt.subplots(2, 2, figsize=(10, 7), sharex=True)
    for ax, (title, fn, _) in zip(axes.flat, panels):
        for r in runs:
            line(ax, r.cycles(), fn(r), r)
        style(ax, cycles=True)
        ax.set_title(title, color=INK, loc="left", fontsize=10)
    axes[0, 0].axhline(1.0, color=MUTED, linewidth=0.8, linestyle=":")
    for ax in axes[1]:
        ax.set_xlabel("Cycle", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    mission_legend(fig, runs, y=0.9)
    fig.suptitle("Approach to equilibrium", color=INK, x=0.01, ha="left", y=1.0, fontsize=12)
    save(fig, "fig1_equilibrium")


def at_equilibrium(runs, fig):
    keep = [r for r in runs if r.n >= MIN_EQ_RUN]
    for r in runs:
        if r.n < MIN_EQ_RUN:
            print(f"  {fig}: {r.key} left out ({r.n} cycles < {MIN_EQ_RUN}, not at equilibrium)")
    return keep


def fig2(runs):
    runs = at_equilibrium(runs, "fig2")
    rows = []
    for r in runs:
        last = list(range(max(0, r.n - EQ_CYCLES), r.n))
        yrs = r.cycle_days / DAYS_PER_YEAR
        net = np.mean([(tru_g(merged(r.inventory(c), "eoc")) - tru_g(merged(r.inventory(c), "boc"))) / 1000
                       for c in last]) / yrs
        ext = np.mean([r.records[c]["external_tru_kg"] for c in last]) / yrs
        stock = r.col("tru_stock_kg")
        prev = [stock[c - 1] if c > 0 else 0.0 for c in last]
        surplus = np.mean([stock[c] - p for c, p in zip(last, prev)]) / yrs
        mu = np.mean([r.records[c]["makeup_u_kg"] for c in last]) / yrs
        rows.append((r, net, ext, surplus, mu, last))
    measures = [("Net TRU change in core", 1, "+ bred / − burned"),
                ("External TRU feed", 2, "bought in"),
                ("Surplus TRU to stock", 3, "+ grows / − drawn down"),
                ("Makeup U (DU)", 4, "incl. fresh DU blankets")]
    fig, axes = plt.subplots(1, 4, figsize=(13, 0.55 * len(rows) + 1.9), sharey=True)
    y = np.arange(len(rows))[::-1]
    for ax, (title, i, sub) in zip(axes, measures):
        vals = np.array([row[i] for row in rows])
        ax.barh(y, vals, color=[row[0].color for row in rows], height=0.62)
        ax.axvline(0, color=MUTED, linewidth=0.8)
        span = max(1.0, np.abs(vals).max())
        for yy, v in zip(y, vals):
            ax.text(v + (0.03 * span if v >= 0 else -0.03 * span), yy, f"{v:,.0f}",
                    va="center", ha="left" if v >= 0 else "right", fontsize=8, color=INK)
        lo, hi = min(0, vals.min()), max(0, vals.max())
        ax.set_xlim(lo - 0.25 * span * (lo < 0), hi + 0.25 * span)
        style(ax, "kg/yr")
        ax.grid(axis="y", visible=False)
        ax.set_title(title + (f"\n{sub}" if sub else "\n "), color=INK, loc="left", fontsize=10)
    axes[0].set_yticks(y, [f"{row[0].label}\n(cycles {row[5][0]}-{row[5][-1]}, reload k {row[0].k_target:g})"
                           for row in rows], fontsize=8.5, color=INK)
    fig.suptitle(f"Equilibrium mass flows (mean of last {EQ_CYCLES} cycles, full-power years)",
                 color=INK, x=0.01, ha="left", fontsize=12)
    fig.tight_layout()
    save(fig, "fig2_mass_flows")


def fig3(runs):
    fig, (a, b) = plt.subplots(1, 2, figsize=(13, 6.2),
                               gridspec_kw=dict(width_ratios=[1.15, 1]))
    # (a) in-core TRU vector at last EOC
    eq = at_equilibrium(runs, "fig3a")
    y = np.arange(len(eq))[::-1]
    for yy, r in zip(y, eq):
        g = iso_groups(merged(r.inventory(r.n - 1), "eoc"))
        left = 0.0
        for k, c in ISO_GROUPS:
            w = g[k]
            a.barh(yy, w, left=left, color=c, height=0.62, edgecolor="white", linewidth=1)
            if w >= 4:
                a.text(left + w / 2, yy, f"{w:.0f}", ha="center", va="center", fontsize=7.5, color=INK)
            left += w
    a.set_yticks(y, [f"{r.label}\n(EOC cycle {r.n - 1})" for r in eq], fontsize=8.5, color=INK)
    a.set_xlim(0, 100)
    style(a, "Share of in-core TRU (wt %)")
    a.grid(axis="y", visible=False)
    a.set_title("(a) TRU isotopic vector at the last end of cycle", color=INK, loc="left", fontsize=10)
    a.legend([plt.Rectangle((0, 0), 1, 1, color=c) for _, c in ISO_GROUPS],
             [k.replace("Pu", "Pu-") if k.startswith("Pu") else k for k, _ in ISO_GROUPS],
             loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=8, frameon=False,
             fontsize=8, labelcolor=INK, handlelength=1.0, columnspacing=1.0)
    # (b) Pu-240 / Pu vs cycle: initial core (x = 0) then each EOC (x = cycle + 1)
    for r in runs:
        xs = [0] + [c + 1 for c in range(r.n)]
        ys = [pu240_pct(merged(r.inventory(0), "boc"))] + \
             [pu240_pct(merged(r.inventory(c), "eoc")) for c in range(r.n)]
        b.plot(xs, ys, color=r.color, linewidth=2, marker="o", markersize=3.5, label=r.label)
    xmax = max(r.n for r in runs) + 1
    b.axhspan(RG_LIMIT, 40, color="#ececec", zorder=0)
    b.axhline(RG_LIMIT, color=INK, linewidth=1.2, linestyle="--")
    b.axhline(WG_LIMIT, color=MUTED, linewidth=1.0, linestyle=":")
    b.text(xmax, RG_LIMIT - 0.4, "↑ reactor grade  ≥ 19 % Pu-240", ha="right", va="top", fontsize=8.5, color=INK)
    b.text(xmax, WG_LIMIT - 0.4, "weapons grade  < 7 % Pu-240", ha="right", va="top", fontsize=8.5, color=MUTED)
    ymax = max(RG_LIMIT + 4, max(max(l.get_ydata()) for l in b.get_lines() if len(l.get_ydata()) > 2) + 2)
    b.set_ylim(0, ymax)
    b.set_xlim(-0.3, xmax + 0.3)
    style(b, "Cycle (0 = initial core; n = end of cycle n−1)", "Pu-240 / Pu in core (wt %)", cycles=True)
    b.set_title("(b) Pu-240 content of the in-core plutonium", color=INK, loc="left", fontsize=10)
    b.legend(loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=3, frameon=False, fontsize=8, labelcolor=INK)
    fig.text(0.01, -0.06, "Whole-core Pu (drivers + blankets), the mix the NFRC co-processes.  "
             "Grades after DOE: weapons < 7 %, fuel 7–19 %, reactor ≥ 19 % Pu-240.",
             fontsize=8, color=MUTED)
    fig.tight_layout()
    save(fig, "fig3_isotopics")


# ---------------------------------------------------------------------------
# Supporting figures
# ---------------------------------------------------------------------------

def _sim(run: Run, cycle: int, n: int = 0) -> Path:
    return run.dir / f"cycle_{cycle:03d}" / f"openmc_simulation_n{n}.h5"


def assembly_power(run: Run, cycle: int) -> dict:
    """{(q, r): (type, relative power)} at BOC; driver mean = 1."""
    with openmc.StatePoint(str(_sim(run, cycle))) as sp:
        t = sp.get_tally(name="fission_by_assembly")
        mats = {m.id: m.name for m in sp.summary.materials}
        vals = t.mean[:, 0, 0]
        out = {}
        pos = _sim(run, cycle).parent / "positions.json"   # shuffled runs: where it sat this cycle
        where = json.loads(pos.read_text()) if pos.exists() else {}
        for b, v in zip(t.filters[0].bins, vals):
            m = NAME_RE.match(mats[int(b)])
            asm = re.sub(r"_z\d+$", "", mats[int(b)])
            key = ((where[asm]["q"], where[asm]["r"]) if asm in where
                   else (int(m["q"]), int(m["r"])))   # axial zones of one assembly add up
            out[key] = (m["type"], out.get(key, (None, 0.0))[1] + v)
    drv = [v for ty, v in out.values() if "blanket" not in ty]
    mean = np.mean(drv)
    return {k: (ty, v / mean) for k, (ty, v) in out.items()}


def _hexmap(ax, pw: dict, norm, cmap, title: str):
    from geometry.hexmap import axial_to_xy, full_hex_coords
    rad = 1 / math.sqrt(3)
    ax.set_aspect("equal")
    ax.axis("off")
    for q, r in full_hex_coords(9):
        x, y = axial_to_xy(q, r, 1.0)
        item = pw.get((q, r))
        if item is None:
            ax.add_patch(RegularPolygon((x, y), 6, radius=rad * 0.97, orientation=math.pi / 6,
                                        facecolor=EMPTY_FILL, edgecolor="white", linewidth=0.6))
            continue
        ty, v = item
        ax.add_patch(RegularPolygon((x, y), 6, radius=rad * 0.97, orientation=math.pi / 6,
                                    facecolor=cmap(norm(v)), edgecolor="white", linewidth=0.6))
        if "blanket" in ty:
            ax.add_patch(RegularPolygon((x, y), 6, radius=rad * 0.78, orientation=math.pi / 6,
                                        facecolor="none", edgecolor=MUTED, linewidth=0.8, linestyle=":"))
        ax.text(x, y, f"{v:.2f}", ha="center", va="center", fontsize=4.6,
                color="white" if norm(v) > 0.55 else INK)
    ax.set_xlim(-9.2, 9.2)
    ax.set_ylim(-9.2, 9.2)
    drv = [v for ty, v in pw.values() if "blanket" not in ty]
    ax.set_title(f"{title}\nassembly peaking {max(drv):.2f} (driver mean = 1)", color=INK, fontsize=10)


def fig5(runs):
    cmap = LinearSegmentedColormap.from_list("seq_blue", SEQ_RAMP)
    maps = {r.key: (r, r.n - 1, assembly_power(r, r.n - 1)) for r in runs if _sim(r, r.n - 1).exists()}
    vmax = max(v for _, _, pw in maps.values() for _, v in pw.values())
    norm = Normalize(0, math.ceil(vmax * 10) / 10)

    def emit(items, name, sup):
        fig, axes = plt.subplots(1, len(items), figsize=(5.4 * len(items) + 1.2, 6.0),
                                 layout="constrained")
        for ax, (r, c, pw) in zip(np.atleast_1d(axes), items):
            _hexmap(ax, pw, norm, cmap, f"{r.label}, BOC cycle {c}")
        sm = plt.cm.ScalarMappable(norm=norm, cmap=cmap)
        cb = fig.colorbar(sm, ax=axes, shrink=0.55, pad=0.01)
        cb.set_label("Relative assembly power", color=INK)
        cb.outline.set_visible(False)
        fig.suptitle(sup, color=INK, fontsize=11)
        fig.supxlabel("Dotted outline: blanket.  Grey: no fuel (reflector, shield, rods, GEMs, source).",
                      fontsize=8, color=MUTED)
        save(fig, name)

    for key, item in maps.items():
        emit([item], f"fig5_radial_power_{key}", "Radial power distribution at BOC")
    if "breeder" in maps and "breeder_alt" in runs_by_key(runs):
        alt = runs_by_key(runs)["breeder_alt"]
        c = min(maps["breeder"][1], alt.n - 1)
        pair = [(runs_by_key(runs)["breeder"], c, assembly_power(runs_by_key(runs)["breeder"], c)),
                (alt, c, assembly_power(alt, c))]
        emit(pair, "fig5_radial_power_breeder_vs_alt",
             f"Breeder inner-driver layouts at the same cycle (BOC cycle {c})")


def runs_by_key(runs):
    return {r.key: r for r in runs}


def fig6(runs):
    fig, ax = plt.subplots(figsize=(8, 4.8))
    for r in runs:
        swing = 1e5 * (r.col("boec_keff") - r.col("eoec_keff"))
        err = 1e5 * np.hypot(r.col("boec_keff_unc"), r.col("eoec_keff_unc"))
        ax.fill_between(r.cycles(), swing - err, swing + err, color=r.color, alpha=0.15, linewidth=0)
        ax.plot(r.cycles(), swing, color=r.color, linewidth=2, marker="o", markersize=3.5,
                label=f"{r.label} ({r.cycle_days:.0f}-d cycle)")
    ax.axhline(0, color=MUTED, linewidth=0.8)
    style(ax, "Cycle", "BOEC − EOEC k-eff (pcm)", cycles=True)
    ax.set_title("Burnup reactivity swing per cycle (band: ±1σ)", color=INK, loc="left")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=3, frameon=False, fontsize=8.5, labelcolor=INK)
    save(fig, "fig6_reactivity_swing")


def fig7(runs):
    fig, ax = plt.subplots(figsize=(8, 5))
    for r in runs:
        p = _sim(r, r.n - 1)
        if not p.exists():
            continue
        with openmc.StatePoint(str(p)) as sp:
            t = sp.get_tally(name="flux_spectrum_fuel")
            mats = {m.id: m.name for m in sp.summary.materials}
            mf, ef = t.filters
            e = np.array(ef.values)
            flux = t.mean[:, 0, 0].reshape(len(mf.bins), len(e) - 1)
            drv = [i for i, b in enumerate(mf.bins) if "blanket" not in mats[int(b)]]
            phi = flux[drv].sum(axis=0)
        per_leth = phi / np.log(e[1:] / e[:-1])
        per_leth /= phi.sum()
        ax.step(e, np.r_[per_leth, per_leth[-1]], where="post", color=r.color, linewidth=2,
                label=f"{r.label} (BOC cycle {r.n - 1})")
    ax.set_xscale("log")
    ax.set_xlim(10, 2e7)   # the groups below 10 eV hold a negligible share of the driver flux
    style(ax, "Neutron energy (eV)", "Flux per unit lethargy (normalised)")
    ax.set_title(f"Driver neutron spectrum ({len(e) - 1} groups; below 10 eV not shown)", color=INK, loc="left")
    ax.legend(loc="upper left", frameon=False, fontsize=8.5, labelcolor=INK)
    save(fig, "fig7_spectrum")


def _fissile_pct(fp: dict) -> tuple[float, str]:
    from materials.tier1_homog import PU_VECTORS, U_VECTORS
    if "pu_hm_frac" in fp:
        v = PU_VECTORS[fp.get("pu_vector", "reactor_grade")]
        tot = sum(v.values())
        return 100 * fp["pu_hm_frac"] * (v.get("Pu239", 0) + v.get("Pu241", 0)) / tot, "Pu-239 + Pu-241"
    uv = fp["u_vector"]
    blend = {uv: 1.0} if isinstance(uv, str) else uv
    return 100 * sum(w * U_VECTORS[n].get("U235", 0) for n, w in blend.items()), "U-235"


def fig8(allow_stale: bool):
    cases = [("matchedk_haleu", "HALEU"), ("matchedk_wg_u", "Down-blended HEU"),
             ("matchedk_rg_pu", "Reactor-grade Pu"), ("matchedk_wg_pu", "Weapons-grade Pu")]
    rows = []
    for stem, label in cases:
        doc = json.loads(Path(f"core_loadouts/{stem}.json").read_text())
        ls = doc.get("loading_search")
        if not ls:
            print(f"  fig8: {stem} has no loading_search, skipped")
            continue
        if ls["searched_at"][:10] < FRAME_FIX_DATE and not allow_stale:
            print(f"  fig8: {stem} searched {ls['searched_at'][:10]}, before the {FRAME_FIX_DATE} "
                  f"hex-frame / hot-library fixes; rerun the search (or pass --allow-stale)")
            continue
        pct, what = _fissile_pct(doc["assembly_types"]["inner_fuel"]["fuel_params"])
        rows.append((label, pct, what, ls["k_target"], ls["keff"], ls["keff_unc"]))
    if not rows:
        print("  fig8: no current matched-k searches, figure not written")
        return
    fig, ax = plt.subplots(figsize=(7.5, 0.6 * len(rows) + 1.6))
    y = np.arange(len(rows))[::-1]
    ax.hlines(y, 0, [r[1] for r in rows], color=GRID, linewidth=2)
    ax.plot([r[1] for r in rows], y, "o", color="#257de0", markersize=9)
    for yy, r in zip(y, rows):
        ax.text(r[1] + 0.4, yy, f"{r[1]:.1f} % {r[2]}", va="center", fontsize=8.5, color=INK)
    ax.set_yticks(y, [r[0] for r in rows], color=INK)
    ax.set_xlim(0, max(r[1] for r in rows) * 1.35)
    style(ax, "Fissile atoms / heavy-metal atoms in the driver (%)")
    ax.grid(axis="y", visible=False)
    ax.set_title(f"Startup fissile loading at matched BOC k-eff = {rows[0][3]:g}", color=INK, loc="left")
    save(fig, "fig8_startup")


FIGS = {"fig1": fig1, "fig2": fig2, "fig3": fig3, "fig5": fig5, "fig6": fig6, "fig7": fig7}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("figs", nargs="*", help=f"subset of {sorted(FIGS) + ['fig8']} (default: all)")
    ap.add_argument("--allow-stale", action="store_true",
                    help="fig8: use matched-k searches made before the 2026-11-15 fixes")
    ap.add_argument("--exclude", nargs="+", default=[], metavar="MISSION",
                    help=f"missions to leave out, from {[m[0] for m in MISSIONS]}")
    opts = ap.parse_args()
    want = opts.figs or sorted(FIGS) + ["fig8"]
    runs = load_runs(opts.exclude) if any(f != "fig8" for f in want) else []
    for r in runs:
        print(f"  {r.key}: {r.n} cycles, reload k target {r.k_target:g}")
    for f in want:
        if f == "fig8":
            fig8(opts.allow_stale)
        else:
            FIGS[f](runs)


if __name__ == "__main__":
    main()
