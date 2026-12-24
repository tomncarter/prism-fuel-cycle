# fuel_cycle/eoc_margin.py
"""
T1.2 (2026-12-23): the design cycle length is achievable with control margin.  For every cycle:

  (a) critical on the bank: at the start of each depletion step, the depletion model's k at the
      searched bank position is within +-200 pcm of the rod target (rod-programme runs only);
  (b) bank to spare: end-of-cycle k with the bank fully withdrawn, minus 2 sigma, is at least
      1 + eoc_margin_pcm (default 200 pcm, as fuel_cycle.loading_check).

The recorded EOEC k alone can't show (b): the bank is set at the start of a step and held, so k sags
below 1 by the end of the last step although the bank could still come out.  With the bank
at insertion x at EOC,

    k_out = eoec_k (depletion model) + [k(bank out) - k(bank at x)] (search model)

The search model only supplies the difference, so its offset from the pin model cancels (that
offset drifts by 100-300 pcm within a cycle, so the BOC pin/smeared bias would be wrong at EOC).
A bank already out needs no transport.  Results: cycle_NNN/eoc_margin.json, written by
cycle_runner at each EOC, or for older cycles by

    ./run_openmc.sh python -m fuel_cycle.eoc_margin backfill runs/<run> [runs/<run> ...] [--dry-run]

backfill only adds that file to a run; its transports work in runs/eoc_margin_backfill, so it is
safe beside a live run.  Top-level imports stay stdlib-only: status_dashboard.py uses judge().
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Optional

STEP_TOL_PCM = 200.0
MARGIN_PCM = 200.0
FILE = "eoc_margin.json"
WORK = Path("runs/eoc_margin_backfill")    # flat under runs/: gpuq.py scans runs/*/gpu_spool/


def make_doc(cycle: int, eoec_k: float, eoec_sd: float, insertion: float,
             k_out: Optional[tuple] = None, k_at: Optional[tuple] = None, **extra) -> dict:
    """eoc_margin.json: k_out/k_at are the search model's (k, sigma) with the bank out / at insertion."""
    if insertion <= 0.0:
        k, sd, method = eoec_k, eoec_sd, "bank already out"
    else:
        k = eoec_k + k_out[0] - k_at[0]
        sd = math.sqrt(eoec_sd ** 2 + k_out[1] ** 2 + k_at[1] ** 2)
        method = "search-model difference"
    doc = dict(cycle=cycle, k_bank_out=k, k_bank_out_sd=sd, method=method, insertion=insertion,
               eoec_keff=eoec_k, eoec_keff_sd=eoec_sd, **extra)
    if insertion > 0.0:
        doc.update(k_search_out=list(k_out), k_search_at_insertion=list(k_at),
                   bank_left_pcm=(k_out[0] - k_at[0]) * 1e5)
    return doc


def bank_out_k(rec: dict, doc: Optional[dict]) -> Optional[tuple[float, float]]:
    """(k, sigma) at EOC with the bank out; None when it still has to be calculated."""
    if doc:
        return doc["k_bank_out"], doc["k_bank_out_sd"]
    ins = rec.get("rod_insertion") or []
    if ins and ins[-1] > 0.0:
        return None
    return rec["eoec_keff"], rec["eoec_keff_unc"]


def judge(records: list[dict], docs: dict, steps: dict, rod_k_target: Optional[float] = None,
          margin_pcm: float = MARGIN_PCM) -> tuple[str, str]:
    """
    T1.2 over every finished cycle: (pass|fail|pending, detail).  docs: cycle -> eoc_margin.json;
    steps: cycle -> rod_program.json steps; rod_k_target None = no rod programme, (b) only.
    """
    if not records:
        return "pending", "no cycle yet"
    limit = 1.0 + margin_pcm / 1e5
    known, missing, bad_a, devs = [], [], [], []
    for r in records:
        c = r["cycle"]
        kk = bank_out_k(r, docs.get(c))
        if kk is None:
            missing.append(c)
        else:
            known.append((kk[0] - 2.0 * kk[1], c, *kk))
        if rod_k_target is not None:
            d = [(s["k"] - rod_k_target) * 1e5 for s in steps.get(c, []) if s.get("k") is not None]
            if d:
                w = max(d, key=abs)
                devs.append((abs(w), c, w))
                if abs(w) > STEP_TOL_PCM:
                    bad_a.append(c)
    bad_b = [c for low, c, *_ in known if low < limit]
    lst = lambda cs: ", ".join(map(str, cs))
    out = []
    if known:
        _, c, k, sd = min(known)
        out.append(f"(b) lowest bank-out EOC k {k:.5f} ± {sd:.5f}, cycle {c} (need {limit:.3f} at 2σ)"
                   + (f"; short in cycle(s) {lst(bad_b)}" if bad_b else ""))
    if missing:
        out.append(f"(b) not calculated for cycle(s) {lst(missing)} (fuel_cycle.eoc_margin backfill)")
    if devs:
        _, c, w = max(devs)
        out.append(f"(a) worst step {w:+.0f} pcm from the rod target, cycle {c} (allowed ±{STEP_TOL_PCM:.0f})"
                   + (f"; outside in cycle(s) {lst(bad_a)}" if bad_a else ""))
    status = "fail" if bad_a or bad_b else "pending" if missing else "pass"
    return status, "; ".join(out)


def _read(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def judge_run(run: Path, records: list[dict], cfg: dict) -> tuple[str, str]:
    """judge() for a run directory; cfg = its run_config.json."""
    dirs = {r["cycle"]: Path(run) / f"cycle_{r['cycle']:03d}" for r in records}
    return judge(records,
                 {c: _read(d / FILE) for c, d in dirs.items()},
                 {c: (_read(d / "rod_program.json") or {}).get("steps", []) for c, d in dirs.items()},
                 (cfg.get("rod_program") or {}).get("k_target"),
                 float(cfg.get("eoc_margin_pcm") or MARGIN_PCM))


def write_doc(cycle_dir: Path, doc: dict) -> None:
    """Atomic, so a reader never sees half a file."""
    tmp = Path(cycle_dir) / (FILE + ".tmp")
    tmp.write_text(json.dumps(doc, indent=1))
    os.replace(tmp, Path(cycle_dir) / FILE)


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------

def todo(run: Path) -> list[dict]:
    """Finished rod-programme cycles of a run without an eoc_margin.json."""
    recs = (_read(run / "cycle_state.json") or {}).get("cycle_records", [])
    return [r for r in recs if r.get("rod_insertion")
            and not (run / f"cycle_{r['cycle']:03d}" / FILE).exists()]


def backfill(run: Path, dry_run: bool = False) -> None:
    cfg = _read(run / "run_config.json")
    if not cfg or not cfg.get("rod_program"):
        print(f"{run}: no rod programme, nothing to do")
        return
    runner = None
    for rec in todo(run):
        c, ins = rec["cycle"], rec["rod_insertion"][-1]
        cycle_dir = run / f"cycle_{c:03d}"
        print(f"{run.name} cycle {c}: bank at {ins:.3f} at EOC"
              + ("" if ins > 0.0 else ", already out"), flush=True)
        if dry_run:
            continue
        if ins <= 0.0:
            write_doc(cycle_dir, make_doc(c, rec["eoec_keff"], rec["eoec_keff_unc"], ins))
            continue
        import openmc.deplete
        from fuel_cycle.cycle_runner import MATERIAL_RE
        from fuel_cycle.state import InCoreEntry
        if runner is None:
            runner = _runner(cfg)
        pos = _read(cycle_dir / "positions.json")
        in_core = {mid: InCoreEntry(material_id=mid, q=p["q"], r=p["r"],
                                    assembly_type=MATERIAL_RE.match(mid)["type"],
                                    cycle_loaded=int(mid.rsplit("_c", 1)[1]), position_id=p["slot"])
                   for mid, p in pos.items()}
        results = openmc.deplete.Results(str(cycle_dir / "depletion_results.h5"))
        mats = runner._export(str(cycle_dir), results, -1)
        runner._eoc_margin_check(c, in_core, mats, rec["eoec_keff"], rec["eoec_keff_unc"], ins, cycle_dir)


def _runner(cfg: dict):
    """A CycleRunner with the run's model and search settings that works in WORK, never in the run."""
    from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
    WORK.mkdir(parents=True, exist_ok=True)
    r = CycleRunner(cfg["loadout"], str(WORK), CycleRunnerConfig(
        cycle_length_days=cfg["cycle_length_days"], pin_level=cfg["pin_level"],
        axial_zones=cfg["axial_zones"], search_model=cfg["search_model"],
        search_backend=cfg["search_backend"], search_profile=cfg["search_profile"],
        gpu_strict=cfg.get("gpu_strict", False), rod_program=True,
        rod_bank=tuple(cfg["rod_program"]["bank"]), rod_k_target=cfg["rod_program"]["k_target"]))
    r._load_loadout()
    return r


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="T1.2 bank-out EOC k (module docstring)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill", help="add eoc_margin.json to finished cycles that lack it")
    b.add_argument("runs", nargs="+", type=Path)
    b.add_argument("--dry-run", action="store_true")
    o = ap.parse_args()
    for run in o.runs:
        backfill(run, o.dry_run)


if __name__ == "__main__":
    main()
