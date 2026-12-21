"""Loading-pattern planner (fuel_cycle/shuffle.py): symmetry, conservation, ordering."""
import pytest

from core_maps.loader import load_core, rotate60
from fuel_cycle.shuffle import (
    STRATEGIES, apply_plan, plan_shuffle, symmetric_stagger, symmetry_groups,
)
from fuel_cycle.state import InCoreEntry
from geometry.hexmap import hex_distance

LOADOUT = "core_loadouts/prism_unf_recycle_k103.json"
DRIVERS = ("inner_fuel", "outer_fuel")


def _core(n_batches=3):
    positions, _ = load_core(LOADOUT)
    fuel = [p for p in positions if p.type in DRIVERS]
    slot_qr = {p.material_id: (p.q, p.r) for p in fuel}
    slot_type = {p.material_id: p.type for p in fuel}
    in_core = {f"{p.material_id}_c000": InCoreEntry(f"{p.material_id}_c000", p.q, p.r, p.type, 0,
                                                    position_id=p.material_id) for p in fuel}
    symmetric_stagger(in_core, slot_qr, lambda t: n_batches)
    # discharge the oldest batch; give the others a burnup that falls with ring and age
    for mid in [m for m, e in in_core.items() if e.cycles_in_core == n_batches - 1]:
        del in_core[mid]
    for e in in_core.values():
        e.cycles_in_core += 1
        e.fima = 0.04 * e.cycles_in_core + 0.002 * (10 - hex_distance((e.q, e.r)))
    power = {s: 1.5 - 0.1 * hex_distance(qr) for s, qr in slot_qr.items()}
    return in_core, slot_qr, slot_type, power


def test_groups_are_rotations():
    _, slot_qr, slot_type, _ = _core()
    for t in DRIVERS:
        t_slots = {s: q for s, q in slot_qr.items() if slot_type[s] == t}
        groups = symmetry_groups(t_slots)
        assert sorted(s for g in groups for s in g) == sorted(t_slots)
        for g in groups:
            assert len(g) == 3      # the PRISM driver zones are 3-fold symmetric
            assert slot_qr[g[1]] == rotate60(*slot_qr[g[0]], 2)


def test_symmetric_stagger_gives_whole_groups():
    in_core, slot_qr, slot_type, _ = _core()
    by_slot = {e.position_id: e for e in in_core.values()}
    for g in symmetry_groups(slot_qr):
        ages = {by_slot[s].cycles_in_core for s in g if s in by_slot}
        assert len(ages) <= 1


def test_symmetric_stagger_balances_driver_batches():
    """Inner + outer driver groups per age differ by at most one (36 groups -> 12/12/12)."""
    positions, _ = load_core(LOADOUT)
    fuel = [p for p in positions if p.type in DRIVERS]
    slot_qr = {p.material_id: (p.q, p.r) for p in fuel}
    in_core = {p.material_id: InCoreEntry(p.material_id, p.q, p.r, p.type, 0, position_id=p.material_id)
               for p in fuel}
    symmetric_stagger(in_core, slot_qr, lambda t: 3, family=lambda t: "driver")
    per_age = [0, 0, 0]
    for e in in_core.values():
        per_age[e.cycles_in_core] += 1
    assert max(per_age) - min(per_age) <= 3, per_age     # at most one 3-assembly group apart


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_plan_conserves_slots(strategy):
    in_core, slot_qr, slot_type, power = _core()
    n_vacant = len(slot_qr) - len(in_core)
    plan = plan_shuffle(strategy, in_core, slot_qr, slot_type, power)
    assert plan.symmetric
    assert len(plan.fresh_slots) == n_vacant
    apply_plan(plan, in_core, slot_qr)   # raises on a double booking
    occupied = {e.position_id for e in in_core.values()}
    assert occupied.isdisjoint(plan.fresh_slots)
    assert occupied | set(plan.fresh_slots) == set(slot_qr)
    for e in in_core.values():          # never across zones; q, r follow the slot
        assert slot_type[e.position_id] == e.assembly_type
        assert (e.q, e.r) == slot_qr[e.position_id]
    if strategy == "in_place":
        assert plan.moves == {}


def test_out_in_puts_fresh_at_the_edge():
    in_core, slot_qr, slot_type, power = _core()
    plan = plan_shuffle("out_in", in_core, slot_qr, slot_type, power)
    for t in DRIVERS:
        rings = lambda slots: [hex_distance(slot_qr[s]) for s in slots if slot_type[s] == t]
        fresh = rings(plan.fresh_slots)
        apply_plan(plan, in_core, slot_qr)
        burned = rings([e.position_id for e in in_core.values()])
        assert min(fresh) >= max(burned) - 1


def test_flatten_puts_most_burned_in_hottest_slots():
    in_core, slot_qr, slot_type, power = _core()
    plan = plan_shuffle("flatten", in_core, slot_qr, slot_type, power)
    apply_plan(plan, in_core, slot_qr)
    inner = [e for e in in_core.values() if e.assembly_type == "inner_fuel"]
    most = max(inner, key=lambda e: e.fima)
    assert power[most.position_id] == max(power[e.position_id] for e in inner)   # ties share a ring
    fresh_power = [power[s] for s in plan.fresh_slots if slot_type[s] == "inner_fuel"]
    assert max(fresh_power) <= min(power[e.position_id] for e in inner) + 1e-9


def test_unknown_strategy():
    in_core, slot_qr, slot_type, power = _core()
    with pytest.raises(ValueError):
        plan_shuffle("spiral", in_core, slot_qr, slot_type, power)


def test_runner_hook_writes_shuffle_json(tmp_path):
    import json
    from fuel_cycle.batch_manager import BatchConfig
    from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
    from fuel_cycle.state import CycleState

    cfg = CycleRunnerConfig(cycle_length_days=40.0, shuffle="out_in", batch=BatchConfig.prism_breeder())
    r = CycleRunner(LOADOUT, str(tmp_path), cfg)
    r._load_loadout()
    positions, _ = load_core(LOADOUT)
    state = CycleState.initialize(positions, "t", fuel_types=r._fuel_types)
    symmetric_stagger(state.in_core, r._slot_qr, lambda t: 3)
    r.batch_mgr.step(state, 0)
    r._shuffle(state, 0, [])
    doc = json.loads((tmp_path / "cycle_000" / "shuffle.json").read_text())
    assert doc["strategy"] == "out_in" and doc["moves"] and doc["fresh"]
    vacant = {p.material_id for p in r.batch_mgr.vacant_fuel_positions(state, r._positions, r._fuel_types)}
    assert vacant == {f["slot"] for f in doc["fresh"]}


def _fresh_neighbour_frac(plan, slot_qr):
    from fuel_cycle.shuffle import NEIGHBOURS
    fresh = {slot_qr[s] for s in plan.fresh_slots}
    fuel = set(slot_qr.values())
    fr = []
    for q, r in fresh:
        nb = [(q + a, r + b) for a, b in NEIGHBOURS if (q + a, r + b) in fuel]
        fr.append(sum(n in fresh for n in nb) / len(nb))
    return sum(fr) / len(fr)


def test_scatter_declusters_fresh_fuel():
    """scatter > 0 keeps fresh driver groups apart (sorted flatten clusters them, 2026-12-19)."""
    import copy
    from fuel_cycle.shuffle import candidate_plans
    in_core, slot_qr, slot_type, power = _core()
    plans = candidate_plans(in_core, slot_qr, slot_type, power, scatters=(1.0, 3.0))
    assert set(plans) == {"in_place", "low_leakage", "flatten_sorted", "flatten_scatter1", "flatten_scatter3"}
    frac = {n: _fresh_neighbour_frac(p, slot_qr) for n, p in plans.items()}
    assert frac["flatten_scatter3"] < frac["flatten_sorted"]
    for p in plans.values():
        assert p.symmetric
        apply_plan(p, copy.deepcopy(in_core), slot_qr)


def test_scatter_zero_is_sorted_flatten():
    in_core, slot_qr, slot_type, power = _core()
    a = plan_shuffle("flatten", in_core, slot_qr, slot_type, power)
    b = plan_shuffle("flatten", in_core, slot_qr, slot_type, power, scatter=0.0)
    assert a.moves == b.moves and a.fresh_slots == b.fresh_slots
