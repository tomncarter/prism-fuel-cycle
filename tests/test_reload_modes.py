"""Enriched-U fabrication and the HALEU reload modes (no transport)."""
import pytest

from core_maps.loader import load_core
from fuel_cycle.batch_manager import BatchConfig, BatchManager
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
from fuel_cycle.nfrc import atomic_mass, fabricate
from fuel_cycle.state import CycleState
from materials.tier1_homog import U_VECTORS

DU = {"U235": 0.002, "U238": 0.998}
HALEU = U_VECTORS["haleu"]


def _mol(comp):
    return sum(g / atomic_mass(n) for n, g in comp.items())


def test_enriched_u_fraction_of_u_matrix():
    u_stock = {"U238": atomic_mass("U238") * 100.0}
    fab = fabricate(10, 100.0, 0.10, {}, u_stock, DU, {}, recycle_u=True,
                    enriched_u_vec=HALEU, enriched_u_frac=0.5)
    # 900 mol of U: half HALEU, then 100 mol recovered U, the rest DU
    assert _mol(fab.from_enriched_u) == pytest.approx(450.0)
    assert _mol(fab.from_u_stock) == pytest.approx(100.0)
    assert _mol(fab.from_makeup_u) == pytest.approx(350.0)
    assert fab.from_external == {}            # empty external vector: no phantom TRU
    assert fab.total_g == pytest.approx(sum(_mol({n: g}) * atomic_mass(n)
                                            for part in (fab.from_enriched_u, fab.from_u_stock,
                                                         fab.from_makeup_u) for n, g in part.items()))


def _runner(tmp_path, loadout, mode):
    cfg = CycleRunnerConfig(cycle_length_days=40.0, reload_mode=mode, batch=BatchConfig.prism_breeder())
    r = CycleRunner(loadout, str(tmp_path), cfg)
    r._load_loadout()
    positions, _ = load_core(loadout)
    state = CycleState.initialize(positions, "t", fuel_types=r._fuel_types)
    BatchManager(cfg.batch).stagger_initial_core(state)
    r.batch_mgr.step(state, 0)                 # one batch leaves -> vacant slots
    return r, state


HALEU_LOADOUT = "core_loadouts/prism_haleu_once_k103.json"


def test_startup_haleu_fraction(tmp_path):
    r, _ = _runner(tmp_path, HALEU_LOADOUT, "haleu_once_through")
    assert r._startup_enriched_frac("inner_fuel") == pytest.approx(0.7932, abs=2e-3)


def test_once_through_reload_reproduces_startup(tmp_path):
    r, state = _runner(tmp_path, HALEU_LOADOUT, "haleu_once_through")
    fresh, tot = r._reload(state, 0, scale=1.0, dry_run=True)
    assert fresh and tot["tru"] == 0.0 and tot["enriched_u"] > 0.0
    drv = next(e for e in fresh if e.assembly_type == "inner_fuel")
    ref = {n: f for n, f in r._ref_mats["inner_fuel"].get_nuclide_atom_densities().items()}
    u = lambda v: v["U235"] / sum(f for n, f in v.items() if n.startswith("U"))
    assert u(drv.fresh_hm_vec) == pytest.approx(u(ref), rel=2e-3)


def test_haleu_to_tru_knob(tmp_path):
    r, state = _runner(tmp_path, "core_loadouts/prism_haleu_eg24_k103.json", "haleu_to_tru")
    state.tru_stock_g = {"Pu239": 3.0e5, "Pu240": 1.0e5}
    _, all_tru = r._reload(state, 0, scale=1.0, dry_run=True)       # all TRU, no HALEU
    _, half_tru = r._reload(state, 0, scale=0.5, dry_run=True)
    _, plus = r._reload(state, 0, scale=1.5, dry_run=True)          # all TRU + HALEU
    assert all_tru["enriched_u"] == 0.0
    assert all_tru["tru"] == pytest.approx(4.0e5, rel=1e-6)
    assert half_tru["tru"] == pytest.approx(2.0e5, rel=1e-6)
    assert plus["tru"] == pytest.approx(4.0e5, rel=1e-6) and plus["enriched_u"] > 0.0
    assert state.tru_stock_g == {"Pu239": 3.0e5, "Pu240": 1.0e5}   # dry run leaves the stock alone
    lo, hi = r._scale_bounds()
    assert lo > 0.0 and hi == pytest.approx(1.0 + 1.0 / r._startup_enriched_frac("inner_fuel"))
