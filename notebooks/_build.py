"""Writes the analysis notebooks (outputs cleared).  Edit here, then:

    ./run_openmc.sh python notebooks/_build.py            # rewrite notebooks/*.ipynb
    ./run_openmc.sh python notebooks/_build.py --execute  # and run each one (smoke test)

Shared code lives in analysis/ (runs, timing, compare, maps, style); keep notebook cells thin.
"""
from __future__ import annotations

import subprocess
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


def main(execute: bool) -> None:
    for old in ("01_criticality.ipynb", "02_breeding.ipynb", "03_flux_spectra.ipynb", "04_leakage.ipynb",
                "05_inventories.ipynb"):
        p = HERE / old
        if p.exists() and old not in NOTEBOOKS:
            p.unlink()
    for name, cells in NOTEBOOKS.items():
        nbf.write(nb(cells), HERE / name)
        print("wrote", name)
    if execute:
        out = Path("/tmp/nb_exec")
        out.mkdir(exist_ok=True)
        for name in NOTEBOOKS:
            r = subprocess.run([sys.executable, "-m", "jupyter", "nbconvert", "--to", "notebook", "--execute",
                                "--ExecutePreprocessor.timeout=1200", "--output-dir", str(out), str(HERE / name)],
                               capture_output=True, text=True, cwd=HERE)
            print(("OK  " if r.returncode == 0 else "FAIL") + " " + name)
            if r.returncode:
                print(r.stderr[-3000:])


if __name__ == "__main__":
    main("--execute" in sys.argv)
