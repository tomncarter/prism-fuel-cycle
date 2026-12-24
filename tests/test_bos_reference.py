"""gpu_first_active: the search-model solve paired with a cycle's first depletion solve (_bos_reference)."""
from types import SimpleNamespace

import pytest

from build_prism_core import RUN_PROFILES
from core_maps.loader import load_core
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig, warm_settings
from fuel_cycle.state import CycleState

LOADOUT = "core_loadouts/prism_unf_recycle_k103_rods.json"


def _runner(tmp_path, **kw):
    r = CycleRunner(LOADOUT, str(tmp_path), CycleRunnerConfig(
        cycle_length_days=40.0, rod_program=True, pin_level=True, search_backend="gpu", depletion_backend="gpu",
        reaction_rate_mode="flux", profile="smoke", **kw))
    r._load_loadout()
    return r, CycleState.initialize(load_core(LOADOUT)[0], "t", fuel_types=r._fuel_types)


def test_off_by_default(tmp_path):
    assert not _runner(tmp_path)[0]._reference_wanted


def test_runs_once_before_the_first_solve_at_the_chosen_position(tmp_path, monkeypatch):
    r, state = _runner(tmp_path, gpu_first_active=65)
    mats = r._build_per_assembly_mats(state.in_core, 0)
    seen = []

    def fake(in_core, m, rods, workdir):
        s = warm_settings(RUN_PROFILES[r.cfg.gpu_search_profile], "source.h5", 4)
        seen.append((rods["u_absorber_control"].insertion, r._search_kind, s["particles"], s["inactive"], s["batches"]))
        return 1.0012, 0.00015, True

    class Stop(Exception):
        pass

    def operator(*a):
        assert seen, "depletion started before the reference solve"
        raise Stop

    monkeypatch.setattr(r, "_search_keff", fake)
    monkeypatch.setattr(r, "_rod_search", lambda *a: {"insertion": 0.3, "k_search": 1.0, "status": "converged"})
    monkeypatch.setattr(r, "_operator", operator)
    r._cycle_dir(0)
    with pytest.raises(Stop):
        r._deplete_with_rods(state, 0, mats)
    assert seen == [(0.3, "bos_reference", 500_000, 4, 69)]
    assert r.cfg.gpu_search_profile == "gpu_search"


def test_bias_uses_the_recorded_pair(tmp_path):
    r, _ = _runner(tmp_path)
    rec = SimpleNamespace(boec_keff=0.9950, boec_search_keff=1.0012, predicted_boec_keff=None, search_model="smeared")
    assert r._search_bias(SimpleNamespace(cycle_records=[rec])) == pytest.approx(-0.0062)
