"""T1.2: bank-out EOC k and the every-cycle verdict (fuel_cycle/eoc_margin.py)."""
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from fuel_cycle.eoc_margin import judge, make_doc, todo

ROOT = Path(__file__).resolve().parents[1]


def rec(c, k, ins, sd=0.0003):
    return dict(cycle=c, eoec_keff=k, eoec_keff_unc=sd, rod_insertion=[0.4, ins] if ins is not None else [])


STEPS = [dict(k=1.0010), dict(k=0.9990)]


def test_doc_adds_only_the_search_difference():
    d = make_doc(3, 0.9957, 0.0003, 0.05, (1.0100, 0.0004), (1.0060, 0.0004))
    assert d["k_bank_out"] == pytest.approx(0.9997)
    assert d["k_bank_out_sd"] == pytest.approx(math.sqrt(0.0003 ** 2 + 2 * 0.0004 ** 2))
    assert d["bank_left_pcm"] == pytest.approx(400)
    out = make_doc(3, 0.98, 0.0003, 0.0)
    assert (out["k_bank_out"], out["k_bank_out_sd"]) == (0.98, 0.0003)


def test_sagging_k_passes_with_bank_to_spare():
    docs = {0: make_doc(0, 0.997, 0.0003, 0.3, (1.02, 0.0003), (1.0, 0.0003))}
    assert judge([rec(0, 0.997, 0.3)], docs, {0: STEPS}, 1.0)[0] == "pass"


def test_every_cycle_counts_and_missing_is_pending():
    good = {c: dict(k_bank_out=1.01, k_bank_out_sd=0.0003) for c in range(1, 6)}
    recs = [rec(0, 0.98, 0.0)] + [rec(c, 0.997, 0.3) for c in range(1, 6)]
    st, why = judge(recs, good, {}, 1.0)
    assert st == "fail" and "cycle(s) 0" in why          # an early cycle never drops out
    st, why = judge(recs[1:3], {1: good[1]}, {}, 1.0)
    assert st == "pending" and "cycle(s) 2" in why
    assert judge([], {}, {}, 1.0)[0] == "pending"


def test_margin_is_at_two_sigma_and_steps_must_be_critical():
    doc = lambda k: {0: dict(k_bank_out=k, k_bank_out_sd=0.0005)}
    r = [rec(0, 0.997, 0.3)]
    assert judge(r, doc(1.0029), {}, 1.0)[0] == "fail"
    assert judge(r, doc(1.0031), {}, 1.0)[0] == "pass"
    assert judge(r, doc(1.0100), {0: [dict(k=0.9975)]}, 1.0)[0] == "fail"
    assert judge([rec(0, 1.01, None)], {}, {0: [dict(k=0.9)]}, None)[0] == "pass"   # no rod programme: (b) only


def test_todo_skips_done_cycles(tmp_path):
    (tmp_path / "cycle_state.json").write_text(json.dumps({"cycle_records": [rec(0, 1, 0.1), rec(1, 1, 0.1), rec(2, 1, None)]}))
    for c in range(3):
        (tmp_path / f"cycle_{c:03d}").mkdir()
    (tmp_path / "cycle_000" / "eoc_margin.json").write_text("{}")
    assert [r["cycle"] for r in todo(tmp_path)] == [1]


def test_import_is_stdlib_only():
    """The dashboard runs on the host's Python, without openmc or numpy."""
    code = "import sys, fuel_cycle.eoc_margin; sys.exit(bool({'openmc', 'numpy'} & set(sys.modules)))"
    assert subprocess.run([sys.executable, "-c", code], cwd=ROOT).returncode == 0


def test_runner_check_uses_two_transports_and_restores_the_profile(tmp_path, monkeypatch):
    from core_maps.loader import load_core
    from fuel_cycle.batch_manager import BatchConfig
    from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
    from fuel_cycle.state import CycleState
    loadout = "core_loadouts/prism_breakeven_k103_rods.json"
    r = CycleRunner(loadout, str(tmp_path), CycleRunnerConfig(
        cycle_length_days=40.0, rod_program=True, profile="smoke", batch=BatchConfig.prism_breeder()))
    r._load_loadout()
    state = CycleState.initialize(load_core(loadout)[0], "t", fuel_types=r._fuel_types)
    by_name = {m.name: m for z in r._build_per_assembly_mats(state.in_core, 0).values() for m in z}
    seen = []

    def fake(in_core, mats, rods, workdir):
        seen.append((rods["u_absorber_control"].insertion, r.cfg.gpu_search_profile))
        return (1.004 if seen[-1][0] == 0.0 else 1.001), 0.0003, False

    monkeypatch.setattr(r, "_search_keff", fake)
    doc = r._eoc_margin_check(0, state.in_core, by_name, 0.998, 0.0003, 0.1, tmp_path)
    assert seen == [(0.1, "gpu_burnup"), (0.0, "gpu_burnup")] and r.cfg.gpu_search_profile == "gpu_search"
    assert doc["k_bank_out"] == pytest.approx(1.001)
    r._eoc_margin_check(0, state.in_core, by_name, 0.998, 0.0003, 0.1, tmp_path)    # resume: reused
    assert len(seen) == 2
