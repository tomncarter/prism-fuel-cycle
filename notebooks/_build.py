"""Writes the analysis notebooks (outputs cleared).  Edit here, then:

    ./run_openmc.sh python notebooks/_build.py            # rewrite notebooks/*.ipynb
    ./run_openmc.sh python notebooks/_build.py --execute  # and replay each one (smoke test)
    ... --only 09                                         # just the notebooks whose name starts so (keeps saved
                                                          # outputs in the others)

--execute replays the cells in-process: every cell runs, each w.interact callback is called once
with its widgets' default values, every figure is serialized (to_json) and every displayed
Styler/DataFrame rendered to HTML.  It does not use nbconvert: nbclient 0.11 waits out its full
cell timeout whenever an ipywidgets Output (w.interact) carries a large plotly figure (hex maps;
the kernel itself goes idle at once, so JupyterLab is unaffected), i.e. 20 min per such cell.

Shared code lives in analysis/ (runs, timing, compare, maps, style, pins, breeding, tracker, rods, solid, placement); keep notebook cells thin.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import nbformat as nbf

HERE = Path(__file__).resolve().parent

SETUP = """\
import sys, pathlib
sys.path.insert(0, str(pathlib.Path.cwd().parent))     # repo root: analysis/, plot_axial_power
import numpy as np, pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import ipywidgets as w
from IPython.display import display, Markdown
from analysis import runs, timing, compare, maps, style
style.use_plotly()
pd.set_option("display.max_columns", 40); pd.set_option("display.width", 200)"""


def nb(cells):
    book = nbf.v4.new_notebook()
    book.metadata["kernelspec"] = {"name": "python3", "display_name": "Python 3", "language": "python"}
    for kind, src in cells:
        src = src.strip("\n")
        book.cells.append(nbf.v4.new_markdown_cell(src) if kind == "md" else nbf.v4.new_code_cell(src))
    return book


NOTEBOOKS = {}

# --------------------------------------------------------------------------- 00
NOTEBOOKS["00_run_catalog.ipynb"] = [
("md", """
# 00 — Run catalog

Every run under `runs/`: what it is (cycle run, single depletion, transport screen), its
statistics and backends, model detail (pins, axial zones, rods, shuffle), progress, and, for
cycle runs still going, an ETA from their own mean cycle time.  Nothing here needs
`postprocess.py`.
"""),
("code", SETUP),
("code", """
cat = runs.list_runs()
cat["mean_cycle_h"] = np.nan
for i, r in cat[cat["kind"] == "cycle"].iterrows():
    cw = timing.cycle_wall(r["run"])            # paused/resumed cycles left out
    if not cw.empty:
        cat.loc[i, "mean_cycle_h"] = cw["hours"].median()
left = (cat["cycles_target"] - cat["cycles_done"]).clip(lower=0)
cat["eta_h"] = np.where(cat["active"], left * cat["mean_cycle_h"], np.nan)
cols = ["run", "kind", "loadout", "profile", "depletion_backend", "search_backend", "pins",
        "axial_zones", "rods", "shuffle", "cycles_done", "cycles_target", "mean_cycle_h", "eta_h",
        "last_write", "active"]
print(f"{len(cat)} runs, {int(cat['active'].sum())} written to in the last 15 min")
"""),
("md", "## Filter\nPick a kind and type part of a name; the table follows."),
("code", """
kind_w = w.Dropdown(options=["all", "cycle", "depletion", "transport"], value="cycle", description="kind")
text_w = w.Text(placeholder="part of a run name", description="name")
active_w = w.Checkbox(value=False, description="active only")

def show(kind, text, active):
    t = cat if kind == "all" else cat[cat["kind"] == kind]
    if text:
        t = t[t["run"].str.contains(text, case=False, regex=False)]
    if active:
        t = t[t["active"]]
    display(t[cols].sort_values("last_write", ascending=False)
            .style.format({"mean_cycle_h": "{:.1f}", "eta_h": "{:.1f}"}, na_rep="")
            .hide(axis="index"))

w.interact(show, kind=kind_w, text=text_w, active=active_w);
"""),
("md", """
## Progress of the cycle runs
Cycles finished out of the target (`--cycles`).  Runs with no recorded target are left out.
"""),
("code", """
c = cat[(cat["kind"] == "cycle") & cat["cycles_target"].notna()].copy()
c = c.sort_values("last_write")
fig = go.Figure()
fig.add_bar(y=c["run"], x=c["cycles_target"], orientation="h", name="target",
            marker_color=style.GRID, hovertemplate="%{y}<br>target %{x} cycles<extra></extra>")
fig.add_bar(y=c["run"], x=c["cycles_done"], orientation="h", name="done",
            marker_color=style.CATEGORICAL[0],
            customdata=np.stack([c["mean_cycle_h"].fillna(-1), c["eta_h"].fillna(-1)], axis=1),
            hovertemplate="%{y}<br>%{x} cycles done<br>mean cycle %{customdata[0]:.1f} h"
                          "<br>ETA %{customdata[1]:.1f} h<extra></extra>")
fig.update_layout(barmode="overlay", height=max(360, 200 + 26 * len(c)), xaxis_title="cycles",
                  title="Cycle runs: finished vs target", margin=dict(l=20), yaxis=dict(automargin=True))
fig.show()
"""),
]

# --------------------------------------------------------------------------- 01
NOTEBOOKS["01_timing_and_cost.ipynb"] = [
("md", """
# 01 — Timing and cost

How long a cycle takes, where the time goes, and what a cycle would cost at other statistics
or on the other backend.

* **Measured**: cycles with `timing.json` (cycle_runner since 2026-12-16) give exact phases
  (depletion, rod searches, reload search, ...) and every search transport.  Older cycles are
  **estimated** from the saved solves' own run times (CECM: two transports per step, one at EOC)
  and the files' write times; "searches & other" is the rest of the wall time.
* **Throughput**: histories per second of every saved solve, by backend and model.
* **Projection**: hours per cycle for any profile on any measured model, then energy and cost.

Energy uses the power measured on this host on 2026-12-14 (busy CPU socket 170 W; B60 93 W + its
socket 64 W), not the whole machine's idle draw.
"""),
("code", SETUP),
("md", "## Parameters"),
("code", """
ELECTRICITY_USD_PER_KWH = 0.15     # your tariff
CLOUD_USD_PER_HOUR = None          # e.g. a c2d-highcpu-32 spot VM: set from the GCP console to compare
POWER_W = dict(timing.POWER_W)     # {'cpu': W per busy node, 'gpu': W per busy card + its socket}

# runs to measure: every cycle run with saved solves; edit to narrow down
cat = runs.list_runs(kinds=("cycle",))
RUNS = cat["run"].tolist()
"""),
("md", "## Wall time per cycle"),
("code", """
bd = pd.concat([timing.cycle_breakdown(r) for r in RUNS], ignore_index=True)
gaps = bd[bd["suspect_gap"].astype(bool)][["run", "cycle"]].drop_duplicates()
per_run = (bd[~bd["suspect_gap"].astype(bool)].groupby(["run", "cycle", "source"], as_index=False)["hours"].sum()
             .groupby("run").agg(cycles=("cycle", "nunique"), median_h=("hours", "median"),
                                 min_h=("hours", "min"), max_h=("hours", "max"),
                                 source=("source", lambda s: "/".join(sorted(set(s))))))
per_run = per_run.join(cat.set_index("run")[["profile", "depletion_backend", "search_backend",
                                             "pins", "axial_zones", "rods"]])
print(f"{len(gaps)} cycles left out: wall time > 3x their transports + 2 h (paused, resumed or queued)")
per_run.sort_values("median_h", ascending=False).style.format(
    {"median_h": "{:.1f}", "min_h": "{:.1f}", "max_h": "{:.1f}"})
"""),
("md", "Pick a run to see each cycle split into phases (hover for hours)."),
("code", """
EST_PHASES = ["depletion transport", "depletion CRAM", "between steps (searches, I/O)",
              "after depletion (reload search)"]
PHASE_COLOR = {**style.PHASE_COLOR, **dict(zip(EST_PHASES, style.CATEGORICAL))}

def phases(run):
    d = bd[bd["run"] == run]
    if d.empty:
        print("no finished cycles with saved solves"); return
    fig = go.Figure()
    order = [p for p in EST_PHASES + style.PHASE_ORDER if p in set(d["phase"])]
    for ph in order:
        s = d[d["phase"] == ph]
        fig.add_bar(x=s["cycle"], y=s["hours"], name=ph, marker_color=PHASE_COLOR[ph],
                    hovertemplate=f"cycle %{{x}}<br>{ph}: %{{y:.2f}} h<extra></extra>")
    tot = d.groupby("cycle")["hours"].sum()
    flag = d.groupby("cycle")["suspect_gap"].any()
    fig.add_scatter(x=tot.index, y=tot.values, mode="text",
                    text=[f"{v:.1f} h" + (" (gap?)" if flag[c] else "") for c, v in tot.items()],
                    textposition="top center", showlegend=False, hoverinfo="skip",
                    textfont=dict(color=style.MUTED))
    src = ", ".join(sorted(d["source"].unique()))
    fig.update_layout(barmode="stack", title=f"{run}: hours per cycle ({src})",
                      xaxis_title="cycle", yaxis_title="hours", xaxis=dict(dtick=1))
    fig.show()

pref = [r for r in per_run.index if "unf_recycle" in r and "__pins__z5" in r]
default = pref[0] if pref else (per_run.index[0] if len(per_run) else None)
w.interact(phases, run=w.Dropdown(options=sorted(per_run.index), value=default, layout=w.Layout(width="90%")));
"""),
("md", """
## Throughput
Each saved solve's histories per second (`particles × batches / simulation time`).  CPU solves run
in one container on one NUMA node (44 threads); GPU solves on one B60.  Axial companions are the
CPU `power_axial` runs beside GPU depletion solves.
"""),
("code", """
sv = pd.concat([timing.solves(r) for r in RUNS], ignore_index=True)
sv["model"] = np.where(sv["pins"], "pins", "smeared") + np.where(sv["axial_zones"] > 1, " z" + sv["axial_zones"].astype(str), "")
sv["what"] = sv["backend"] + " · " + sv["model"] + np.where(sv["role"] == "axial", " · axial", "")
tp = (sv.groupby(["what", "particles"], as_index=False)
        .agg(solves=("step", "size"), runs=("run", "nunique"), rate_per_s=("rate_per_s", "median"),
             total_s=("total_s", "median"), init_s=("init_s", "median")))
tp.sort_values("rate_per_s").style.format({"rate_per_s": "{:,.0f}", "total_s": "{:,.0f}", "init_s": "{:.0f}"})
"""),
("code", """
groups = list(dict.fromkeys(sv.sort_values("backend")["what"]))
colors = style.series_colors(groups)
fig = go.Figure()
for g in groups:
    s = sv[sv["what"] == g]
    fig.add_scatter(x=s["histories"], y=s["total_s"] / 60, mode="markers", name=g,
                    marker=dict(color=colors[g], size=8, line=dict(width=1.5, color=style.SURFACE)),
                    customdata=np.stack([s["run"], s["cycle"].fillna(-1), s["step"], s["rate_per_s"]], axis=1),
                    hovertemplate="%{customdata[0]}<br>cycle %{customdata[1]} step %{customdata[2]}"
                                  "<br>%{x:.3s} histories, %{y:.1f} min<br>%{customdata[3]:,.0f} /s<extra></extra>")
fig.update_layout(title="Minutes per saved solve vs histories", xaxis_title="histories (particles × batches)",
                  yaxis_title="minutes", xaxis_type="log", yaxis_type="log", height=520)
fig.show()
"""),
("md", """
## Search transports
From `timing.json` only (runs started after 2026-12-16): each rod or reload search transport,
by backend, warm or cold.
"""),
("code", """
se = pd.concat([timing.searches(r) for r in RUNS], ignore_index=True)
if se.empty:
    print("No timing.json yet: searches are timed from runs started after 2026-12-16.")
else:
    display(se.groupby(["kind", "backend_kind", "warm"])["seconds"]
              .describe()[["count", "mean", "50%", "min", "max"]].round(0))
"""),
("md", """
## Projection: hours per cycle at other statistics
Takes a measured model (rate and setup per solve) and scales the transport time to another
profile's histories.  CECM = 2 transports per step + 1 at EOC.  Rod searches cost `search_s`
each (`searches_per_step` per step); the reload search 3 of them.  The rows below are a fixed
table; the widget underneath lets you try anything.
"""),
("code", """
import importlib, build_prism_core
importlib.reload(build_prism_core)
PROFILES = build_prism_core.RUN_PROFILES
rates = (sv[sv["role"] == "depletion"].groupby("what")
           .agg(rate=("rate_per_s", "median"), init=("init_s", "median")))
display(rates.style.format({"rate": "{:,.0f}", "init": "{:.0f}"}))

def project(what, profile, n_steps, searches_per_step, search_s, cycles):
    r = rates.loc[what]
    p = PROFILES[profile]
    parts = timing.project_cycle(r["rate"], r["init"], p["particles"], p["batches"], n_steps,
                                 search_s=search_s, searches_per_step=searches_per_step)
    return parts, sum(parts.values()) * cycles

rows = []
for what in rates.index:
    for prof in ("cycle", "burnup", "gpu_burnup", "production"):
        if ("gpu" in what) != prof.startswith("gpu") and prof != "production":
            continue
        parts, total = project(what, prof, 14, 2.0, 240, 1)
        rows.append(dict(model=what, profile=prof, histories=PROFILES[prof]["particles"] * PROFILES[prof]["batches"],
                         hours_per_cycle=total, days_per_cycle=total / 24,
                         kwh_per_cycle=total * POWER_W["gpu" if what.startswith("gpu") else "cpu"] / 1000))
proj = pd.DataFrame(rows)
proj["usd_per_cycle"] = proj["kwh_per_cycle"] * ELECTRICITY_USD_PER_KWH
if CLOUD_USD_PER_HOUR:
    proj["cloud_usd_per_cycle"] = proj["hours_per_cycle"] * CLOUD_USD_PER_HOUR
display(Markdown("**14 steps (rod programme, ≤60-day steps over 700 d), 2 rod-search transports of 4 min per step**"))
proj.style.format({"histories": lambda v: f"{v / 1e6:,.1f} M", "hours_per_cycle": "{:,.1f}", "days_per_cycle": "{:,.1f}",
                   "kwh_per_cycle": "{:,.0f}", "usd_per_cycle": "${:,.0f}", "cloud_usd_per_cycle": "${:,.0f}"}).hide(axis="index")
"""),
("code", """
def explore(what, profile, n_steps, searches_per_step, search_min, cycles):
    parts, total = project(what, profile, n_steps, searches_per_step, search_min * 60, cycles)
    backend = "gpu" if what.startswith("gpu") else "cpu"
    kwh = total * POWER_W[backend] / 1000
    fig = go.Figure()
    for i, (k, v) in enumerate(parts.items()):
        fig.add_bar(y=["one cycle"], x=[v], orientation="h", name=k, marker_color=style.CATEGORICAL[i],
                    hovertemplate=f"{k}: %{{x:.1f}} h<extra></extra>")
    fig.update_layout(barmode="stack", height=230, xaxis_title="hours",
                      title=f"{sum(parts.values()):.1f} h per cycle · {cycles} cycles = {total:.0f} h "
                            f"({total / 24:.1f} d) · {kwh:,.0f} kWh ≈ ${kwh * ELECTRICITY_USD_PER_KWH:,.0f}")
    fig.show()

w.interact(explore,
           what=w.Dropdown(options=list(rates.index), description="model"),
           profile=w.Dropdown(options=list(PROFILES), value="burnup"),
           n_steps=w.IntSlider(value=14, min=2, max=40, description="steps"),
           searches_per_step=w.FloatSlider(value=2.0, min=0, max=5, step=0.5, description="searches/step"),
           search_min=w.FloatSlider(value=4, min=0.5, max=30, step=0.5, description="min/search"),
           cycles=w.IntSlider(value=5, min=1, max=30, description="cycles"));
"""),
]

# --------------------------------------------------------------------------- 02
NOTEBOOKS["02_cycle_trajectories.ipynb"] = [
("md", """
# 02 — Cycle trajectories

Cycle-by-cycle records of the multi-cycle runs (`cycle_state.json`): BOEC/EOEC k, conversion
ratio, TRU in core, reload scale and feed, and, for rod-programme runs, the bank position at each
step.  The last section checks the equilibrium criteria (T7.1) over the last cycles.
"""),
("code", SETUP),
("code", """
cat = runs.list_runs(kinds=("cycle",))
cat = cat[cat["cycles_done"].fillna(0) > 0]
recs = pd.concat([runs.cycle_records(r) for r in cat["run"]], ignore_index=True)
missions = [r for r in cat["run"] if r.endswith("_rods__cycles__sh-low_leakage__rods__cycle")]
METRICS = {"boec_keff": "BOEC k-eff", "eoec_keff": "EOEC k-eff", "conversion_ratio": "conversion ratio",
           "tru_mass_kg": "TRU in core at BOC (kg)", "reload_scale": "reload scale",
           "fresh_tru_kg": "fresh TRU loaded (kg)", "external_tru_kg": "external TRU feed (kg)",
           "fissile_eoc_kg": "fissile at EOC (kg)", "ma_tru_frac": "MA / TRU"}
print(f"{len(cat)} cycle runs with finished cycles; default selection: the {len(missions)} rod-programme missions")
"""),
("md", "Pick runs (ctrl/shift-click) and a quantity.  Colours follow the run, in the order picked."),
("code", """
runs_w = w.SelectMultiple(options=list(cat["run"]), value=missions or list(cat["run"][:3]),
                          rows=10, layout=w.Layout(width="95%"))
metric_w = w.Dropdown(options=[(v, k) for k, v in METRICS.items()], value="boec_keff")

def trajectory(chosen, metric):
    d = recs[recs["run"].isin(chosen)]
    colors = style.series_colors(chosen)
    fig = go.Figure()
    for r in chosen:
        s = d[d["run"] == r]
        if s.empty or metric not in s:
            continue
        err = s.get(metric + "_unc")
        fig.add_scatter(x=s["cycle"], y=s[metric], mode="lines+markers", name=r.split("__")[0],
                        line=dict(color=colors[r]), marker=dict(color=colors[r]),
                        error_y=dict(array=err, color=colors[r], thickness=1) if err is not None else None,
                        hovertemplate=f"{r}<br>cycle %{{x}}: %{{y:.5g}}<extra></extra>")
    if metric in ("boec_keff", "eoec_keff"):
        fig.add_hline(1.0, line=dict(color=style.MUTED, dash="dot", width=1))
    fig.update_layout(title=METRICS[metric], xaxis_title="cycle", yaxis_title=METRICS[metric],
                      xaxis=dict(dtick=1), height=480)
    fig.show()

w.interact(trajectory, chosen=runs_w, metric=metric_w);
"""),
("md", """
## Rod bank through each cycle
Rod-programme runs: bank insertion (fraction of active height) before each depletion step, one
line per cycle, light → dark for early → late cycles.
"""),
("code", """
rod_runs = [r for r in cat["run"] if cat.set_index("run").loc[r, "rods"]]

def bank(run):
    d = runs.rod_steps(run)
    if d.empty:
        print("no rod_program.json"); return
    cyc = sorted(d["cycle"].unique())
    ramp = style.SEQ_BLUE[3:]
    fig = go.Figure()
    for i, c in enumerate(cyc):
        s = d[d["cycle"] == c]
        col = ramp[round(i * (len(ramp) - 1) / max(len(cyc) - 1, 1))]
        fig.add_scatter(x=s["t_days"], y=s["insertion"], mode="lines+markers", name=f"cycle {c}",
                        line=dict(color=col, shape="hv"), marker=dict(color=col),
                        customdata=np.stack([s["k"], s["k_unc"] * 1e5, s["status"]], axis=1),
                        hovertemplate=f"cycle {c}<br>day %{{x:.0f}}: insertion %{{y:.3f}}"
                                      "<br>k %{customdata[0]:.5f} ± %{customdata[1]:.0f} pcm<br>%{customdata[2]}<extra></extra>")
    fig.update_layout(title=f"{run}: control bank insertion", xaxis_title="days into cycle",
                      yaxis_title="insertion (0 = out)", yaxis_range=[-0.03, 1.03], height=460)
    fig.show()

if rod_runs:
    w.interact(bank, run=w.Dropdown(options=rod_runs, layout=w.Layout(width="90%")));
"""),
("md", """
## Equilibrium check (T7.1)
Spread over the last `window` cycles against cycle_runner's tolerances: BOEC k within 100 pcm,
CR within 0.01, TRU in core within 1%.
"""),
("code", """
from fuel_cycle.cycle_runner import CycleRunnerConfig
tol = CycleRunnerConfig()
def spread(s):
    return s.max() - s.min()
rows = []
for r, g in recs.groupby("run"):
    last = g.sort_values("cycle").tail(tol.equilibrium_window)
    if len(last) < tol.equilibrium_window:
        continue
    k_pcm = spread(last["boec_keff"]) * 1e5
    cr = spread(last["conversion_ratio"].dropna()) if last["conversion_ratio"].notna().any() else np.nan
    tru = spread(last["tru_mass_kg"]) / last["tru_mass_kg"].mean()
    rows.append(dict(run=r, cycles=int(g["cycle"].max()) + 1, k_spread_pcm=k_pcm, cr_spread=cr,
                     tru_spread_pct=100 * tru,
                     at_equilibrium=(k_pcm <= tol.keff_tolerance_pcm) and (cr <= tol.cr_tolerance)
                                     and (tru <= tol.tru_mass_tolerance)))
eq = pd.DataFrame(rows).sort_values("run")
eq.style.format({"k_spread_pcm": "{:.0f}", "cr_spread": "{:.3f}", "tru_spread_pct": "{:.2f}"}).hide(axis="index")
"""),
]

# --------------------------------------------------------------------------- 03
NOTEBOOKS["03_gpu_vs_cpu.ipynb"] = [
("md", """
# 03 — GPU vs CPU checks

Two runs of the same core side by side: k-eff at every depletion step and core inventories.
Default pair: `rrtest_direct` (CPU, direct reaction-rate tallies, the reference) vs `rrtest_gpu`
(B60, hybrid flux mode: ECCO-1968 flux + 12 actinides' fission/(n,γ)/(n,2n) tallied directly).
Any two runs of the same loadout work: `rrtest_hybrid` and `rrtest_flux` (CPU flux modes),
or a cycle run against its `__gpudep` twin.

Mind the statistics: `rrtest_direct` ran the `cycle` profile (5k × 40 active, ~130 pcm per step),
`rrtest_gpu` `gpu_burnup` (500k × 10 active, ~30 pcm, σ a rough estimate from 10 batches).
"""),
("code", SETUP),
("code", """
dep = runs.list_runs(kinds=("cycle", "depletion"))
names = list(dep["run"])
ref_w = w.Dropdown(options=names, value="rrtest_direct" if "rrtest_direct" in names else names[0],
                   description="reference", layout=w.Layout(width="70%"))
test_w = w.Dropdown(options=names, value="rrtest_gpu" if "rrtest_gpu" in names else names[-1],
                    description="test", layout=w.Layout(width="70%"))
display(ref_w, test_w)
"""),
("md", "Re-run the cells below after changing the pair."),
("code", """
REF, TEST = ref_w.value, test_w.value
kd = compare.keff_diff(REF, TEST)
inv = compare.inventory_diff(REF, TEST)
print(f"{REF} vs {TEST}: {len(kd)} common steps, cycles {sorted(kd['cycle'].dropna().unique().tolist()) or ['-']}")
"""),
("md", "## k-eff per step"),
("code", """
fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.6, 0.4], vertical_spacing=0.06)
for name, col, c in ((REF, "ref", style.BACKEND_COLOR["cpu"]), (TEST, "test", style.BACKEND_COLOR["gpu"])):
    fig.add_scatter(x=kd["time_days"], y=kd[f"keff_{col}"], mode="lines+markers", name=name,
                    line=dict(color=c), marker=dict(color=c),
                    error_y=dict(array=kd[f"keff_unc_{col}"], color=c, thickness=1),
                    hovertemplate=f"{name}<br>day %{{x:.0f}}: k %{{y:.5f}}<extra></extra>", row=1, col=1)
x = kd["time_days"]
for n, op in ((2, 0.10), (1, 0.18)):
    fig.add_scatter(x=pd.concat([x, x[::-1]]), y=pd.concat([n * kd["sigma_pcm"], -n * kd["sigma_pcm"][::-1]]),
                    fill="toself", fillcolor=f"rgba(107,107,107,{op})", line=dict(width=0), hoverinfo="skip",
                    name=f"±{n}σ combined", row=2, col=1)
fig.add_scatter(x=x, y=kd["diff_pcm"], mode="lines+markers", name="test − reference",
                line=dict(color=style.INK), marker=dict(color=style.INK),
                customdata=kd["n_sigma"], hovertemplate="day %{x:.0f}: %{y:+.0f} pcm (%{customdata:+.1f}σ)<extra></extra>",
                row=2, col=1)
fig.update_yaxes(title_text="k-eff", row=1, col=1)
fig.update_yaxes(title_text="Δk (pcm)", row=2, col=1)
fig.update_xaxes(title_text="days", row=2, col=1)
fig.update_layout(height=680, title=f"k-eff: {TEST} vs {REF}")
style.legend_below(fig, y=-0.12)
fig.show()
print(f"mean Δk {kd['diff_pcm'].mean():+.0f} pcm, mean |Δk|/σ {kd['n_sigma'].abs().mean():.2f}, "
      f"steps beyond 2σ: {(kd['n_sigma'].abs() > 2).sum()} of {len(kd)}")
"""),
("md", """
## Inventories at end of cycle
Relative difference of the core inventory (test vs reference) at the last step of each cycle.
"""),
("code", """
eoc = compare.eoc_table(inv)
last_cycle = eoc["cycle"].max() if eoc["cycle"].notna().any() else None
e = eoc[eoc["cycle"] == last_cycle] if last_cycle is not None else eoc
e = e.sort_values("diff_pct")
fig = go.Figure(go.Bar(x=e["diff_pct"], y=e["nuclide"], orientation="h",
                       marker_color=np.where(e["diff_pct"] >= 0, style.CATEGORICAL[1], style.CATEGORICAL[0]),
                       customdata=np.stack([e["kg_ref"], e["kg_test"]], axis=1),
                       hovertemplate="%{y}: %{x:+.2f}%<br>ref %{customdata[0]:.4g} kg<br>test %{customdata[1]:.4g} kg<extra></extra>"))
fig.add_vline(0, line=dict(color=style.MUTED, width=1))
fig.update_layout(title=f"EOC inventory, {TEST} vs {REF} (cycle {last_cycle})", xaxis_title="difference (%)",
                  height=160 + 26 * len(e), margin=dict(l=110))
fig.show()
e.style.format({"kg_ref": "{:.4g}", "kg_test": "{:.4g}", "diff_pct": "{:+.2f}"}).hide(axis="index")
"""),
("md", "Pick a nuclide to see its difference build up through the cycle."),
("code", """
def through_cycle(nuclide):
    s = inv[inv["nuclide"] == nuclide]
    fig = make_subplots(rows=1, cols=2, subplot_titles=("mass (kg)", "test − reference (%)"))
    for name, col, c in ((REF, "kg_ref", style.BACKEND_COLOR["cpu"]), (TEST, "kg_test", style.BACKEND_COLOR["gpu"])):
        fig.add_scatter(x=s["time_days"], y=s[col], mode="lines+markers", name=name, line=dict(color=c),
                        marker=dict(color=c), row=1, col=1)
    fig.add_scatter(x=s["time_days"], y=s["diff_pct"], mode="lines+markers", name="difference",
                    line=dict(color=style.INK), marker=dict(color=style.INK), showlegend=False, row=1, col=2)
    fig.add_hline(0, line=dict(color=style.MUTED, width=1), row=1, col=2)
    fig.update_xaxes(title_text="days")
    fig.update_layout(title=nuclide, height=440)
    style.legend_below(fig, y=-0.22)
    fig.show()

w.interact(through_cycle, nuclide=w.Dropdown(options=list(eoc.sort_values("diff_pct", key=abs, ascending=False)["nuclide"].unique())));
"""),
("md", """
## Np237 BOC rate check
`bench/np237_boc_check.py` (jobq #32/#33): the BOC core on the CPU at `burnup` statistics vs the
GPU's step-0 direct-rate tally.  Shown once `runs/np237_boc_check/compare.json` exists.
"""),
("code", """
p = runs.RUNS / "np237_boc_check" / "compare.json"
if p.exists():
    c = pd.read_json(p)
    display(c.style.format({"cpu": "{:.4e}", "gpu": "{:.4e}", "cpu_rel_sd": "{:.2%}", "gpu_rel_sd": "{:.2%}",
                            "gpu_minus_cpu_pct": "{:+.2f}", "n_sigma": "{:+.1f}"}).hide(axis="index"))
else:
    print("not run yet")
"""),
("md", "## Every rrtest pair at a glance"),
("code", """
pairs = [(a, b) for a, b in (("rrtest_direct", "rrtest_gpu"), ("rrtest_direct", "rrtest_hybrid"),
                             ("rrtest_direct", "rrtest_flux"), ("rrtest_hybrid", "rrtest_gpu"))
         if a in names and b in names]
rows = []
for a, b in pairs:
    k = compare.keff_diff(a, b)
    i = compare.eoc_table(compare.inventory_diff(a, b))
    worst = i.iloc[i["diff_pct"].abs().argmax()]
    rows.append(dict(reference=a, test=b, mean_dk_pcm=k["diff_pcm"].mean(), mean_abs_nsigma=k["n_sigma"].abs().mean(),
                     eoc_dk_pcm=k["diff_pcm"].iloc[-1], u238=i.set_index("nuclide").loc["U238", "diff_pct"],
                     pu239=i.set_index("nuclide").loc["Pu239", "diff_pct"], worst=f"{worst['nuclide']} {worst['diff_pct']:+.2f}%"))
pd.DataFrame(rows).style.format({"mean_dk_pcm": "{:+.0f}", "mean_abs_nsigma": "{:.2f}", "eoc_dk_pcm": "{:+.0f}",
                                 "u238": "{:+.2f}%", "pu239": "{:+.2f}%"}).hide(axis="index")
"""),
]

# --------------------------------------------------------------------------- 04
NOTEBOOKS["04_burnup_and_power.ipynb"] = [
("md", """
# 04 — Burnup and power

Per-assembly burnup and power of a cycle run (`burnup/burnup.parquet`, written by
`fuel_cycle.burnup_map` at the end of a run and by the 06:00 post-processing).  Power per
assembly = its fission energy over the cycle ÷ cycle length, relative to the core mean of the
assemblies tracked (drivers and blankets).

* **Core map**: hover an assembly for its id, type, burnup, power, cycles in core.  Outlined =
  discharged at the end of that cycle.
* **Power vs burnup**: one dot per assembly per cycle.
* **Axial**: zone burnup (`__z5` runs) and the `power_axial` shape at each step.
"""),
("code", SETUP),
("code", """
cat = runs.list_runs(kinds=("cycle",))
have = [r for r in cat["run"] if (runs.run_path(r) / "burnup" / "burnup.parquet").exists()]
pref = [r for r in have if "__pins__z5" in r] or have
run_w = w.Dropdown(options=have, value=pref[0] if pref else None, layout=w.Layout(width="90%"), description="run")
display(run_w)
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
bt = runs.burnup_table(RUN)
METRIC = {"burnup_mwd_kg": "burnup (MWd/kg HM)", "burnup_cycle_mwd_kg": "burnup this cycle (MWd/kg)",
          "relative_power": "power / core mean", "power_mw": "power (MW)", "fima_pct": "FIMA (%)"}
print(f"{RUN}: cycles {bt['cycle'].min()}–{bt['cycle'].max()}, {bt['assembly'].nunique()} assemblies tracked")
partial = sorted(bt[bt["relative_power"].isna()]["cycle"].unique())
if partial:
    print(f"cycles {partial}: burnup so far but no power yet (cycle in progress)")
"""),
("md", "## Core map"),
("code", """
def core_map(cycle, metric):
    fig = maps.hex_map(bt[bt["cycle"] == cycle], metric, METRIC[metric],
                       vmax=float(bt[metric].max()), title=f"{RUN}<br>cycle {cycle}: {METRIC[metric]}")
    fig.show()

w.interact(core_map, cycle=w.IntSlider(min=int(bt["cycle"].min()), max=int(bt["cycle"].max()), value=int(bt["cycle"].min())),
           metric=w.Dropdown(options=[(v, k) for k, v in METRIC.items()], value="burnup_mwd_kg"));
"""),
("md", "## Power vs burnup"),
("code", """
def scatter(cycle):
    d = bt[bt["cycle"] == cycle]
    fig = go.Figure()
    for z in ["inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket"]:
        s = d[d["assembly_type"] == z]
        if s.empty:
            continue
        fig.add_scatter(x=s["burnup_mwd_kg"], y=s["relative_power"], mode="markers", name=z,
                        marker=dict(color=style.ZONE_COLOR[z], size=9, line=dict(width=1.5, color=style.SURFACE),
                                    symbol=np.where(s["discharged"].astype(bool), "circle-open", "circle")),
                        customdata=np.stack([s["assembly"], s["cycles_in_core"]], axis=1),
                        hovertemplate="%{customdata[0]}<br>%{x:.1f} MWd/kg, power ×%{y:.2f}"
                                      "<br>%{customdata[1]} cycles in core<extra></extra>")
    fig.add_hline(1.0, line=dict(color=style.MUTED, dash="dot", width=1))
    fig.update_layout(title=f"cycle {cycle}: power vs burnup (open = discharged after this cycle)",
                      xaxis_title="burnup at EOC (MWd/kg HM)", yaxis_title="power / core mean", height=520)
    fig.show()

with_power = sorted(bt.dropna(subset=["relative_power"])["cycle"].unique())
w.interact(scatter, cycle=w.SelectionSlider(options=with_power, value=with_power[-1]));
"""),
("md", "## Peak and mean burnup, peak power by cycle"),
("code", """
fuel = bt[bt["assembly_type"].isin(["inner_fuel", "outer_fuel"]) & bt["relative_power"].notna()]   # finished cycles
g = fuel.groupby("cycle").agg(mean_bu=("burnup_mwd_kg", "mean"), peak_bu=("burnup_mwd_kg", "max"),
                              peak_power=("relative_power", "max"), discharge_bu=("burnup_mwd_kg",
                              lambda s: s[fuel.loc[s.index, "discharged"].astype(bool)].mean()))
fig = make_subplots(rows=1, cols=2, subplot_titles=("driver burnup (MWd/kg HM)", "peak assembly power / core mean"))
for col, name, c in (("mean_bu", "mean", style.CATEGORICAL[0]), ("peak_bu", "peak", style.CATEGORICAL[1]),
                     ("discharge_bu", "mean at discharge", style.CATEGORICAL[2])):
    fig.add_scatter(x=g.index, y=g[col], mode="lines+markers", name=name, line=dict(color=c), marker=dict(color=c), row=1, col=1)
fig.add_scatter(x=g.index, y=g["peak_power"], mode="lines+markers", name="peak power", showlegend=False,
                line=dict(color=style.INK), marker=dict(color=style.INK), row=1, col=2)
fig.update_xaxes(title_text="cycle", dtick=1)
fig.update_layout(height=460)
style.legend_below(fig, y=-0.25)
fig.show()
g.round(2)
"""),
("md", """
## Axial
Left: burnup of each axial zone of one assembly (`__z5` runs).  Right: `power_axial` shape per
zone type at every step of the chosen cycle (GPU depletion runs: from the CPU companion
`openmc_axial_n*.h5`).
"""),
("code", """
bz = runs.burnup_zones(RUN)
asm_opts = sorted(bz["assembly"].unique()) if not bz.empty else []

def zones(assembly, cycle):
    s = bz[(bz["assembly"] == assembly) & (bz["cycle"] == cycle)].sort_values("zone")
    if s.empty:
        print("not in core this cycle"); return
    ycol = next(c for c in ("burnup_mwd_kg", "burnup_cycle_mwd_kg") if c in s)
    fig = go.Figure(go.Bar(x=s[ycol], y=[f"zone {z}" for z in s["zone"]], orientation="h",
                           marker_color=style.CATEGORICAL[0],
                           hovertemplate="%{y}: %{x:.1f} MWd/kg<extra></extra>"))
    fig.update_layout(title=f"{assembly}, cycle {cycle} (zone 0 = bottom)", xaxis_title="MWd/kg HM", height=360)
    fig.show()

if asm_opts:
    w.interact(zones, assembly=w.Dropdown(options=asm_opts, layout=w.Layout(width="60%")),
               cycle=w.IntSlider(min=int(bz["cycle"].min()), max=int(bz["cycle"].max())))
else:
    print("single-zone run: no zone table")
"""),
("code", """
def axial(cycle):
    a = runs.axial_profiles(RUN, cycle)
    if a.empty:
        print("no power_axial for this cycle"); return
    steps = sorted(a["step"].unique())
    zs = [z for z in style.ZONE_COLOR if z in set(a["zone"])]
    fig = make_subplots(rows=1, cols=len(zs), shared_yaxes=True, subplot_titles=zs)
    ramp = style.SEQ_BLUE[3:]
    for j, z in enumerate(zs, start=1):
        for i, st in enumerate(steps):
            s = a[(a["zone"] == z) & (a["step"] == st)]
            col = ramp[round(i * (len(ramp) - 1) / max(len(steps) - 1, 1))]
            label = "BOC" if i == 0 else ("EOC" if i == len(steps) - 1 else f"step {st}")
            fig.add_scatter(x=s["relative_power"], y=s["z_cm"], mode="lines", name=label,
                            line=dict(color=col), showlegend=(j == 1 and label in ("BOC", "EOC")), legendgroup=str(st),
                            hovertemplate=f"{z} step {st}<br>z %{{y:.0f}} cm: %{{x:.3f}}<extra></extra>", row=1, col=j)
    fig.update_yaxes(title_text="height above midplane (cm)", row=1, col=1)
    fig.update_xaxes(title_text="power / zone mean")
    fig.update_layout(title=f"cycle {cycle}: axial power shape, one line per step (light = BOC → dark = EOC)", height=500)
    style.legend_below(fig, y=-0.2)
    fig.show()

w.interact(axial, cycle=w.IntSlider(min=int(bt["cycle"].min()), max=int(bt["cycle"].max())));
"""),
]

# --------------------------------------------------------------------------- 05
NOTEBOOKS["05_inventories.ipynb"] = [
("md", """
# 05 — Inventories

Core inventories from `depletion_results.h5` (any depletion or cycle run): heavy metal and
selected fission products through a cycle, by zone, and the TRU vector cycle to cycle.
"""),
("code", SETUP),
("code", """
dep = runs.list_runs(kinds=("cycle", "depletion"))
run_w = w.Dropdown(options=list(dep["run"]), layout=w.Layout(width="90%"), description="run",
                   value="prism_unf_recycle_k103__cycles__pins__z5__burnup"
                         if "prism_unf_recycle_k103__cycles__pins__z5__burnup" in set(dep["run"]) else dep["run"].iloc[0])
display(run_w)
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
PU = ["Pu238", "Pu239", "Pu240", "Pu241", "Pu242"]
MA = ["Np237", "Am241", "Am242_m1", "Am243", "Cm242", "Cm243", "Cm244", "Cm245"]
U = ["U234", "U235", "U236", "U238"]
FP = ["Xe135", "Sm149", "Cs137", "Sr90", "Nd148"]
inv = runs.inventory(RUN, PU + MA + U + FP, by="zone")
cycles = sorted(inv["cycle"].dropna().unique().astype(int)) or [None]
n_steps = inv.groupby("cycle")["step"].max() if cycles != [None] else pd.Series(dtype=int)
complete = [c for c in cycles if c is None or n_steps.get(c, 0) == n_steps.max()]
print(f"{RUN}: cycles {cycles[0]}–{cycles[-1]}"
      + (f"; cycle {cycles[-1]} has {n_steps[cycles[-1]]} of {n_steps.max()} steps so far" if complete[-1] != cycles[-1] else ""))
"""),
("md", "## One cycle: nuclide masses through the cycle"),
("code", """
GROUPS = {"Pu": PU, "minor actinides": MA, "U": U, "fission products": FP}

def through(cycle, group, zone):
    d = inv if cycle is None else inv[inv["cycle"] == cycle]
    d = d[d["nuclide"].isin(GROUPS[group])]
    d = d.groupby(["nuclide", "step", "time_days"], as_index=False)["kg"].sum() if zone == "core" else d[d["zone"] == zone]
    colors = style.series_colors(GROUPS[group])
    fig = go.Figure()
    for n in GROUPS[group]:
        s = d[d["nuclide"] == n]
        if s.empty or s["kg"].max() <= 0:
            continue
        fig.add_scatter(x=s["time_days"], y=s["kg"], mode="lines+markers", name=n, line=dict(color=colors[n]),
                        marker=dict(color=colors[n]), hovertemplate=f"{n}<br>day %{{x:.0f}}: %{{y:.4g}} kg<extra></extra>")
    fig.update_layout(title=f"{group}, {zone}, cycle {cycle}", xaxis_title="days", yaxis_title="kg",
                      yaxis_type="log" if group != "Pu" else "linear", height=480)
    fig.show()

w.interact(through, cycle=w.Dropdown(options=cycles, value=complete[-1]), group=list(GROUPS),
           zone=["core", "inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket"]);
"""),
("md", """
## Cycle to cycle: Pu vector and MA/TRU at BOC
Fractions of TRU in the core at the start of each cycle (drivers and blankets together).
"""),
("code", """
boc = inv[(inv["step"] == 0)].groupby(["cycle", "nuclide"])["kg"].sum().unstack()
tru = boc[[c for c in PU + MA if c in boc]].sum(axis=1)
frac = boc[[c for c in PU + MA if c in boc]].div(tru, axis=0)
fig = make_subplots(rows=1, cols=2, subplot_titles=("Pu isotopes / TRU at BOC", "MA / TRU at BOC"))
colors = style.series_colors(PU)
for n in PU:
    if n in frac:
        fig.add_scatter(x=frac.index, y=frac[n], mode="lines+markers", name=n, line=dict(color=colors[n]),
                        marker=dict(color=colors[n]), row=1, col=1)
ma = frac[[c for c in MA if c in frac]].sum(axis=1)
fig.add_scatter(x=ma.index, y=ma, mode="lines+markers", name="MA/TRU", line=dict(color=style.INK),
                marker=dict(color=style.INK), showlegend=False, row=1, col=2)
fig.update_xaxes(title_text="cycle", dtick=1)
fig.update_layout(height=460)
style.legend_below(fig, y=-0.25)
fig.show()
frac.round(4)
"""),
]

# --------------------------------------------------------------------------- 06
NOTEBOOKS["06_spectra_and_leakage.ipynb"] = [
("md", """
# 06 — Spectra and leakage

Read straight from the step statepoints of a run: the driver-fuel flux spectrum
(`flux_spectrum_fuel`, ECCO-33 groups; runs before 2026-12-04 used 7 ad-hoc groups) per unit
lethargy, BOC vs EOC, and the radial / axial leakage per source neutron.  GPU depletion statepoints
have no surface tallies (the fork scores them as zero), so leakage is CPU runs only.
"""),
("code", SETUP),
("code", """
import openmc
dep = runs.list_runs(kinds=("cycle", "depletion"))
run_w = w.Dropdown(options=list(dep["run"]), layout=w.Layout(width="90%"), description="run",
                   value="rrtest_direct" if "rrtest_direct" in set(dep["run"]) else dep["run"].iloc[0])
display(run_w)
"""),
("code", """
def statepoints(run, cycle):
    d = runs.run_path(run) / (f"cycle_{cycle:03d}" if cycle is not None else "")
    return sorted(d.glob("openmc_simulation_n*.h5"), key=lambda p: int(runs.SIM_RE.search(p.name).group(1)))

def spectrum(sp_path):
    with openmc.StatePoint(str(sp_path), autolink=False) as sp:
        try:
            t = sp.get_tally(name="flux_spectrum_fuel")
        except LookupError:
            return None
        ef = next(f for f in t.filters if isinstance(f, openmc.EnergyFilter))
        n_e = len(ef.bins)
        mean = t.mean.ravel().reshape(-1, n_e).sum(axis=0)
        lo, hi = ef.bins[:, 0], ef.bins[:, 1]
    per_u = mean / np.log(hi / lo)
    return pd.DataFrame(dict(e_lo=lo, e_hi=hi, flux_per_lethargy=per_u / per_u.sum()))

def leakage(sp_path):
    out = {}
    with openmc.StatePoint(str(sp_path), autolink=False) as sp:
        for name in ("leakage_radial_total", "leakage_axial_top", "leakage_axial_bot"):
            try:
                out[name] = float(abs(sp.get_tally(name=name).mean).sum())
            except LookupError:
                pass
    return out
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
cyc_dirs = runs.cycle_dirs(RUN)
cycles = [int(d.name[-3:]) for d in cyc_dirs] or [None]
print(f"{RUN}: cycles {cycles}")
"""),
("md", "## Driver-fuel spectrum, BOC vs the last saved step (EOC once the cycle is done)"),
("code", """
def spectra(cycle):
    sps = statepoints(RUN, cycle)
    if not sps:
        print("no step statepoints"); return
    last = int(runs.SIM_RE.search(sps[-1].name).group(1))
    picks = {"BOC": sps[0], f"step {last} (last saved)": sps[-1]}
    fig = go.Figure()
    for (label, p), c in zip(picks.items(), style.CATEGORICAL):
        s = spectrum(p)
        if s is None:
            print(f"{p.name}: no flux_spectrum_fuel"); continue
        x = np.repeat(np.c_[s["e_lo"], s["e_hi"]].ravel()[None], 1, 0).ravel()
        y = np.repeat(s["flux_per_lethargy"].to_numpy(), 2)
        fig.add_scatter(x=x, y=y, mode="lines", name=label, line=dict(color=c),
                        hovertemplate=f"{label}<br>%{{x:.3s}} eV: %{{y:.4f}}<extra></extra>")
    fig.update_layout(title=f"cycle {cycle}: driver-fuel flux per unit lethargy (normalised)",
                      xaxis_type="log", xaxis_title="energy (eV)", yaxis_title="φ(u), fraction", height=480,
                      xaxis_range=[np.log10(50), np.log10(2e7)])   # no flux below ~100 eV in this core
    fig.show()

w.interact(spectra, cycle=w.Dropdown(options=cycles, value=cycles[-1]));
"""),
("md", "## Leakage per source neutron through each cycle"),
("code", """
rows = []
for c in cycles:
    for p in statepoints(RUN, c):
        lk = leakage(p)
        if lk:
            rows.append(dict(cycle=c, step=int(runs.SIM_RE.search(p.name).group(1)), **lk))
lk = pd.DataFrame(rows)
if lk.empty or lk.drop(columns=["cycle", "step"]).sum().sum() == 0:
    print("no leakage tallies (or all zero: GPU statepoints)")
else:
    lk["x"] = lk["cycle"].fillna(0) + lk["step"] / (lk["step"].max() + 1)
    fig = go.Figure()
    for (name, label), c in zip({"leakage_radial_total": "radial", "leakage_axial_top": "axial top",
                                 "leakage_axial_bot": "axial bottom"}.items(), style.CATEGORICAL):
        if name in lk:
            fig.add_scatter(x=lk["x"], y=lk[name], mode="lines+markers", name=label, line=dict(color=c),
                            marker=dict(color=c), hovertemplate=f"{label}: %{{y:.4f}}<extra></extra>")
    fig.update_layout(title="leakage current per source neutron", xaxis_title="cycle (+ fraction of steps)",
                      yaxis_title="per source neutron", height=440)
    fig.show()
    display(lk.round(4))
"""),
]

# --------------------------------------------------------------------------- 07
NOTEBOOKS["07_pin_level_runs.ipynb"] = [
("md", """
# 07 — Pin-level runs

Every Tier-3 cycle run with pin-level bundles (`__pins`, usually with 5 axial zones `__z5`),
next to its **smeared twin**: the single-material-per-assembly run of the same loadout
(same rods and shuffle when one exists).

* **Search bias**: pin runs search on a smeared copy of the core and take the measured
  pin − smeared k difference (mean of the last 3 cycles) off the reload target.
* **Pin vs smeared**: k, CR, reload scale and TRU through the cycles.  The twins usually ran
  the `cycle` profile and the pin runs `burnup`, so their k scatter differs.
* **Axial zones**: burnup shape, axial peaking per assembly (core map), and where nuclides
  are made and burned along the height.
* **Cost**: hours per cycle, pin vs smeared.
"""),
("code", SETUP + "\nfrom analysis import pins"),
("code", """
def median_cycle_h(r):              # median wall hours per finished cycle; NaN if none or unreadable now
    if not isinstance(r, str):
        return np.nan
    try:
        cw = timing.cycle_wall(r)
    except Exception as e:                       # a running job rewriting files under us
        print(f"timing skipped for {r}: {e!r}")
        return np.nan
    return cw["hours"].median() if not cw.empty else np.nan

pr = pins.pin_runs()
pr["mean_cycle_h"] = [median_cycle_h(r) for r in pr["run"]]
pr["twin_cycle_h"] = [median_cycle_h(t) for t in pr["smeared_twin"]]
show_cols = ["run", "profile", "axial_zones", "rods", "shuffle", "depletion_backend", "search_backend",
             "cycles_done", "cycles_target", "active", "mean_cycle_h", "smeared_twin", "twin_cycle_h"]
pr[show_cols].style.format({"mean_cycle_h": "{:.1f}", "twin_cycle_h": "{:.1f}"}, na_rep="").hide(axis="index")
"""),
("md", """
## Pin − smeared search bias, all pin runs
Dots: measured bias each cycle (pin BOEC k − the smeared search's prediction of it; error bar
= the pin k's σ only).  Dashed: the bias the runner applied to the next reload search.  The
2026-12-04 BOC measurement was +150 pcm (UNF) and +250 pcm (breeder), ±100 pcm.  A bias
that keeps growing means the smeared model drifts from the pin model as the fuel burns.
"""),
("code", """
bias = pd.concat([pins.search_bias(r) for r in pr["run"]], ignore_index=True)
bias = bias.dropna(subset=["bias_pcm"])
colors = style.series_colors(pr["run"])
fig = go.Figure()
for r, s in bias.groupby("run"):
    c = colors[r]
    short = r.replace("__cycles", "").replace("__burnup", "")
    fig.add_scatter(x=s["cycle"], y=s["bias_pcm"], mode="markers", name=short, legendgroup=r,
                    marker=dict(color=c, size=9, line=dict(width=1.5, color=style.SURFACE)),
                    error_y=dict(type="data", array=s["unc_pcm"], color=c, thickness=1.2, width=4),
                    customdata=np.stack([s["boec_keff"], s["smeared_prediction"], s["source"]], axis=1),
                    hovertemplate=short + "<br>cycle %{x}: %{y:+.0f} pcm<br>pin BOEC k %{customdata[0]:.5f}"
                                  "<br>smeared prediction %{customdata[1]:.5f}<br>(%{customdata[2]})<extra></extra>")
    fig.add_scatter(x=s["cycle"] + 1, y=s["applied_next_pcm"], mode="lines", legendgroup=r, showlegend=False,
                    line=dict(color=c, dash="dash", width=2),
                    hovertemplate="applied to the cycle %{x} search: %{y:+.0f} pcm<extra></extra>")
fig.add_hline(0, line=dict(color=style.MUTED, width=1))
fig.update_layout(title="Pin − smeared k bias by cycle (dashed: bias applied to the next search)",
                  xaxis=dict(title="cycle", dtick=1), yaxis_title="pcm", height=480)
style.legend_below(fig, y=-0.22)
fig.show()
bias.round({"boec_keff": 5, "smeared_prediction": 5, "bias_pcm": 0, "unc_pcm": 0, "applied_next_pcm": 0})
"""),
("md", "## One run in detail\nPick a pin run (and, if you like, a different smeared run to compare with); re-run the cells below after changing."),
("code", """
if "pr" not in globals():                    # this section run on its own
    pr = pins.pin_runs()
with_cycles = pr[pr["cycles_done"].fillna(0) > 0].sort_values("cycles_done", ascending=False)
run_w = w.Dropdown(options=list(with_cycles["run"]) or list(pr["run"]), layout=w.Layout(width="90%"), description="pin run")
smeared_opts = sorted(r for r in runs.list_runs(kinds=("cycle",)).query("~pins")["run"])
twin0 = with_cycles["smeared_twin"].iloc[0] if not with_cycles.empty else None
twin_w = w.Dropdown(options=["(none)"] + smeared_opts, value=twin0 if twin0 in smeared_opts else "(none)",
                    layout=w.Layout(width="90%"), description="smeared")
def _follow(ch):
    t = pr.set_index("run")["smeared_twin"].get(ch["new"])
    twin_w.value = t if t in smeared_opts else "(none)"
run_w.observe(_follow, names="value")
display(run_w, twin_w)
"""),
("code", """
RUN, TWIN = run_w.value, (None if twin_w.value == "(none)" else twin_w.value)
rec = runs.cycle_records(RUN)
n_pin = int(rec["cycle"].max()) + 1 if not rec.empty else 0
LAST = n_pin - 1                      # last finished cycle; later ones are still running
print(f"{RUN}: {n_pin} cycles finished" + (f"; smeared twin {TWIN}" if TWIN else "; no smeared twin"))
"""),
("md", """
### Pin vs smeared through the cycles
The twin is cut at the pin run's last cycle.  Hover for σ.
"""),
("code", """
METRICS = [("boec_keff", "BOEC k"), ("eoec_keff", "EOEC k"), ("conversion_ratio", "conversion ratio"),
           ("reload_scale", "reload scale"), ("tru_mass_kg", "core TRU (kg)"), ("ma_tru_frac", "MA / TRU")]
prof = lambda r: runs.config(r).get("profile") or runs._profile_from_name(r) or "?"
series = [(f"pin-level ({prof(RUN)})", RUN, style.CATEGORICAL[0])] + \
         ([(f"smeared ({prof(TWIN)})", TWIN, style.CATEGORICAL[1])] if TWIN else [])
fig = make_subplots(rows=2, cols=3, subplot_titles=[t for _, t in METRICS], vertical_spacing=0.16)
for k, (col, title) in enumerate(METRICS):
    rr, cc = divmod(k, 3)
    for label, r, color in series:
        d = runs.cycle_records(r)
        if d.empty or col not in d:
            continue
        d = d[d["cycle"] < max(n_pin, 1)]
        unc = d.get(col + "_unc")
        fig.add_scatter(x=d["cycle"], y=d[col], mode="lines+markers", name=label, legendgroup=label,
                        showlegend=(k == 0), line=dict(color=color), marker=dict(color=color, size=8),
                        error_y=dict(type="data", array=unc, color=color, thickness=1, width=3) if unc is not None else None,
                        hovertemplate=f"{label} cycle %{{x}}: %{{y:.5g}}<extra></extra>", row=rr + 1, col=cc + 1)
fig.update_xaxes(title_text="cycle", dtick=1, row=2)
fig.update_layout(height=640, title=f"{RUN.split('__')[0]}: pin-level vs smeared")
style.legend_below(fig, y=-0.14)
fig.show()
"""),
("md", """
### Axial burnup shape
Each zone's burnup this cycle ÷ its assembly's mean (zone 0 = bottom), drivers only.  Line =
mean over the zone type's assemblies, band = min–max.
"""),
("code", """
zb = pins.zone_burnup(RUN)
ZONE_TYPES = [z for z in ("inner_fuel", "outer_fuel") if not zb.empty and z in set(zb["assembly_type"])]

def shape(cycle):
    d = zb[zb["cycle"] == cycle]
    fig = go.Figure()
    for z in ZONE_TYPES:
        g = d[d["assembly_type"] == z].groupby("zone")["axial_factor"].agg(["mean", "min", "max"]).reset_index()
        c = style.ZONE_COLOR[z]
        fig.add_scatter(x=np.r_[g["min"], g["max"][::-1]], y=np.r_[g["zone"], g["zone"][::-1]], fill="toself", mode="lines",
                        fillcolor=c, opacity=0.18, line=dict(width=0), hoverinfo="skip", showlegend=False)
        fig.add_scatter(x=g["mean"], y=g["zone"], mode="lines+markers", name=z, line=dict(color=c),
                        marker=dict(color=c, size=9), customdata=np.stack([g["min"], g["max"]], axis=1),
                        hovertemplate=z + " zone %{y}: ×%{x:.3f} (min %{customdata[0]:.3f}, max %{customdata[1]:.3f})<extra></extra>")
    fig.add_vline(1.0, line=dict(color=style.MUTED, dash="dot", width=1))
    fig.update_layout(title=f"cycle {cycle}: axial burnup shape (cycle burnup / assembly mean)",
                      xaxis_title="zone burnup / assembly mean", yaxis=dict(title="axial zone (0 = bottom)", dtick=1),
                      height=460)
    fig.show()

if zb.empty:
    print("no burnup_zones.parquet: run fuel_cycle.burnup_map on this run (or wait for the 06:00 post-processing)")
else:
    w.interact(shape, cycle=w.IntSlider(min=int(zb["cycle"].min()), max=int(zb["cycle"].max()),
                                        value=min(max(LAST, 0), int(zb["cycle"].max()))));
"""),
("md", """
### Axial peaking and local burnup
Peak-zone burnup ÷ assembly mean (cumulative, so it includes earlier cycles).  The local peak,
not the assembly mean, is what a fuel burnup limit applies to.  Map: hover for the assembly,
outlined = discharged after this cycle.
"""),
("code", """
ap = pins.axial_peaking(RUN)

def peaking(cycle):
    d = ap[ap["cycle"] == cycle]
    maps.hex_map(d, "axial_peaking", "peak zone / mean", vmin=1.0, vmax=float(ap["axial_peaking"].max()),
                 title=f"cycle {cycle}: axial peaking factor (cumulative burnup)").show()

if not ap.empty:
    w.interact(peaking, cycle=w.IntSlider(min=int(ap["cycle"].min()), max=int(ap["cycle"].max()),
                                          value=min(max(LAST, 0), int(ap["cycle"].max()))));
"""),
("code", """
if not ap.empty:
    fin = ap[ap["cycle"] <= LAST]                 # finished cycles only
    g = fin.groupby("cycle").agg(peak_assembly_mean=("mean_bu", "max"), peak_local=("peak_bu", "max"),
                                mean_peaking=("axial_peaking", "mean"), max_peaking=("axial_peaking", "max"))
    dis = fin[fin["discharged"].astype(bool)].groupby("cycle").agg(discharge_mean=("mean_bu", "mean"),
                                                                    discharge_peak_local=("peak_bu", "max"))
    g = g.join(dis)
    fig = go.Figure()
    for col, name, c in (("peak_assembly_mean", "highest assembly mean", style.CATEGORICAL[0]),
                         ("peak_local", "highest zone (local peak)", style.CATEGORICAL[1]),
                         ("discharge_mean", "mean of discharged assemblies", style.CATEGORICAL[2])):
        fig.add_scatter(x=g.index, y=g[col], mode="lines+markers", name=name, line=dict(color=c), marker=dict(color=c, size=8),
                        hovertemplate=name + " cycle %{x}: %{y:.1f} MWd/kg<extra></extra>")
    fig.update_layout(title="Driver burnup at the end of each cycle", xaxis=dict(title="cycle", dtick=1),
                      yaxis_title="MWd/kg HM", height=460)
    style.legend_below(fig, y=-0.22)
    fig.show()
    display(g.round(3))
"""),
("md", """
### Where nuclides are made and burned along the height
Driver inventory of each axial zone through one cycle, as % change from that zone's BOC
(the slider includes the cycle in progress).
"""),
("code", """
NUCS = ["Pu239", "Pu240", "Pu241", "U235", "U238", "Np237", "Am241", "Cm244", "Cs137"]
done_cycles = sorted(c for c, _ in runs.results_files(RUN) if c is not None)
RAMP = style.SEQ_BLUE[2::2]

def axial_inv(cycle, nuclide):
    a = pins.axial_inventory(RUN, [nuclide], cycle)
    if a.empty:
        print("no results for this cycle yet"); return
    fig = go.Figure()
    zs = sorted(a["zone"].unique())
    for i, z in enumerate(zs):
        s = a[a["zone"] == z].sort_values("step")
        pct = 100 * (s["kg"] / s["kg"].iloc[0] - 1)
        c = RAMP[round(i * (len(RAMP) - 1) / max(len(zs) - 1, 1))]
        label = f"zone {z}" + (" (bottom)" if z == zs[0] else " (top)" if z == zs[-1] else "")
        fig.add_scatter(x=s["time_days"], y=pct, mode="lines+markers", name=label, line=dict(color=c), marker=dict(color=c),
                        customdata=s["kg"], hovertemplate=label + "<br>day %{x:.0f}: %{y:+.2f}% (%{customdata:.2f} kg)<extra></extra>")
    fig.add_hline(0, line=dict(color=style.MUTED, width=1))
    fig.update_layout(title=f"cycle {cycle}: {nuclide} by axial zone, change from BOC", xaxis_title="days into cycle",
                      yaxis_title="% change from BOC", height=460)
    style.legend_below(fig, y=-0.22)
    fig.show()

if done_cycles:
    w.interact(axial_inv, cycle=w.SelectionSlider(options=done_cycles, value=max([c for c in done_cycles if c <= LAST] or done_cycles[-1:])),
               nuclide=w.Dropdown(options=NUCS, value="Pu239"));
"""),
("md", """
### Cost: hours per cycle, pin vs smeared
From `timing.json` where the run has it, otherwise estimated (01_timing_and_cost);
cycles where the run was paused or resumed are left out.  The legend shows each run's profile:
the smeared twins mostly ran `cycle`, so part of the gap is statistics, not geometry.
"""),
("code", """
fig = go.Figure()
for label, r, color in series:
    cw = timing.cycle_wall(r)
    if cw.empty:
        continue
    cw = cw[cw["cycle"] < max(n_pin, 1)]
    fig.add_bar(x=cw["cycle"], y=cw["hours"], name=label, marker_color=color,
                customdata=cw["source"], hovertemplate=label + " cycle %{x}: %{y:.1f} h (%{customdata})<extra></extra>")
fig.update_layout(barmode="group", bargap=0.3, bargroupgap=0.08, title="Wall hours per cycle",
                  xaxis=dict(title="cycle", dtick=1), yaxis_title="hours", height=440)
style.legend_below(fig, y=-0.22)
fig.show()
"""),
]


# --------------------------------------------------------------------------- 08
NOTEBOOKS["08_blanket_breeding.ipynb"] = [
("md", """
# 08 — Blanket breeding

How the blankets of a cycle run bred, from each assembly's own materials in `depletion_results.h5`
(`analysis/breeding.py`).  Fissile = U233 + U235 + Pu239 + Pu241; net change = production − destruction
(in a blanket nearly all production).  Pu grade by Pu240/Pu: weapons < 7 %, fuel 7–18 %, reactor ≥ 18 %.

* **Zone balance**: net fissile change per cycle in the drivers and each blanket zone — drivers lose,
  blankets gain; the sum is the core's net breeding.
* **Core map**: any per-assembly metric for one cycle (blankets only; drivers grey).
* **Through a cycle**: blanket fissile and Pu240/Pu step by step.
* **Over residence**: each blanket's Pu/HM and grade by cycles in core; discharged blankets.
* **Axial**: Pu/HM by axial zone (`__z5` runs).
* **Across runs**: blanket fissile gain per year side by side.
"""),
("code", SETUP + "\nfrom analysis import breeding"),
("code", """
cat = runs.list_runs(kinds=("cycle",))
have = [r for r in cat["run"] if breeding.has_blankets(r)]
pref = [r for r in have if "__pins__z5" in r and "__gpudep" in r] or have
run_w = w.Dropdown(options=have, value=pref[0] if pref else None, layout=w.Layout(width="90%"), description="run")
display(run_w)
print(f"{len(have)} cycle runs with blankets (UNF recycle and reactor-Pu cores have none)")
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
asm = breeding.assembly_table(RUN)
zt = breeding.zone_totals(RUN)
rec = runs.cycle_records(RUN)
cycles = sorted(asm["cycle"].unique())
fin = breeding.finished_cycles(RUN)
done = [c for c in cycles if c in fin] or cycles
print(f"{RUN}: cycles {cycles[0]}–{cycles[-1]}, {asm['assembly'].nunique()} blanket assemblies"
      + "".join(f"; cycle {c} in progress (EOC = latest saved step)" for c in cycles if c not in fin))
"""),
("md", """
## Zone balance: who makes and who burns fissile
Net fissile change per cycle by zone (kg).  The black line is the core total; positive = the core
bred more fissile than it burned.  The table adds kg per year and the conversion ratio of the cycle record.
"""),
("code", """
ZONES = ["inner_fuel", "outer_fuel", "internal_blanket", "radial_blanket"]
colors = style.series_colors(ZONES)
fig = go.Figure()
for zn in ZONES:
    d = zt[zt["assembly_type"] == zn]
    if not d.empty:
        fig.add_bar(x=d["cycle"], y=d["fissile_gain_kg"], name=zn, marker_color=colors[zn],
                    hovertemplate=zn + "<br>cycle %{x}: %{y:+.1f} kg<extra></extra>")
net = zt.groupby("cycle")["fissile_gain_kg"].sum()
fig.add_scatter(x=net.index, y=net.values, mode="lines+markers", name="core net", line=dict(color=style.INK),
                marker=dict(color=style.INK), hovertemplate="core net, cycle %{x}: %{y:+.1f} kg<extra></extra>")
fig.update_layout(barmode="relative", title=f"{RUN}<br>net fissile change per cycle", xaxis_title="cycle",
                  yaxis_title="kg fissile", xaxis=dict(dtick=1), height=480)
style.legend_below(fig)
fig.show()
tab = zt.pivot_table(index="cycle", columns="assembly_type", values="fissile_gain_kg_per_yr").round(1)
tab.columns = [f"{c} kg/yr" for c in tab.columns]
tab["blankets kg/yr"] = tab[[c for c in tab.columns if "blanket" in c]].sum(axis=1)
tab["core net kg/yr"] = zt.groupby("cycle")["fissile_gain_kg_per_yr"].sum().round(1)
tab["cycle days"] = zt.groupby("cycle")["cycle_days"].first().round(0)
if not rec.empty:
    tab["CR (record)"] = rec.set_index("cycle")["conversion_ratio"].round(3)
tab
"""),
("md", "## Core map: one cycle, per blanket assembly"),
("code", """
METRIC = {"fissile_gain_kg": "fissile gained this cycle (kg)", "pu_hm_eoc_pct": "Pu/HM at EOC (%)",
          "pu240_pu_eoc_pct": "Pu240/Pu at EOC (%)", "fissile_eoc_kg": "fissile at EOC (kg)",
          "fissile_gain_kg_per_yr": "fissile gain rate (kg/yr)", "cycles_in_core": "cycles in core"}
if "burnup_mwd_kg" in asm:
    METRIC["burnup_mwd_kg"] = "burnup (MWd/kg HM)"

def core_map(cycle, metric):
    d = asm[asm["cycle"] == cycle].copy()
    fig = maps.hex_map(d, metric, METRIC[metric], vmin=0.0, vmax=float(asm[metric].max()),
                       title=f"{RUN}<br>cycle {cycle}: {METRIC[metric]}")
    fig.show()

w.interact(core_map, cycle=w.Dropdown(options=cycles, value=done[-1]), metric=w.Dropdown(options={v: k for k, v in METRIC.items()}));
"""),
("md", """
## Through a cycle
Blanket fissile mass and Pu quality step by step (`depletion_results.h5`, all assemblies of each zone).
"""),
("code", """
NUCS = list(breeding.FISSILE) + ["Pu238", "Pu240", "Pu242"]
inv = runs.inventory(RUN, NUCS, by="zone")
inv = inv[inv["zone"].isin(breeding.BLANKET_TYPES)]

def through(cycle):
    d = inv[inv["cycle"] == cycle]
    fis = d[d["nuclide"].isin(breeding.FISSILE)].groupby(["zone", "time_days"], as_index=False)["kg"].sum()
    pu = d[d["nuclide"].str.startswith("Pu")].pivot_table(index=["zone", "time_days"], columns="nuclide", values="kg")
    g240 = (100 * pu["Pu240"] / pu.sum(axis=1)).rename("pu240").reset_index()
    fig = make_subplots(rows=1, cols=2, subplot_titles=("fissile (kg)", "Pu240 / Pu (%)"))
    for zn in breeding.BLANKET_TYPES:
        c = colors[zn]
        a, b = fis[fis["zone"] == zn], g240[g240["zone"] == zn]
        fig.add_scatter(x=a["time_days"], y=a["kg"], mode="lines+markers", name=zn, line=dict(color=c),
                        marker=dict(color=c), row=1, col=1)
        fig.add_scatter(x=b["time_days"], y=b["pu240"], mode="lines+markers", name=zn, line=dict(color=c),
                        marker=dict(color=c), showlegend=False, row=1, col=2)
    fig.add_hline(y=7, line=dict(color=style.MUTED, dash="dot"), row=1, col=2,
                  annotation_text="7 %: weapons-grade limit", annotation_font_color=style.MUTED)
    fig.update_xaxes(title_text="days into cycle")
    fig.update_layout(title=f"cycle {cycle}: blankets through the cycle", height=460)
    style.legend_below(fig, y=-0.25)
    fig.show()

w.interact(through, cycle=w.Dropdown(options=cycles, value=done[-1]));
"""),
("md", """
## Over residence: buildup per assembly, and what the discharged blankets carry
One dot per blanket per cycle: Pu/HM and Pu240/Pu at EOC against cycles in core.  The table lists
blankets discharged after a cycle (`burnup/burnup.parquet`; run `fuel_cycle.burnup_map` if missing).
"""),
("code", """
fig = make_subplots(rows=1, cols=2, subplot_titles=("Pu/HM at EOC (%)", "Pu240/Pu at EOC (%)"))
for zn in breeding.BLANKET_TYPES:
    d = asm[asm["assembly_type"] == zn]
    x = d["cycles_in_core"] + np.random.default_rng(0).uniform(-0.12, 0.12, len(d))
    hover = d["assembly"] + "<br>cycle " + d["cycle"].astype(str)
    for col, m in ((1, "pu_hm_eoc_pct"), (2, "pu240_pu_eoc_pct")):
        fig.add_scatter(x=x, y=d[m], mode="markers", name=zn, showlegend=col == 1, text=hover,
                        marker=dict(color=colors[zn], size=7, opacity=0.75),
                        hovertemplate="%{text}<br>%{y:.2f} %<extra></extra>", row=1, col=col)
fig.add_hline(y=7, line=dict(color=style.MUTED, dash="dot"), row=1, col=2)
fig.update_xaxes(title_text="cycles in core", dtick=1)
fig.update_layout(height=460, title=f"{RUN}: blanket buildup with residence")
style.legend_below(fig, y=-0.25)
fig.show()
if "discharged" in asm and asm["discharged"].fillna(False).any():
    dis = asm[asm["discharged"].fillna(False).astype(bool)]
    cols = ["cycle", "assembly", "assembly_type", "cycles_in_core", "hm_eoc_kg", "pu_eoc_kg", "fissile_eoc_kg",
            "pu_hm_eoc_pct", "pu240_pu_eoc_pct", "pu_grade_eoc"]
    display(Markdown(f"**{len(dis)} blankets discharged**, {dis['pu_eoc_kg'].sum():.1f} kg Pu in total"))
    display(dis[cols].round(3).sort_values(["cycle", "assembly"]).reset_index(drop=True))
else:
    display(Markdown("No blanket discharged yet (or no burnup table)."))
"""),
("md", """
## Axial: where along the blanket the Pu is bred
Pu/HM by axial zone at EOC, mean over each blanket zone (zone 0 = bottom).  Needs axial zones (`__z5`).
"""),
("code", """
def axial(cycle):
    ax = breeding.axial_table(RUN, cycle)
    if ax.empty or ax["zone"].nunique() < 2:
        print("single axial zone: no axial detail in this run")
        return
    m = ax.groupby(["assembly_type", "zone"], as_index=False)[["pu_hm_eoc_pct", "fissile_gain_kg"]].mean()
    fig = make_subplots(rows=1, cols=2, shared_yaxes=True,
                        subplot_titles=("Pu/HM at EOC (%)", "fissile gained this cycle per zone (kg)"))
    for zn in breeding.BLANKET_TYPES:
        d = m[m["assembly_type"] == zn]
        for col, v in ((1, "pu_hm_eoc_pct"), (2, "fissile_gain_kg")):
            fig.add_scatter(x=d[v], y=d["zone"], mode="lines+markers", name=zn, showlegend=col == 1,
                            line=dict(color=colors[zn]), marker=dict(color=colors[zn]), row=1, col=col)
    fig.update_yaxes(title_text="axial zone (0 = bottom)", dtick=1, row=1, col=1)
    fig.update_layout(title=f"cycle {cycle}: blanket axial breeding", height=440)
    style.legend_below(fig, y=-0.22)
    fig.show()

w.interact(axial, cycle=w.Dropdown(options=cycles, value=done[-1]));
"""),
("md", """
## Across runs
Blanket fissile gain per year (internal + radial) cycle by cycle for any runs with blankets: missions,
pins vs smeared, GPU vs CPU.  Loads each run once (a few seconds each).
"""),
("code", """
pick = w.SelectMultiple(options=have, value=tuple(pref[:1] + [r for r in have if r.endswith("__rods__cycle")][:3]),
                        rows=min(12, len(have)), layout=w.Layout(width="90%"), description="runs")
display(pick)
"""),
("code", """
tot = pd.concat([breeding.zone_totals(r) for r in pick.value], ignore_index=True)
tot = tot[tot["complete"]]                                   # finished cycles only
bl = tot[tot["assembly_type"].isin(breeding.BLANKET_TYPES)].groupby(["run", "cycle"], as_index=False)["fissile_gain_kg_per_yr"].sum()
core = tot.groupby(["run", "cycle"], as_index=False)["fissile_gain_kg_per_yr"].sum()
fig = make_subplots(rows=1, cols=2, subplot_titles=("blanket fissile gain (kg/yr)", "core net fissile change (kg/yr)"))
rc = style.series_colors(list(pick.value))
for r in pick.value:
    for col, d in ((1, bl), (2, core)):
        s = d[d["run"] == r]
        fig.add_scatter(x=s["cycle"], y=s["fissile_gain_kg_per_yr"], mode="lines+markers", name=r, showlegend=col == 1,
                        line=dict(color=rc[r]), marker=dict(color=rc[r]), row=1, col=col)
fig.update_xaxes(title_text="cycle", dtick=1)
fig.update_layout(height=480)
style.legend_below(fig, y=-0.3)
fig.show()
"""),
]

# --------------------------------------------------------------------------- 09
NOTEBOOKS["09_assembly_tracker.ipynb"] = [
("md", """
# 09 — Assembly tracker

Pick one assembly and follow it from loading to discharge: where it sat, its power and burnup, what
it bred and burned, how evenly it burned along its height, and how long it must cool before
reprocessing.

An assembly keeps its name when it moves: `outer_fuel_q+0_r+6_c001` was loaded into slot (0, 6) at
the start of cycle 1.  Days are irradiation days (outages are not simulated).
"""),
("code", SETUP + """
from analysis import tracker
from geometry.hexmap import axial_to_xy
cat = runs.list_runs(kinds=("cycle",))
cat = cat[~cat["run"].str.startswith("_") & (cat["cycles_done"] > 0)].sort_values(["rods", "pins", "cycles_done"], ascending=False)
run_w = w.Dropdown(options=list(cat["run"]), description="run", layout=w.Layout(width="95%"))
display(run_w)
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
asm = tracker.assemblies(RUN)
last_c = int(asm["last_cycle"].max())
print(f"{RUN}: {len(asm)} assemblies loaded over cycles 0–{last_c}")

def find(cycle):
    d = asm[(asm["cycle_loaded"] <= cycle) & (asm["last_cycle"] >= cycle)].copy()
    at = {a: tracker._at(c, a) for n, _, c, _ in tracker._cycles(RUN) if n == cycle for a in d["assembly"]}
    d["q"], d["r"] = [at[a][0] for a in d["assembly"]], [at[a][1] for a in d["assembly"]]
    d["age"] = cycle - d["cycle_loaded"] + 1
    maps.hex_map(d.drop(columns="burnup_mwd_kg"), "age", "cycles in core", title=f"cycle {cycle}: hover a slot for the assembly's name").show()

w.interact(find, cycle=w.IntSlider(min=0, max=last_c, value=last_c));
"""),
("md", "## Pick the assembly\nFilter by type and loading cycle, highest burnup first.  Re-run from the next cell after choosing."),
("code", """
type_w = w.Dropdown(options=[t for t in style.ZONE_COLOR if t in set(asm["assembly_type"])], description="type")
load_w = w.Dropdown(options=["any"] + sorted(asm["cycle_loaded"].unique().tolist()), description="loaded in")
stat_w = w.Dropdown(options=["any", "discharged", "in core"], value="discharged" if (asm["status"] == "discharged").any() else "any", description="status")
asm_w = w.Dropdown(description="assembly", layout=w.Layout(width="60%"))

def refill(*_):
    d = asm[asm["assembly_type"] == type_w.value]
    if load_w.value != "any":
        d = d[d["cycle_loaded"] == load_w.value]
    if stat_w.value != "any":
        d = d[d["status"].str.startswith(stat_w.value)]
    d = d.sort_values("burnup_mwd_kg", ascending=False)
    asm_w.options = [(f"{a}   ({b:.0f} MWd/kg, {m} moves)", a) for a, b, m in zip(d["assembly"], d["burnup_mwd_kg"], d["moves"])]

for x in (type_w, load_w, stat_w):
    x.observe(refill, "value")
refill()
display(w.HBox([type_w, load_w, stat_w]), asm_w)
"""),
("md", "## Its life, cycle by cycle"),
("code", """
A = asm_w.value or asm.sort_values("burnup_mwd_kg")["assembly"].iloc[-1]
me = asm.set_index("assembly").loc[A]
h = tracker.history(RUN, A)
life = tracker.by_cycle(RUN, A)
display(Markdown(f"**{A}** — {me['assembly_type']}, {me['hm_loaded_kg']:.1f} kg HM, loaded in cycle {me['cycle_loaded']}, "
                 f"{me['cycles']} cycles, {me['burnup_mwd_kg']:.1f} MWd/kg, **{me['status']}**<br>slots: {me['slots']}"))
display(life.round(2))
"""),
("md", "## Where it sat\nColour: burnup of every assembly at the end of its last cycle in the core.  Numbers: the cycles this assembly spent in each slot."),
("code", """
def path_map():
    n, _, c, _ = next(x for x in tracker._cycles(RUN) if x[0] == me["last_cycle"])
    here = asm[(asm["cycle_loaded"] <= n) & (asm["last_cycle"] >= n)].copy()
    here["q"], here["r"] = zip(*[tracker._at(c, a) for a in here["assembly"]])
    fig = maps.hex_map(here, "burnup_mwd_kg", "latest burnup (MWd/kg)", title=f"{A}: path through the core")
    stops = {}
    for _, x in life.iterrows():
        stops.setdefault(x["slot"], []).append(str(x["cycle"]))
    xy = {s: axial_to_xy(*[int(v) for v in s.strip("()").split(",")], 1.0) for s in stops}
    order = [xy[s] for s in life["slot"]]
    fig.add_scatter(x=[p[0] for p in order], y=[p[1] for p in order], mode="lines", showlegend=False, hoverinfo="skip",
                    line=dict(color=style.CATEGORICAL[1], width=2))
    fig.add_scatter(x=[xy[s][0] for s in stops], y=[xy[s][1] for s in stops], mode="markers+text", showlegend=False,
                    marker=dict(size=24, color=style.SURFACE, line=dict(color=style.CATEGORICAL[1], width=2)),
                    text=[",".join(v) for v in stops.values()], textfont=dict(color=style.INK, size=11),
                    hovertext=[f"slot {s}, cycle {', '.join(v)}" for s, v in stops.items()], hoverinfo="text")
    fig.show()

path_map()
"""),
("md", "## Power and burnup"),
("code", """
def cycle_lines(fig, **kw):
    for d in h.groupby("cycle")["day"].min().iloc[1:]:
        fig.add_vline(d, line=dict(color=style.MUTED, dash="dot", width=1), **kw)

fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.1,
                    subplot_titles=("power (MW, average over each step)", "burnup (MWd/kg HM)"))
p = h.assign(power_mw=h["power_mw"].ffill(), type_mean_mw=h["type_mean_mw"].ffill())
for col, name, colour in (("power_mw", "this assembly", style.CATEGORICAL[0]), ("type_mean_mw", f"mean {me['assembly_type']}", style.MUTED)):
    fig.add_scatter(x=p["day"], y=p[col], mode="lines", name=name, line=dict(color=colour, shape="hv"), row=1, col=1,
                    customdata=p[["cycle", "q", "r"]], hovertemplate="day %{x:.0f}, cycle %{customdata[0]}, slot (%{customdata[1]}, %{customdata[2]})<br>%{y:.2f} MW")
fig.add_scatter(x=h["day"], y=h["burnup_mwd_kg"], mode="lines+markers", showlegend=False, line=dict(color=style.CATEGORICAL[0]), row=2, col=1,
                customdata=h[["cycle", "fima_pct"]], hovertemplate="day %{x:.0f}, cycle %{customdata[0]}<br>%{y:.1f} MWd/kg, %{customdata[1]:.2f} % FIMA<extra></extra>")
cycle_lines(fig)
fig.update_yaxes(rangemode="tozero")
fig.update_xaxes(title_text="irradiation day of the run (dotted = refuelling)", row=2, col=1)
fig.update_layout(height=620, title=A)
style.legend_below(fig, y=-0.12)
fig.show()
"""),
("md", "## What it bred and burned"),
("code", """
fig = make_subplots(rows=1, cols=2, subplot_titles=("mass in the assembly (kg)", "share of its plutonium (%)"))
groups = (("fissile_kg", "fissile (U233, U235, Pu239, Pu241)"), ("Pu_kg", "plutonium"), ("U235_kg", "U235"), ("MA_kg", "minor actinides"))
for (col, name), colour in zip(groups, style.CATEGORICAL):
    fig.add_scatter(x=h["day"], y=h[col], mode="lines", name=name, line=dict(color=colour), legendgroup="mass",
                    hovertemplate="day %{x:.0f}: %{y:.3f} kg", row=1, col=1)
for i, n in enumerate(tracker.PU):
    if h["Pu_kg"].max() > 1e-6 and f"{n}_kg" in h:
        fig.add_scatter(x=h["day"], y=100 * h[f"{n}_kg"] / h["Pu_kg"].where(h["Pu_kg"] > 1e-6), mode="lines", name=n,
                        line=dict(color=style.CATEGORICAL[i], dash="dash"), hovertemplate="day %{x:.0f}: %{y:.1f} %", row=1, col=2)
cycle_lines(fig)
fig.update_xaxes(title_text="irradiation day")
fig.update_yaxes(rangemode="tozero")
fig.update_layout(height=480, title=f"{A} (solid = mass, dashed = isotope share)")
style.legend_below(fig, y=-0.2)
fig.show()
"""),
("md", "## Along its height\nBurnup of each axial zone, one segment per cycle.  Runs without axial zones show one bar."),
("code", """
z = tracker.zone_history(RUN, A)
cyc = sorted(z["cycle"].unique())
ramp = style.SEQ_BLUE[2:]
fig = go.Figure()
for i, c in enumerate(cyc):
    s = z[z["cycle"] == c]
    fig.add_bar(y=[f"zone {k}" for k in s["zone"]], x=s["burnup_cycle_mwd_kg"], orientation="h", name=f"cycle {c}",
                marker_color=ramp[round(i * (len(ramp) - 1) / max(len(cyc) - 1, 1))],
                hovertemplate="%{y}: %{x:.1f} MWd/kg")
end = z[z["cycle"] == cyc[-1]]
fig.update_layout(barmode="stack", height=420, xaxis_title="MWd/kg HM",
                  title=f"peak / mean along the height: {end['burnup_mwd_kg'].max() / end['burnup_mwd_kg'].mean():.2f} (zone 0 = bottom)")
style.legend_below(fig, y=-0.25)
fig.show()
"""),
("md", """
## Cooling before reprocessing
Decay heat of the whole assembly after its last depletion step (an assembly still in the core: as if it
were discharged now), against the 5 kW per assembly limit used for campaign 2.
"""),
("code", """
LIMIT_KW = 5.0
heat = tracker.decay_heat(RUN, A)
ready = tracker.days_below(heat, LIMIT_KW)
s = heat[heat["cooling_days"] > 0]
fig = go.Figure()
for col, name, colour in (("kw", "total", style.INK), ("fission_products_kw", "fission products", style.CATEGORICAL[0]),
                          ("heavy_metal_kw", "heavy metal", style.CATEGORICAL[1])):
    fig.add_scatter(x=s["cooling_days"], y=s[col], mode="lines+markers", name=name, line=dict(color=colour), marker=dict(color=colour),
                    hovertemplate="%{x:.0f} d: %{y:.2f} kW")
fig.add_hline(LIMIT_KW, line=dict(color=style.MUTED, dash="dash", width=1), annotation_text=f"{LIMIT_KW:g} kW limit")
fig.update_layout(title=f"{A}: below {LIMIT_KW:g} kW after {ready:.0f} days", height=480,
                  xaxis=dict(type="log", title="days since shutdown"), yaxis=dict(type="log", title="kW per assembly"))
fig.show()
heat.round(3)
"""),
("md", "## Its companions\nEvery assembly of the same type loaded in the same cycle: how typical was this one?"),
("code", """
peers = asm[(asm["assembly_type"] == me["assembly_type"]) & (asm["cycle_loaded"] == me["cycle_loaded"])].sort_values("burnup_mwd_kg", ascending=False)
print(f"{len(peers)} loaded together; burnup {peers['burnup_mwd_kg'].min():.1f}–{peers['burnup_mwd_kg'].max():.1f} MWd/kg, "
      f"this one ranks {list(peers['assembly']).index(A) + 1}")
peers[["assembly", "cycles", "burnup_mwd_kg", "status", "slots"]].round(1).reset_index(drop=True)
"""),
]


# --------------------------------------------------------------------------- 10
NOTEBOOKS["10_axial_power_and_rods.ipynb"] = [
("md", """
# 10 — Axial power shape and control-rod withdrawal

How the axial power shape moves as the control bank withdraws through a cycle.  The rods enter from
the **top**: inserted, they push power towards the bottom of the core; as fuel burns, the bank
withdraws to hold k and the power climbs back up.

* **Bank insertion**: share of the active height covered by B4C (0 % = out).  The absorber tip is the
  lower end of the B4C.
* **Relative power**: each curve is divided by its own mean, so curves compare shape, not size.
* **Axial offset**: (top half − bottom half) ÷ total power.  Negative = power sits low.
* **Fz**: peak bin ÷ mean, over 20 bins.  The bins at the two ends of the fuel read high (probably neutrons
  slowed down outside the core), so with the rods in, the peak can be the bottom bin, not mid-core.

Each point is the transport at the start of a depletion step, at that step's bank position; the last
one is the end-of-cycle solve.  Fuel burns while the rods move, so a cycle shows both effects
together; steps where the bank stands still show burnup alone.
"""),
("code", SETUP + """
from analysis import rods
cat = rods.rod_runs()
run_w = w.Dropdown(options=list(cat["run"]), description="run", layout=w.Layout(width="95%"))
display(run_w)
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
prof = rods.profiles(RUN)
sh = rods.shape(prof)
CYCLES = sorted(prof["cycle"].unique().tolist())
GROUPS = [(rods.GROUP_LABEL[g], g) for g in rods.GROUP_LABEL if g in set(prof["group"])]
FULL = max(CYCLES, key=lambda c: (np.ptp(sh.loc[sh["cycle"] == c, "insertion"]), c))     # the longest withdrawal
H = prof["height_cm"].iloc[0]
RAMP = [[i / (len(style.SEQ_BLUE) - 1), c] for i, c in enumerate(style.SEQ_BLUE)]
print(f"{RUN}: cycles {CYCLES[0]}–{CYCLES[-1]}, active height {H:.1f} cm")
if rods.bank_suspect(RUN):
    display(Markdown("**Bank positions in this run are off.** Its GPU solves predate the 2026-12-24 fix and read k "
                     "300–1,000 pcm low, which biases the searches towards a bank withdrawn too far. The shapes are CPU "
                     "transports at the positions shown, so shape against insertion still holds; the timing does not."))

def pick(cycle, group):
    return (prof[(prof["cycle"] == cycle) & (prof["group"] == group)],
            sh[(sh["cycle"] == cycle) & (sh["group"] == group)].sort_values("step"))

def cycle_slider(value=None):
    return w.SelectionSlider(options=CYCLES, value=FULL if value is None else value, description="cycle")
"""),
("md", """
## Watch the rods withdraw
Press **Play** or drag the step slider.  Left: the absorber in the core.  Right: the axial power
shape, with the first step dashed for reference and the absorber tip dotted.
"""),
("code", """
def movie(cycle, group):
    p, s = pick(cycle, group)
    curves = {k: g for k, g in p.groupby("step")}
    first = curves[s["step"].iloc[0]]
    top, xmin, xmax = H / 2, 0.95 * p["power"].min(), 1.03 * p["power"].max()
    blue = style.CATEGORICAL[0]

    def traces(x):
        c = curves[x.step]
        return [go.Bar(x=["bank"], y=[x.insertion * H], base=[x.tip_cm], marker=dict(color=style.INK, line=dict(width=0)),
                       showlegend=False, hovertemplate=f"{100 * x.insertion:.1f} % in, tip at {x.tip_cm:+.1f} cm<extra></extra>"),
                go.Scatter(x=[xmin, xmax], y=[x.tip_cm] * 2, mode="lines", line=dict(color=style.INK, dash="dot", width=1.5),
                           name="absorber tip", hoverinfo="skip"),
                go.Scatter(x=c["power"], y=c["z_cm"], mode="lines+markers", line=dict(color=blue, width=3),
                           marker=dict(color=blue, size=7), name="this step",
                           hovertemplate="%{y:+.1f} cm: ×%{x:.3f}<extra></extra>")]

    def title(x):
        when = "end of cycle" if x.eoc else f"day {x.t_days:.0f}"
        return (f"Cycle {cycle}, {when}: bank {100 * x.insertion:.0f} % in, "
                f"axial offset {x.axial_offset_pct:+.1f} %, Fz {x.fz:.2f}")

    rows = list(s.itertuples())
    fig = make_subplots(rows=1, cols=2, column_widths=[0.12, 0.88], shared_yaxes=True, horizontal_spacing=0.03)
    for k, t in enumerate(traces(rows[0])):
        fig.add_trace(t, row=1, col=1 if k == 0 else 2)
    fig.add_scatter(x=first["power"], y=first["z_cm"], mode="lines", line=dict(color=style.MUTED, dash="dash"),
                    name="first step", hoverinfo="skip", row=1, col=2)
    fig.frames = [go.Frame(name=str(x.step), data=traces(x), traces=[0, 1, 2], layout=dict(title=dict(text=title(x)))) for x in rows]
    go_to = lambda ms: dict(mode="immediate", frame=dict(duration=ms, redraw=True), transition=dict(duration=0))
    fig.update_layout(
        title=title(rows[0]), height=620, margin=dict(b=130), bargap=0.2,
        updatemenus=[dict(type="buttons", direction="left", x=0, y=-0.17, xanchor="left", yanchor="top", showactive=False,
                          buttons=[dict(label="Play", method="animate", args=[None, {**go_to(700), "fromcurrent": True}]),
                                   dict(label="Pause", method="animate", args=[[None], go_to(0)])])],
        sliders=[dict(x=0.2, len=0.8, y=-0.13, yanchor="top", currentvalue=dict(visible=False),
                      steps=[dict(label="EOC" if x.eoc else f"{x.t_days:.0f} d", method="animate", args=[[str(x.step)], go_to(0)])
                             for x in rows])])
    fig.update_yaxes(range=[-top, top])
    fig.update_yaxes(title_text="height from core midplane (cm)", col=1)
    fig.update_xaxes(range=[xmin, xmax], title_text="relative power (mean = 1)", col=2)
    fig.show()

w.interact(movie, cycle=cycle_slider(), group=w.Dropdown(options=GROUPS, description="fuel"));
"""),
("md", """
## Every step on one chart
One curve per step, darker = bank deeper in.  Diamonds mark the absorber tip on each curve.
"""),
("code", """
def overlay(cycle, group):
    import plotly.colors as pc
    p, s = pick(cycle, group)
    deepest = max(100 * s["insertion"].max(), 1.0)
    fig = go.Figure()
    for x in s.itertuples():
        c = p[p["step"] == x.step]
        color = pc.sample_colorscale(RAMP, [min(x.insertion * 100 / deepest, 1.0)])[0]
        label = ("end of cycle" if x.eoc else f"day {x.t_days:.0f}") + f", bank {100 * x.insertion:.0f} % in"
        fig.add_scatter(x=c["power"], y=c["z_cm"], mode="lines", line=dict(color=color, width=2), showlegend=False,
                        hovertemplate=label + "<br>%{y:+.1f} cm: ×%{x:.3f}<extra></extra>")
        if x.insertion > 0:
            fig.add_scatter(x=[np.interp(x.tip_cm, c["z_cm"], c["power"])], y=[x.tip_cm], mode="markers", showlegend=False,
                            marker=dict(symbol="diamond", color=color, size=11, line=dict(color=style.INK, width=1)),
                            hovertemplate=label + "<br>tip at %{y:+.1f} cm<extra></extra>")
    fig.add_scatter(x=[None], y=[None], mode="markers", showlegend=False, hoverinfo="skip",
                    marker=dict(color=[0], cmin=0, cmax=deepest, colorscale=RAMP, showscale=True,
                                colorbar=dict(title="bank<br>insertion (%)", thickness=14, outlinewidth=0)))
    fig.update_layout(title=f"Cycle {cycle}: axial power shape at every step, {rods.GROUP_LABEL[group]}", height=580,
                      xaxis_title="relative power (mean = 1)",
                      yaxis=dict(title="height from core midplane (cm)", range=[-H / 2, H / 2]))
    fig.show()

w.interact(overlay, cycle=cycle_slider(), group=w.Dropdown(options=GROUPS, description="fuel"));
"""),
("md", """
## The whole cycle at a glance
Height against time, with the absorber tip drawn over it.  *Change* subtracts the first step: red =
gained power share since then, blue = lost it.  Each step's starting shape is held until the next step.
"""),
("code", """
def heat(cycle, group, show):
    p, s = pick(cycle, group)
    p, s = p[~p["eoc"]], s[~s["eoc"]]
    grid = p.pivot(index="z_cm", columns="step", values="power")
    days = p.groupby("step")[["t_days", "days"]].first()
    edges = np.r_[days["t_days"], days["t_days"].iloc[-1] + days["days"].iloc[-1]]
    dz = H / len(grid)
    z = grid.to_numpy()
    if show == "change":
        z = z - z[:, :1]
        lim = max(np.abs(z).max(), 0.01)
        look = dict(colorscale=[[i / (len(style.DIVERGING) - 1), c] for i, c in enumerate(style.DIVERGING)], zmin=-lim, zmax=lim)
        name, fmt = "change in<br>relative power", "%{z:+.3f}"
    else:
        look, name, fmt = dict(colorscale=RAMP), "relative<br>power", "×%{z:.3f}"
    fig = go.Figure(go.Heatmap(x=edges, y=np.r_[grid.index - dz / 2, H / 2], z=z, **look,
                               colorbar=dict(title=name, thickness=14, outlinewidth=0),
                               hovertemplate="day %{x:.0f}, %{y:+.1f} cm: " + fmt + "<extra></extra>"))
    tip = np.r_[s["tip_cm"], s["tip_cm"].iloc[-1]]
    fig.add_scatter(x=edges, y=tip, mode="lines", line=dict(color=style.INK, width=3, shape="hv"), name="absorber tip",
                    showlegend=True, hovertemplate="day %{x:.0f}: tip at %{y:+.1f} cm<extra></extra>")
    fig.update_layout(title=f"Cycle {cycle}: axial power through the cycle, {rods.GROUP_LABEL[group]}", height=520,
                      xaxis=dict(title="days into cycle", showgrid=False),
                      yaxis=dict(title="height from core midplane (cm)", range=[-H / 2, H / 2], showgrid=False))
    fig.show()

w.interact(heat, cycle=cycle_slider(), group=w.Dropdown(options=GROUPS, description="fuel"),
           show=w.ToggleButtons(options=[("relative power", "power"), ("change from first step", "change")], value="power", description="show"));
"""),
("md", """
## Shape against bank position, every cycle
Each line is one cycle, read left to right as the bank withdraws; darker = later cycle.  Points
stacked at one insertion are steps where the bank did not move, so their spread is burnup and
Monte Carlo noise.  In the smeared `cycle`-profile runs that noise is 1–2 % of axial offset; the
pin-level `burnup` runs are several times smoother.
"""),
("code", """
def against_bank(group):
    s = sh[sh["group"] == group]
    ramp = style.SEQ_BLUE[2:]
    fig = make_subplots(rows=1, cols=2, subplot_titles=("axial offset (%)", "axial peaking factor Fz"), horizontal_spacing=0.1)
    for i, c in enumerate(CYCLES):
        d = s[s["cycle"] == c].sort_values("step")
        color = ramp[round(i * (len(ramp) - 1) / max(len(CYCLES) - 1, 1))]
        for col, y in ((1, "axial_offset_pct"), (2, "fz")):
            fig.add_scatter(x=100 * d["insertion"], y=d[y], mode="lines+markers", name=f"cycle {c}", legendgroup=str(c),
                            showlegend=col == 1, line=dict(color=color), marker=dict(color=color, size=7), customdata=d["t_days"],
                            hovertemplate=f"cycle {c}, day %{{customdata:.0f}}<br>bank %{{x:.1f}} % in: %{{y:.2f}}<extra></extra>",
                            row=1, col=col)
    fig.update_xaxes(title_text="bank insertion (%), withdrawing →", autorange="reversed")
    fig.update_layout(title=f"Power shape against bank insertion, {rods.GROUP_LABEL[group]}", height=500)
    style.legend_below(fig, y=-0.2)
    fig.show()

w.interact(against_bank, group=w.Dropdown(options=GROUPS, description="fuel"));
"""),
("md", """
## Next to the rods and away from them
Drivers sharing a face with a control assembly against all the others.  The gap between the two is
the rods' local effect, on top of the core-wide tilt.
"""),
("code", """
NEAR = [("next_to_rod", style.CATEGORICAL[1]), ("away_from_rod", style.CATEGORICAL[0])]

def local(cycle):
    s = sh[(sh["cycle"] == cycle) & (sh["group"] == "drivers")].sort_values("step")
    a, b = s.iloc[0], s.iloc[-1]
    end = "end of cycle" if b["eoc"] else f"day {b['t_days']:.0f}"
    fig = make_subplots(rows=1, cols=3, horizontal_spacing=0.08, subplot_titles=(
        f"start, bank {100 * a['insertion']:.0f} % in", f"{end}, bank {100 * b['insertion']:.0f} % in", "axial offset (%)"))
    for g, color in NEAR:
        p, d = pick(cycle, g)
        for col, step in ((1, a["step"]), (2, b["step"])):
            c = p[p["step"] == step]
            fig.add_scatter(x=c["power"], y=c["z_cm"], mode="lines", line=dict(color=color), name=rods.GROUP_LABEL[g], legendgroup=g,
                            showlegend=col == 1, hovertemplate="%{y:+.1f} cm: ×%{x:.3f}<extra></extra>", row=1, col=col)
        fig.add_scatter(x=d["t_days"], y=d["axial_offset_pct"], mode="lines+markers", line=dict(color=color), marker=dict(color=color),
                        showlegend=False, customdata=100 * d["insertion"], row=1, col=3,
                        hovertemplate="day %{x:.0f}, bank %{customdata:.0f} % in: %{y:+.1f} %<extra></extra>")
    for col, x in ((1, a), (2, b)):
        if x["insertion"] > 0:
            fig.add_hline(x["tip_cm"], line=dict(color=style.INK, dash="dot", width=1.5), row=1, col=col)
        fig.update_xaxes(title_text="relative power", range=[0, 1.05 * prof.loc[prof["group"].isin([g for g, _ in NEAR]), "power"].max()], row=1, col=col)
        fig.update_yaxes(range=[-H / 2, H / 2], row=1, col=col)
    fig.update_yaxes(title_text="height from core midplane (cm)", row=1, col=1)
    fig.update_xaxes(title_text="days into cycle", row=1, col=3)
    fig.update_layout(title=f"Cycle {cycle}: drivers next to and away from the rods (dotted = absorber tip)", height=520)
    style.legend_below(fig, y=-0.18)
    fig.show()

if "next_to_rod" in set(prof["group"]):
    w.interact(local, cycle=cycle_slider());
else:
    print("this run's loadout is not on disk, so the rod slots are unknown")
"""),
("md", "## Numbers, start and end of each cycle\nAll drivers."),
("code", """
def ends(d):
    d = d.sort_values("step")
    a, b = d.iloc[0], d.iloc[-1]
    return pd.Series({"last day": b["t_days"], "bank start (%)": 100 * a["insertion"], "bank end (%)": 100 * b["insertion"],
                      "axial offset start (%)": a["axial_offset_pct"], "axial offset end (%)": b["axial_offset_pct"],
                      "Fz start": a["fz"], "Fz end": b["fz"],
                      "peak start (cm)": a["peak_cm"], "peak end (cm)": b["peak_cm"]})

table = pd.DataFrame({c: ends(d) for c, d in sh[sh["group"] == "drivers"].groupby("cycle")}).T.rename_axis("cycle").round(2)
table
"""),
]


# --------------------------------------------------------------------------- 11
NOTEBOOKS["11_solid_core.ipynb"] = [
("md", """
# 11 — Solid 3-D core

The core as solid hex prisms, coloured by power, burnup, plutonium, fissile change or minor actinides, with the
control rods at their real height.  Cut a wedge out, slice it from the top, hide low values, hover for one cell's
numbers, or press **Play** to run through every depletion step.

Cells are the run's real resolution, nothing is interpolated: 20 heights for power, one value per depletion zone
(5 in `z5` runs, 1 in smeared runs) for burnup and contents.
"""),
("code", SETUP + """
import html as _html
from IPython.display import HTML
from analysis import solid
cat = runs.list_runs(kinds=("cycle",))
cat = cat[(cat["cycles_done"] > 0) & ~cat["run"].str.startswith("_")]
cat = cat.sort_values(["axial_zones", "rods", "last_write"], ascending=False)
run_w = w.Dropdown(options=list(cat["run"]), description="run", layout=w.Layout(width="95%"))
display(run_w)
"""),
("md", "Re-run from here after changing the run.  Loading takes about 10–20 s."),
("code", """
page = solid.html(run_w.value)
display(HTML(f'<div><iframe srcdoc="{_html.escape(page)}" style="width:100%;height:760px;border:1px solid #e4e4e4"></iframe></div>'))
"""),
("md", """
To keep or send the same view as one file (opens in any browser, offline):
`./run_openmc.sh python -m analysis.solid runs/<run>` → `figures/solid/<run>.html`
"""),
]


# --------------------------------------------------------------------------- 12
NOTEBOOKS["12_rod_placement_error.ipynb"] = [
("md", """
# 12 — Control-rod placement error

Before each depletion step the runner searches for the bank position that should hold k-eff at 1.  The step's own
transport then shows what k that position really gave.  The **placement error** is the difference, in pcm
(100 pcm = 0.001 in k).  Positive = k too high = bank too far out.

The error has two parts, which add up exactly:

* **Search miss**: the search accepts a position once its k is within 100 pcm (or 2σ) of its target.
* **Model offset**: the search uses a quicker model than the depletion.  The runner corrects for the usual difference;
  this is what the correction missed, plus the random noise of both transports.

Steps where the bank is **already fully out** and k still falls short are drawn grey and left out of the statistics:
there the core has run out of reactivity, which is not a placement error.
"""),
("code", SETUP + """
from analysis import placement, rods
cat = placement.placement_runs()
run_w = w.Dropdown(options=list(cat["run"]), description="run", layout=w.Layout(width="95%"))
display(run_w)
"""),
("md", "Re-run from here after changing the run."),
("code", """
RUN = run_w.value
st = placement.steps(RUN)
held, out = st[st["held"]], st[~st["held"]]
S, W, TOL = placement.summary(RUN), placement.worth(RUN), placement.TOLERANCE_PCM
BLUE, ORANGE = style.CATEGORICAL[:2]
if rods.bank_suspect(RUN):
    display(Markdown("**Campaign 1 GPU run.** Its depletion k read 300–1,000 pcm low (fixed 2026-12-24), so this shows how well "
                     "the runner hit *that* k, not the true one."))
if S is None:
    display(Markdown("No step in this run had the bank in control."))
else:
    cm = f" Typical distance from the right position: **{S['median_cm']:.1f} cm** (worst {S['worst_cm']:.1f} cm)." if W else ""
    display(Markdown(f"**{S['within_pct']:.0f} % of {S['steps']} steps are within ±{TOL:.0f} pcm.** Mean error {S['mean_pcm']:+.0f} pcm, "
                     f"scatter (1 SD) {S['sd_pcm']:.0f} pcm, worst {S['worst_pcm']:+.0f} pcm ({S['worst_at']}).{cm}"))

def step_text(d):
    return [f"cycle {r.cycle}, day {r.day:.0f}<br>bank {100 * r.insertion:.1f} % in ({r.status})<br>k = {r.k:.5f} ± {r.k_unc:.5f}" for r in d.itertuples()]

def cycle_axis(fig, **kw):
    starts = st.groupby("cycle")["run_day"].min()
    for x in starts.iloc[1:]:
        fig.add_vline(x, line=dict(color=style.GRID, width=1), layer="below", **kw)
    fig.update_xaxes(title_text="cycle (ticks at each cycle's start)", tickvals=list(starts), ticktext=[str(c) for c in starts.index], showgrid=False, **kw)
"""),
("md", """
## How far from k = 1, step by step
Shaded = the ±200 pcm allowed by test T1.2.  Bars are 1σ of the step's transport.  Diamonds are the end of each
cycle, where the bank still sits at the last step's position and the fuel has burned under it, so k sags.
"""),
("code", """
def error_plot(show_out, show_eoc):
    fig = go.Figure()
    fig.add_hrect(-TOL, TOL, fillcolor=style.GRID, opacity=0.55, line_width=0, layer="below")
    fig.add_hline(0, line=dict(color=style.INK, width=1))
    def points(d, name, color, symbol="circle"):
        fig.add_scatter(x=d["run_day"], y=d["error_pcm"], mode="markers", name=name, marker=dict(color=color, symbol=symbol, size=9),
                        error_y=dict(array=d["error_sd"], color=color, thickness=1, width=0),
                        text=step_text(d) if "status" in d else [f"end of cycle {c}<br>bank {100 * i:.1f} % in" for c, i in zip(d["cycle"], d["insertion"])],
                        hovertemplate="<b>%{y:+.0f} pcm</b><br>%{text}<extra></extra>")
    points(held, "bank holding k", BLUE)
    if show_out and len(out):
        points(out, "bank fully out (or in)", style.MUTED)
    eoc = placement.end_of_cycle(RUN)
    if show_eoc and len(eoc):
        points(eoc, "end of cycle, bank not moved", ORANGE, "diamond")
    cycle_axis(fig)
    fig.update_layout(title="k-eff minus target at every step", height=520, yaxis_title="error (pcm)")
    fig.show()

w.interact(error_plot, show_out=w.Checkbox(value=False, description="show bank fully out"),
           show_eoc=w.Checkbox(value=False, description="show end of cycle"));
"""),
("md", """
## Where the error comes from
The two parts of each step's error.  Points scattered evenly around zero are noise and tolerance; a run of points on one side
is a correction that is off.
"""),
("code", """
if len(held):
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, shared_yaxes="all", vertical_spacing=0.09,
                        subplot_titles=("Search miss", "Model offset not corrected"))
    for row, col, color in ((1, "search_pcm", BLUE), (2, "offset_pcm", ORANGE)):
        fig.add_scatter(x=held["run_day"], y=held[col], mode="markers", marker=dict(color=color), showlegend=False, text=step_text(held),
                        hovertemplate="<b>%{y:+.0f} pcm</b><br>%{text}<extra></extra>", row=row, col=1)
        fig.add_hline(0, line=dict(color=style.INK, width=1), row=row, col=1)
        fig.add_hline(held[col].mean(), line=dict(color=color, dash="dash"), row=row, col=1,
                      annotation_text=f"mean {held[col].mean():+.0f}", annotation_font_color=style.INK)
        cycle_axis(fig, row=row, col=1)
    fig.update_xaxes(title_text="", row=1, col=1)
    fig.update_yaxes(title_text="pcm")
    fig.update_layout(title="The two parts of the error", height=620)
    fig.show()
    display(pd.DataFrame({"mean (pcm)": [S["search_mean"], S["offset_mean"], S["mean_pcm"]],
                          "scatter, 1 SD (pcm)": [S["search_sd"], S["offset_sd"], S["sd_pcm"]]},
                         index=["search miss", "model offset", "total"]).round(0).astype(int))
    print(f"Random noise alone would scatter the model offset by about {S['noise_pcm']:.0f} pcm.")
"""),
("md", """
## The same error in centimetres
How far the absorber tip was from where it should have been.  Above zero = too far out.  Approximate: it uses one
measured worth curve, scaled to the bank worth of the startup core, and ignores how worth changes with burnup.
"""),
("code", """
cm = held.dropna(subset=["off_cm"])
if W is None or cm.empty:
    print("No bank worth on disk for this run's rods, so the error can't be put in cm.")
else:
    fig = go.Figure()
    fig.add_hline(0, line=dict(color=style.INK, width=1))
    fig.add_scatter(x=cm["run_day"], y=cm["off_cm"], mode="markers", marker=dict(color=BLUE), showlegend=False,
                    customdata=cm["error_pcm"], text=step_text(cm),
                    hovertemplate="<b>%{y:+.1f} cm</b> (%{customdata:+.0f} pcm)<br>%{text}<extra></extra>")
    cycle_axis(fig)
    fig.update_layout(title="Bank tip distance from the right position", height=440, yaxis_title="cm, + = too far out")
    fig.show()
    print(f"Bank worth {W['pcm']:.0f} pcm, B-10 {100 * W['b10']:.0f} % ({W['source']})"
          + ("" if W["own"] else "; no check for this loadout with these rods, so the breakeven core's worth is used"))
    if len(cm) < len(held):
        print(f"{len(held) - len(cm)} steps left out: the bank had no travel left to correct them.")
"""),
("md", "## Does it depend on where in the cycle?\nRed = k too high, blue = too low; blank = bank not in control.  A column of one colour is a repeating error."),
("code", """
if len(held):
    grid = held.pivot(index="cycle", columns="step", values="error_pcm")
    lim = max(TOL, float(np.nanmax(np.abs(grid.to_numpy()))))
    scale = [[i / (len(style.DIVERGING) - 1), c] for i, c in enumerate(style.DIVERGING)]
    fig = go.Figure(go.Heatmap(z=grid, x=grid.columns, y=grid.index, zmin=-lim, zmax=lim, colorscale=scale, xgap=2, ygap=2,
                               texttemplate="%{z:+.0f}", colorbar=dict(title="pcm", thickness=14, outlinewidth=0),
                               hovertemplate="cycle %{y}, step %{x}: %{z:+.0f} pcm<extra></extra>"))
    fig.update_xaxes(title_text="step in cycle", dtick=1, showgrid=False)
    fig.update_yaxes(title_text="cycle", dtick=1, autorange="reversed", showgrid=False)
    fig.update_layout(title="Error by cycle and step (pcm)", height=220 + 42 * len(grid))
    fig.show()
"""),
("md", """
## All runs
Dot = mean error, bar = scatter (1 SD) over the steps where the bank held k.  Pin-level GPU runs from before the 2026-12-24
fix are marked: their k itself was wrong.
"""),
("code", """
every = pd.DataFrame([s for r in cat["run"] if (s := placement.summary(r)) and s["steps"] >= 5])
every["before_fix"] = [rods.bank_suspect(r) for r in every["run"]]
every = every.sort_values("rms_pcm", ascending=False)
short = [r.replace("__cycles", "").replace("__sh-low_leakage", "").replace("__rods", "").replace("_k103_rods", "").replace("prism_", "") for r in every["run"]]
fig = go.Figure()
fig.add_vrect(-TOL, TOL, fillcolor=style.GRID, opacity=0.55, line_width=0, layer="below")
for flag, name, color in ((False, "k sound", BLUE), (True, "GPU k before the fix", ORANGE)):
    m = (every["before_fix"] == flag).to_numpy()
    fig.add_scatter(x=every["mean_pcm"][m], y=np.array(short)[m], mode="markers", name=name, marker=dict(color=color, size=10),
                    error_x=dict(array=every["sd_pcm"][m], color=color, thickness=2, width=0),
                    customdata=every[["run", "steps", "within_pct"]][m],
                    hovertemplate="%{customdata[0]}<br><b>%{x:+.0f} pcm</b> mean, %{customdata[2]:.0f} % of %{customdata[1]} steps within ±200<extra></extra>")
fig.update_yaxes(categoryorder="array", categoryarray=short, automargin=True)
fig.update_layout(title="Mean placement error and scatter per run", xaxis_title="error (pcm)", height=200 + 30 * len(every))
fig.show()
every[["run", "steps", "bank_out", "mean_pcm", "sd_pcm", "rms_pcm", "within_pct", "worst_pcm", "search_mean", "offset_mean", "median_cm", "before_fix"]].round(1).reset_index(drop=True)
"""),
]


def main(execute: bool, only: str = "") -> None:
    for old in ("01_criticality.ipynb", "02_breeding.ipynb", "03_flux_spectra.ipynb", "04_leakage.ipynb",
                "05_inventories.ipynb"):
        p = HERE / old
        if p.exists() and old not in NOTEBOOKS:
            p.unlink()
    owner = HERE.stat()
    chosen = {k: v for k, v in NOTEBOOKS.items() if k.startswith(only)}
    for name, cells in chosen.items():
        nbf.write(nb(cells), HERE / name)
        if os.geteuid() == 0:       # via run_openmc.sh: hand the file back so JupyterLab can save it
            os.chown(HERE / name, owner.st_uid, owner.st_gid)
        print("wrote", name)
    if execute:
        failed = [name for name in chosen if not replay(name)]
        print("all notebooks OK" if not failed else f"FAILED: {', '.join(failed)}")
        sys.exit(1 if failed else 0)


def replay(name: str) -> bool:
    """Run one notebook's code cells in-process (see the module docstring).  True if all pass."""
    import os
    import time
    import traceback
    import IPython.display as ipd
    import ipywidgets as w
    import plotly.basedatatypes as bdt

    figs = [0]

    def show(fig, *a, **k):
        fig.to_json()
        figs[0] += 1

    def display(*objs, **k):
        for o in objs:
            if hasattr(o, "to_html"):
                o.to_html()

    def default(v):           # what w.interact would start the widget at
        if hasattr(v, "value"):
            return v.value
        if isinstance(v, dict):
            return next(iter(v.values()))
        if isinstance(v, (list, tuple)) and v and not isinstance(v[0], (int, float)):
            return v[0][1] if isinstance(v[0], tuple) else v[0]
        if isinstance(v, tuple) and len(v) in (2, 3):     # (min, max[, step]) slider
            return type(v[0])((v[0] + v[1]) / 2) if isinstance(v[0], int) else (v[0] + v[1]) / 2
        return v

    def interact(f, **kw):
        f(**{k: default(v) for k, v in kw.items()})

    saved = (bdt.BaseFigure.show, ipd.display, w.interact)
    bdt.BaseFigure.show, ipd.display, w.interact = show, display, interact
    cwd = os.getcwd()
    os.chdir(HERE)
    ns: dict = {}
    t0 = time.time()
    try:
        for i, cell in enumerate(nb(NOTEBOOKS[name]).cells):
            if cell.cell_type != "code":
                continue
            try:
                exec(compile(cell.source, f"{name}[cell {i}]", "exec"), ns)
                last = cell.source.strip().splitlines()[-1] if cell.source.strip() else ""
                if last and not last.startswith((" ", "#")) and not last.rstrip().endswith(";"):
                    try:      # the cell's last expression is what the notebook displays
                        display(eval(compile(last, f"{name}[cell {i}]", "eval"), ns))
                    except SyntaxError:
                        pass
            except Exception:
                print(f"FAIL {name} cell {i}")
                traceback.print_exc(limit=4)
                return False
    finally:
        bdt.BaseFigure.show, ipd.display, w.interact = saved
        os.chdir(cwd)
    print(f"OK   {name}  ({figs[0]} figures, {time.time() - t0:.0f} s)")
    return True

if __name__ == "__main__":
    main("--execute" in sys.argv, sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else "")
