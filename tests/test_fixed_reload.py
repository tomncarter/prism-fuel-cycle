"""Fixed-content reloads and the driver batch count (no transport)."""
import json

import pytest

from core_maps.loader import load_core
from fuel_cycle.batch_manager import BatchConfig, BatchManager
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
from fuel_cycle.nfrc import atomic_mass
from fuel_cycle.shuffle import symmetric_stagger
from fuel_cycle.state import CycleState

UNF = "core_loadouts/prism_unf_recycle_triplett_hm.json"
TRU = ("Np", "Pu", "Am", "Cm")


def _runner(tmp_path, loadout, driver_cycles):
    cfg = CycleRunnerConfig(cycle_length_days=40.0, fixed_reload=True, k_target=1.5, k_max=0.5,
                            batch=BatchConfig.prism_breeder(driver_cycles=driver_cycles))
    r = CycleRunner(loadout, str(tmp_path), cfg)
    r._load_loadout()
    positions, _ = load_core(loadout)
    state = CycleState.initialize(positions, "t", fuel_types=r._fuel_types)
    BatchManager(cfg.batch).stagger_initial_core(state)
    r.batch_mgr.step(state, 0)
    return r, state


def test_default_is_three_batches():
    b = BatchConfig.prism_breeder()
    assert [b.for_type(t).max_cycles_in_core for t in ("inner_fuel", "outer_fuel", "radial_blanket")] == [3, 3, 4]


@pytest.mark.parametrize("n", [3, 4])
def test_batch_count_sets_discharge(tmp_path, n):
    _, state = _runner(tmp_path, UNF, n)
    assert len(state.cooling_queue) == 192 // n


def test_four_batches_balance_with_symmetry(tmp_path):
    r, state = _runner(tmp_path, UNF, 4)
    positions, _ = load_core(UNF)
    s = CycleState.initialize(positions, "t", fuel_types=r._fuel_types)
    symmetric_stagger(s.in_core, r._slot_qr, lambda t: r.cfg.batch.for_type(t).max_cycles_in_core)
    ages = [e.cycles_in_core for e in s.in_core.values()]
    assert [ages.count(a) for a in range(4)] == [48] * 4


def test_fixed_reload_keeps_content_and_ignores_k_limits(tmp_path, monkeypatch):
    r, state = _runner(tmp_path, UNF, 4)
    (tmp_path / "cycle_000").mkdir(exist_ok=True)
    seen = []

    def fake(in_core, cycle, workdir, rods=None):
        seen.append(in_core)
        r._last_search_warm, r._last_search_backend = False, "fake"
        return 1.0123, 0.0004
    monkeypatch.setattr(r, "_transport_keff", fake)
    monkeypatch.setattr(r, "_search_bias", lambda s: 0.0)
    scale, k = r._search_reload(state, 0)
    assert (scale, k, len(seen)) == (1.0, 1.0123, 1)            # one transport, no k_target / k_max
    assert json.loads((tmp_path / "cycle_000" / "reload_search.json").read_text())["fixed"] is True

    state.tru_stock_g = {"Pu239": 5.0e4, "Pu240": 5.0e4}       # recovered TRU first, external for the rest
    fresh, tot = r._reload(state, 0, scale)
    assert 0.0 < tot["external"] < tot["tru"]
    # Table II, by weight of heavy metal: 18.9 % inner, 22.7 % outer (atom fraction is what stays fixed)
    for e in fresh:
        g = {n: f * atomic_mass(n) for n, f in e.fresh_hm_vec.items()}
        w = sum(x for n, x in g.items() if n.startswith(TRU)) / sum(g.values())
        assert w == pytest.approx({"inner_fuel": 0.189, "outer_fuel": 0.227}[e.assembly_type], abs=5e-4)
