"""Startup-core loading check: can this loading run a whole cycle, and can the bank hold it?

For a loadout's startup core (cycle 0, exactly as fuel_cycle.cycle_runner would load it):

  1. BOC k on the search model with the control bank fully inserted and fully withdrawn
     (two transports) -> the bank's worth for this core;
  2. cycle-0 depletion with the bank fully withdrawn, out to the longest cycle asked for
     (the loadout's cycle_length_days by default; --lengths adds more).

From k(t) with the bank out it reports, per cycle length L:
  * EOC k as loaded, and whether it stays >= 1 + margin                      (T1.2)
  * the reactivity swing BOC -> L (pcm)
  * the bank-out BOC k a loading would need to end at 1 + margin, assuming the same swing
  * whether the bank could hold that BOC k down to rod_k_target              (T1.1 / T7.4)
  * whether it keeps the stuck-rod shutdown margin: bank in, its highest-worth rod stuck
    out (one per 120-degree group, CycleRunner._stuck_rod_check)                (T3.6)
and the longest cycle this loading supports (k(t) crossing 1 + margin).

Approximations, stated in check.json: depleting with the bank out burns the core a little
differently from the rod programme (rods shift power outward while in); the needed BOC k
assumes the swing does not change with a slightly different loading; smeared geometry by
default (pin-level models read +150...+250 pcm higher, CLAUDE.md).

    ./run_openmc.sh python -m fuel_cycle.loading_check run core_loadouts/prism_breakeven_k103_rods.json \\
        [--backend gpu|cpu] [--profile cycle] [--lengths 365,550] [--margin-pcm 200]
        # -> runs/loading_check__<loadout>__<backend>/check.json (resumable)
    ./run_openmc.sh python -m fuel_cycle.loading_check summarize    # -> runs/loading_check_summary/summary.{csv,md,png}
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Optional

import numpy as np
import openmc
import openmc.deplete

from build_prism_core import RUN_PROFILES
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig, _pin_material_ids
from fuel_cycle.nfrc import NFRCConfig
from geometry.absorbers import rods_from_types

RUNS = Path("runs")
PREFIX = "loading_check__"   # flat run dirs: gpuq.py only scans runs/*/gpu_spool/


def rho(k: float) -> float:
    return (k - 1.0) / k


def k_of_rho(r: float) -> float:
    return 1.0 / (1.0 - r)


def _config(loadout: str, backend: str, profile: str, max_days: float, pins: bool) -> CycleRunnerConfig:
    doc = json.loads(Path(loadout).read_text())
    mission = doc.get("fuel_cycle", {})
    kw = dict(cycle_length_days=max_days, profile=profile, pin_level=pins, axial_zones=1,
              nfrc=NFRCConfig(external_feed=mission.get("external_feed", "reactor_grade")),
              reload_mode=mission.get("reload_mode", "tru"),
              rod_bank=tuple(mission.get("rod_bank", ["control"])),
              rod_k_target=mission.get("rod_k_target", 1.0),
              k_target=mission.get("k_target", 1.005), k_max=mission.get("k_max", 1.010),
              search_profile="quick", search_backend=backend)
    if backend == "gpu":
        from fuel_cycle.gpu_deplete import DIRECT_NUCLIDES
        kw.update(depletion_backend="gpu", reaction_rate_mode="flux", flux_direct_nuclides=tuple(DIRECT_NUCLIDES),
                  gpu_axial_profile=None)     # power_axial is not needed here
    return CycleRunnerConfig(**kw)


def run(loadout: str, backend: str = "gpu", profile: Optional[str] = None, lengths=(),
        margin_pcm: float = 200.0, pins: bool = False, out: Optional[Path] = None,
        days: Optional[float] = None) -> dict:
    doc = json.loads(Path(loadout).read_text())
    mission = doc.get("fuel_cycle", {})
    length = float(days or doc.get("cycle_length_days", 365.0))
    lengths = sorted({length, *map(float, lengths)})
    profile = profile or ("gpu_burnup" if backend == "gpu" else "cycle")
    out = Path(out or RUNS / f"{PREFIX}{Path(loadout).stem}__{backend}{'__pins' if pins else ''}")
    if out.resolve().parent != RUNS.resolve():
        raise SystemExit(f"--out must be a directory directly under runs/ (the GPU worker scans runs/*/gpu_spool): {out}")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "check.json"
    res = json.loads(path.read_text()) if path.exists() else {}
    res.update(loadout=loadout, backend=backend, profile=profile, pins=pins, cycle_length_days=length,
               lengths_days=lengths, margin_pcm=margin_pcm, rod_k_target=mission.get("rod_k_target", 1.0),
               k_target=mission.get("k_target", 1.005), k_max=mission.get("k_max", 1.010))

    def save():
        path.write_text(json.dumps(res, indent=1))

    cfg = _config(loadout, backend, profile, max(lengths), pins)
    if backend == "gpu":
        cfg.gpu_deplete_profile = profile
    r = CycleRunner(loadout, str(out), cfg)
    r._load_loadout()
    r._check_model_detail()
    state = r._load_or_initialize_state()
    bank = r._bank_types
    res["bank"] = bank

    # ---- bank worth on the search model (smeared for pin-level, like the rod programme) ----
    t0 = time.time()
    for key, ins in (("k_bank_in", 1.0), ("k_bank_out_search", 0.0)):
        if not bank or key in res:
            continue
        k, s = r._transport_keff(state.in_core, 0, out / f"search_{key}", rods=r._rods(ins))
        res[key] = [k, s]
        print(f"  {key}: {k:.5f} ± {s:.5f}  [{r._last_search_backend}]")
        save()
    res.setdefault("seconds", {})["bank_worth"] = res.get("seconds", {}).get("bank_worth", 0) + time.time() - t0

    # ---- stuck-rod shutdown margin at BOC (T3.6) -------------------------------------------
    cycle_dir = r._cycle_dir(0)
    mats = r._build_per_assembly_mats(state.in_core, 0)
    _pin_material_ids(mats, cycle_dir, r._base_mats_dict.values())
    if bank and "stuck_rod" not in res:
        t0 = time.time()
        res["stuck_rod"] = r._stuck_rod_check(state, 0, mats)
        res["seconds"]["stuck_rod"] = time.time() - t0
        save()

    # ---- cycle-0 depletion, bank fully out --------------------------------------------------
    t0 = time.time()
    rods = r._rods(0.0) if bank else rods_from_types(r._asm_types)
    model = r._model(state.in_core, mats, profile, rods)
    model.export_to_xml(directory=cycle_dir)
    dep = r._deplete(model, cycle_dir, 0)
    t, kk = openmc.deplete.Results(dep).get_keff(time_units="d")
    res["k_t"] = dict(days=t.tolist(), k=kk[:, 0].tolist(), k_sd=kk[:, 1].tolist())
    res["seconds"]["depletion"] = res["seconds"].get("depletion", 0) + time.time() - t0
    res["analysis"] = analyse(res)
    save()
    _print(res)
    return res


def analyse(res: dict) -> dict:
    """Swing, EOC k and the BOC k needed per cycle length; the bank's limits."""
    days = np.array(res["k_t"]["days"])
    k = np.array(res["k_t"]["k"])
    sd = np.array(res["k_t"]["k_sd"])
    k_lim = 1.0 + res["margin_pcm"] / 1e5
    a = {"k_boc_out": float(k[0]), "k_boc_out_sd": float(sd[0]), "k_limit": k_lim}
    below = np.nonzero(k < k_lim)[0]
    if below.size == 0:
        a["max_days_at_limit"] = None                  # never drops below the limit in the range run
        a["max_days_note"] = f"> {days[-1]:.0f} d (k stays above the limit)"
    elif below[0] == 0:
        a["max_days_at_limit"] = 0.0
    else:
        i = below[0]
        a["max_days_at_limit"] = float(np.interp(k_lim, [k[i], k[i - 1]], [days[i], days[i - 1]]))
    worth = hold = None
    if "k_bank_in" in res and "k_bank_out_search" in res:
        worth = (rho(res["k_bank_out_search"][0]) - rho(res["k_bank_in"][0])) * 1e5
        hold = k_of_rho(rho(res["rod_k_target"]) + worth / 1e5)   # highest bank-out BOC k it can hold
        a.update(bank_worth_pcm=worth, k_hold_max=hold)
    sr_max = None
    sr = res.get("stuck_rod")
    if sr and "k_bank_out_search" in res:
        # worth of the bank with its worst rod stuck out; the highest bank-out BOC k that still
        # leaves the required shutdown margin with that rod stuck (worth taken as fixed)
        w_sr = (rho(res["k_bank_out_search"][0]) - rho(sr["k_stuck"])) * 1e5
        sr_max = k_of_rho((w_sr - sr["required_pcm"]) / 1e5)
        eol = float(sr.get("eol_allowance_pcm", 1500.0))   # end-of-life absorber loss (reported only)
        sr_max_eol = k_of_rho((w_sr - eol - sr["required_pcm"]) / 1e5)
        a.update(stuck_rod_eol_allowance_pcm=eol, stuck_rod_margin_eol_pcm=sr["margin_pcm"] - eol,
                 k_stuck_rod_max_eol=sr_max_eol)
        a.update(stuck_rod_k=sr["k_stuck"], stuck_rod_margin_pcm=sr["margin_pcm"],
                 stuck_rod_margin_sd_pcm=sr["margin_sd_pcm"], stuck_rod_required_pcm=sr["required_pcm"],
                 stuck_rod_pass=sr["pass"], stuck_rod_slot=sr["worst_slot"],
                 stuck_bank_worth_pcm=w_sr, k_stuck_rod_max=sr_max)
    rows = []
    for L in res["lengths_days"]:
        if L > days[-1] + 1e-6:
            continue
        k_eoc = float(np.interp(L, days, k))
        swing = (rho(k[0]) - rho(k_eoc)) * 1e5
        k_need = k_of_rho(rho(k_lim) + swing / 1e5)
        rows.append(dict(days=L, k_eoc=k_eoc, swing_pcm=swing, eoc_ok=k_eoc >= k_lim,
                         k_boc_needed=k_need,
                         bank_can_hold=None if hold is None else bool(k_need <= hold),
                         stuck_rod_ok=None if sr_max is None else bool(k_need <= sr_max),
                         stuck_rod_ok_eol=None if sr_max is None else bool(k_need <= a["k_stuck_rod_max_eol"]),
                         within_k_max=bool(k_need <= res["k_max"])))
    a["by_length"] = rows
    return a


def _print(res: dict) -> None:
    a = res["analysis"]
    print(f"\n{Path(res['loadout']).stem} ({res['backend']}, {res['profile']}):  bank-out BOC k "
          f"{a['k_boc_out']:.5f} ± {a['k_boc_out_sd']:.5f}")
    if "bank_worth_pcm" in a:
        print(f"  bank worth {a['bank_worth_pcm']:.0f} pcm -> holds a bank-out BOC k up to {a['k_hold_max']:.4f} "
              f"at k = {res['rod_k_target']}")
    if "stuck_rod_margin_pcm" in a:
        print(f"  T3.6 stuck rod ({a['stuck_rod_slot']}): k {a['stuck_rod_k']:.5f}, shutdown margin "
              f"{a['stuck_rod_margin_pcm']:.0f} ± {a['stuck_rod_margin_sd_pcm']:.0f} pcm (need "
              f"{a['stuck_rod_required_pcm']:.0f}): {'pass' if a['stuck_rod_pass'] else 'FAIL'}; keeps the margin "
              f"up to a bank-out BOC k of {a['k_stuck_rod_max']:.4f}")
        if "k_stuck_rod_max_eol" in a:
            print(f"  end of absorber life (-{a['stuck_rod_eol_allowance_pcm']:.0f} pcm, reported only): margin "
                  f"{a['stuck_rod_margin_eol_pcm']:.0f} pcm, up to a bank-out BOC k of {a['k_stuck_rod_max_eol']:.4f}")
    m = a.get("max_days_at_limit")
    print(f"  longest cycle ending at k >= {a['k_limit']:.4f}: "
          + (a.get("max_days_note", "") if m is None else f"{m:.0f} d"))
    for row in a["by_length"]:
        print(f"  {row['days']:5.0f} d: EOC k {row['k_eoc']:.5f}  swing {row['swing_pcm']:5.0f} pcm  "
              f"needs BOC k {row['k_boc_needed']:.4f}  "
              f"{'EOC ok' if row['eoc_ok'] else 'EOC LOW'}  "
              f"bank {'?' if row['bank_can_hold'] is None else ('can hold' if row['bank_can_hold'] else 'CANNOT hold')}  "
              f"stuck rod {'?' if row.get('stuck_rod_ok') is None else ('ok' if row['stuck_rod_ok'] else 'FAILS')}  "
              f"{'<= k_max' if row['within_k_max'] else '> k_max ' + str(res['k_max'])}")


def summarize(root: Path = RUNS) -> None:
    import pandas as pd
    rows, curves = [], {}
    for p in sorted(root.glob(f"{PREFIX}*/check.json")):
        res = json.loads(p.read_text())
        if "analysis" not in res:
            continue
        a = res["analysis"]
        curves[p.parent.name.removeprefix(PREFIX)] = res["k_t"]
        for row in a["by_length"]:
            rows.append(dict(check=p.parent.name.removeprefix(PREFIX), loadout=Path(res["loadout"]).stem, backend=res["backend"],
                             profile=res["profile"], cycle_length_days=res["cycle_length_days"],
                             k_boc_out=a["k_boc_out"], bank_worth_pcm=a.get("bank_worth_pcm"),
                             k_hold_max=a.get("k_hold_max"), max_days_at_limit=a.get("max_days_at_limit"),
                             stuck_rod_margin_pcm=a.get("stuck_rod_margin_pcm"),
                             k_stuck_rod_max=a.get("k_stuck_rod_max"),
                             stuck_rod_margin_eol_pcm=a.get("stuck_rod_margin_eol_pcm"),
                             k_stuck_rod_max_eol=a.get("k_stuck_rod_max_eol"),
                             **row))
    if not rows:
        print("no finished checks under", root)
        return
    df = pd.DataFrame(rows)
    out = root / "loading_check_summary"
    out.mkdir(exist_ok=True)
    df.to_csv(out / "summary.csv", index=False)
    t = df.round(4).astype(str)       # markdown by hand: the image has no `tabulate`
    (out / "summary.md").write_text("\n".join(["| " + " | ".join(t.columns) + " |",
                                               "|" + "---|" * len(t.columns)]
                                              + ["| " + " | ".join(r) + " |" for r in t.to_numpy()]) + "\n")
    print(df.round(4).to_string(index=False))
    _plot(curves, out / "summary.png")
    print("->", out / "summary.csv", out / "summary.png")


def _plot(curves: dict, png: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    pal = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
    fig, ax = plt.subplots(figsize=(10, 5.5))
    for (name, c), col in zip(curves.items(), pal):
        d, k, s = np.array(c["days"]), np.array(c["k"]), np.array(c["k_sd"])
        ax.errorbar(d, k, yerr=s, fmt="o-", ms=3, lw=1.6, color=col, capsize=2,
                    label=name.replace("__gpu", "").replace("__cpu", ""))
    ax.axhline(1.0, color="#6b6b6b", lw=0.8)
    ax.set_xlabel("days into the startup cycle (control bank fully withdrawn)")
    ax.set_ylabel("k-eff")
    ax.set_title("Startup cores: k-eff through cycle 0 with the bank out")
    ax.grid(alpha=0.3)
    ax.legend(frameon=False, fontsize=8, loc="upper left", bbox_to_anchor=(1.0, 1.0))
    fig.tight_layout()
    fig.savefig(png, dpi=130)


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="check one loadout's startup core")
    r.add_argument("loadout")
    r.add_argument("--backend", choices=("gpu", "cpu"), default="gpu",
                   help="depletion and bank-worth transports on the GPU worker (default) or this container")
    r.add_argument("--profile", choices=RUN_PROFILES,
                   help="depletion statistics (default: gpu_burnup on gpu, cycle on cpu)")
    r.add_argument("--days", type=float, help="design cycle length (default: the loadout's cycle_length_days)")
    r.add_argument("--lengths", default="", help="extra cycle lengths in days, comma-separated")
    r.add_argument("--margin-pcm", type=float, default=200.0,
                   help="EOC k must stay >= 1 + margin (default 200 pcm, ~2 sigma of a burnup-profile k)")
    r.add_argument("--pins", action="store_true", help="pin-level fuel (default smeared; pins read higher)")
    r.add_argument("--out", type=Path, help="default runs/loading_check__<loadout>__<backend> (must sit directly under runs/)")
    sub.add_parser("summarize", help="table + figure of every finished check")
    opts = ap.parse_args()
    if opts.cmd == "run":
        run(opts.loadout, opts.backend, opts.profile,
            [float(x) for x in opts.lengths.split(",") if x.strip()], opts.margin_pcm, opts.pins, opts.out,
            opts.days)
    else:
        summarize()


if __name__ == "__main__":
    main()
