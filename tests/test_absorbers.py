"""Pinned absorber assemblies and their translation."""
import pytest

from build_prism_core import build_model
from core_maps.loader import load_core
from geometry.absorbers import (
    ABSORBER_DESIGNS, AbsorberDesign, RodSpec, absorber_universe, resolve_absorber, rods_from_types,
)
from geometry.params import AssemblyGeom
from geometry.universe_factory import UniverseFactory
from materials.tier1_homog import make_b4c, make_materials_from_loadout

LOADOUT = "core_loadouts/prism_breakeven_k103_rods.json"
G = AssemblyGeom()


def test_designs_fit_and_differ():
    ctl, uss = ABSORBER_DESIGNS["control_37"], ABSORBER_DESIGNS["shutdown_19"]
    assert ctl.pin_od_cm < uss.pin_od_cm
    assert 0.3 < ctl.b4c_area_frac() < uss.b4c_area_frac() < 0.6
    na, steel = uss.plenum_fractions()
    assert 0 < na < 1 and 0 < steel < 1 and na + steel < 1
    with pytest.raises(ValueError, match="inner duct"):
        AbsorberDesign(pins=19, pin_od_cm=3.3).pin_lattice()


def test_resolve_overrides():
    d = resolve_absorber({"design": "control_37", "b10_atom_frac": 0.9})
    assert d.pins == 37 and d.b10_atom_frac == 0.9
    assert resolve_absorber({"pins": 61, "pin_od_cm": 1.4}).pins == 61
    with pytest.raises(ValueError):
        rods_from_types({"c": {"absorber": "control_37", "insertion": 1.5}})


def test_b4c_density():
    assert make_b4c("n", 0.199, 0.92).density == pytest.approx(2.52 * 0.92)
    assert make_b4c("e", 0.9).density < 2.52   # B-10 is lighter


def test_loader_maps_absorber_universe():
    positions, _ = load_core(LOADOUT)
    univs = {p.universe for p in positions if p.type in ("control", "ultimate_shutdown")}
    assert univs == {absorber_universe("control"), absorber_universe("ultimate_shutdown")}


@pytest.mark.parametrize("insertion", [0.0, 0.5, 1.0])
def test_translation_places_absorber(insertion):
    _, mats = make_materials_from_loadout({})
    H = 100.0
    rod = RodSpec(ABSORBER_DESIGNS["shutdown_19"], insertion)
    u = UniverseFactory(G, mats).build_all(rods={"u_absorber_x": rod}, active_height_cm=H)["u_absorber_x"]
    tip = rod.tip_z(H)
    assert tip == pytest.approx(H / 2 - insertion * H)
    fill = lambda z: getattr(u.find((0.0, 0.0, z))[-1].fill, "name", None)   # centre pin axis
    assert fill(tip + 1.0) == "b4c_x"
    assert fill(tip - 1.0) == "sodium"                  # follower
    assert fill(tip + H + 1.0) == "rod_plenum_x"
    # the inner duct wall and clearance surround it at every height
    x_wall = (ABSORBER_DESIGNS["shutdown_19"].inner_duct_outer_f2f(G) / 2) - 0.1
    assert u.find((0.0, x_wall, tip + 1.0))[-1].fill.name == "ht9"


def test_model_builds_with_rods():
    model = build_model(LOADOUT, "smoke")
    names = {m.name for m in model.materials}
    assert {"b4c_control", "b4c_ultimate_shutdown", "rod_plenum_control"} <= names
    moving = [c for c in model.geometry.get_all_cells().values() if c.name.endswith("_moving_part")]
    assert len(moving) == 2 and all(c.translation is not None for c in moving)


def test_stuck_rod_check_holds_one_rod_out(tmp_path, monkeypatch):
    """T3.6: one search per 120-degree group of control slots with that rod withdrawn (its own
    universe) and the rest of the bank in; the worst case sets the margin."""
    import json
    from fuel_cycle.batch_manager import BatchConfig
    from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
    from fuel_cycle.state import CycleState

    cfg = CycleRunnerConfig(cycle_length_days=40.0, rod_program=True, profile="smoke",
                            search_profile="smoke", batch=BatchConfig.prism_breeder())
    r = CycleRunner(LOADOUT, str(tmp_path), cfg)
    r._load_loadout()
    positions, _ = load_core(LOADOUT)
    state = CycleState.initialize(positions, "t", fuel_types=r._fuel_types)
    mats = r._build_per_assembly_mats(state.in_core, 0)
    seen = []

    def fake(in_core, mats_, rods, workdir):
        pos = r._positions_for(in_core)
        stuck = [p for p in pos if p.universe == "u_absorber_control_stuck"]
        ins = {u: spec.insertion for u, spec in rods.items()}
        assert ins["u_absorber_control"] == 1.0
        if stuck:
            assert len(stuck) == 1 and ins["u_absorber_control_stuck"] == 0.0
            model = r._model(in_core, mats_, "smoke", rods)          # the builder takes it
            assert any(c.name and "control_stuck" in c.name for c in model.geometry.get_all_cells().values())
        seen.append((stuck[0].q, stuck[0].r) if stuck else None)
        k = {None: 0.95, (-3, 0): 0.985, (-6, 3): 0.97, (-3, -3): 0.975}[seen[-1]]
        return k, 0.0005, False

    monkeypatch.setattr(r, "_search_keff", fake)
    doc = r._stuck_rod_check(state, 0, mats)
    assert seen[0] is None and len(seen) == 4 and r._stuck_slot is None
    assert doc["worst_slot"] == "-3,0" and abs(doc["k_stuck"] - 0.985) < 1e-12
    assert abs(doc["margin_pcm"] - 0.015 / 0.985 * 1e5) < 1e-6
    assert doc["pass"]                                 # 1523 - 2 x 52 >= 1000
    assert json.loads((tmp_path / "cycle_000" / "stuck_rod.json").read_text())["worst_slot"] == "-3,0"
