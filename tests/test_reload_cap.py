"""Reload search pinned at the loading cap: accepted with end_on_k, a halt otherwise (no transport)."""
import json

import pytest

from core_maps.loader import load_core
from fuel_cycle.batch_manager import BatchConfig, BatchManager
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
from fuel_cycle.state import CycleState

LOADOUT = "core_loadouts/prism_c2_e4_haleu_eg24.json"


def _runner(tmp_path, monkeypatch, k_cap, **kw):
    cfg = CycleRunnerConfig(cycle_length_days=40.0, reload_mode="haleu_to_tru", batch=BatchConfig.prism_breeder(),
                            k_target=1.05, k_max=1.06, rod_program=True, **kw)
    r = CycleRunner(LOADOUT, str(tmp_path), cfg)
    r._load_loadout()
    positions, _ = load_core(LOADOUT)
    state = CycleState.initialize(positions, "t", fuel_types=r._fuel_types)
    BatchManager(cfg.batch).stagger_initial_core(state)
    r.batch_mgr.step(state, 0)
    (tmp_path / "cycle_000").mkdir(exist_ok=True)
    hi = r._scale_bounds()[1]
    scale = {}
    real = r._reload
    monkeypatch.setattr(r, "_reload", lambda st, c, x, dry_run=False: (scale.update(x=x), real(st, c, x, dry_run=dry_run))[1])
    monkeypatch.setattr(r, "_transport_keff", lambda *a, **k: (k_cap - 0.3 * (hi - scale["x"]), 0.0003))
    monkeypatch.setattr(r, "_search_bias", lambda s: 0.0)
    r._last_search_warm, r._last_search_backend = 0, "cpu"
    return r, state, hi


def test_cap_accepted_when_cycles_end_on_k(tmp_path, monkeypatch):
    r, state, hi = _runner(tmp_path, monkeypatch, 1.03, end_on_k=True)
    x, k = r._search_reload(state, 0)
    assert x == pytest.approx(hi) and k == pytest.approx(1.03)
    assert json.loads((tmp_path / "cycle_000" / "reload_search.json").read_text())["capped"] is True


def test_cap_halts_without_end_on_k(tmp_path, monkeypatch):
    r, state, _ = _runner(tmp_path, monkeypatch, 1.03)
    with pytest.raises(RuntimeError, match="did not converge"):
        r._search_reload(state, 0)


def test_cap_halts_when_core_cannot_run(tmp_path, monkeypatch):
    r, state, _ = _runner(tmp_path, monkeypatch, 1.0015, end_on_k=True)
    with pytest.raises(RuntimeError, match="did not converge"):
        r._search_reload(state, 0)


def test_normal_convergence_is_not_capped(tmp_path, monkeypatch):
    r, state, hi = _runner(tmp_path, monkeypatch, 1.10, end_on_k=True)
    x, k = r._search_reload(state, 0)
    assert x < hi and k == pytest.approx(1.05, abs=2e-3)
    assert json.loads((tmp_path / "cycle_000" / "reload_search.json").read_text())["capped"] is False
