"""Campaign 2 changes inside CycleRunner, with transports replaced by fakes."""
import json

import pytest

from fuel_cycle.batch_manager import BatchConfig
from fuel_cycle.cycle_runner import CycleRunner, CycleRunnerConfig
from fuel_cycle.shuffle import symmetric_stagger
from fuel_cycle.state import CycleRecord, CycleState

LOADOUT = "core_loadouts/prism_unf_recycle_triplett_alloy.json"


def _runner(tmp_path, **kw):
    cfg = CycleRunnerConfig(**{**dict(cycle_length_days=365.0, rod_program=True, fixed_reload=True, pin_level=False,
                                      batch=BatchConfig.prism_breeder(driver_cycles=4)), **kw})
    r = CycleRunner(LOADOUT, str(tmp_path), cfg)
    r._load_loadout()
    st = CycleState.initialize(r._positions, "t", fuel_types=r._fuel_types)
    symmetric_stagger(st.in_core, r._slot_qr, lambda t: 4)
    return r, st


def _entry(i, days, k=1.0, ks=0.997, **kw):
    return {"step": i, "days": days, "k": k, "k_unc": 4e-4, "k_search": ks, "k_search_unc": 5e-4, **kw}


def test_reload_content_differs_from_startup(tmp_path):
    frac = {"inner_fuel": 0.21, "outer_fuel": 0.25}
    r, st = _runner(tmp_path, reload_tru_frac=frac)
    r._check_campaign2()
    r.batch_mgr.step(st, 0)
    fresh, tot = r._reload(st, 0)
    assert tot["tru_frac"] == frac and len(fresh) == 48
    assert r._startup_tru_frac("inner_fuel") != pytest.approx(0.21, abs=1e-3)
    for e in fresh:
        tru = sum(f for n, f in e.fresh_hm_vec.items() if not n.startswith("U"))
        assert tru == pytest.approx(frac[e.assembly_type], abs=1e-6)
    r._makeup_report(_with_cycle_dir(r, st), 0, fresh, tot, 0.0, 0.0)
    doc = json.loads((tmp_path / "cycle_000" / "makeup.json").read_text())
    assert doc["closes"] and doc["external_fissile_kg"] > 100


def _with_cycle_dir(r, st):
    r._cycle_dir(0)
    return st


@pytest.mark.parametrize("kw", [dict(reload_tru_frac={"inner_fuel": 0.2}),
                                dict(reload_tru_frac={"inner_fuel": 0.2, "outer_fuel": 0.5}),
                                dict(reload_tru_frac={"inner_fuel": 0.2, "outer_fuel": 0.2}, fixed_reload=False),
                                dict(end_on_k=True, rod_program=False),
                                dict(cooling_heat_kw=5.0, reload_mode="haleu_once_through")])
def test_settings_that_cannot_work_are_refused(tmp_path, kw):
    r, _ = _runner(tmp_path, **kw)
    with pytest.raises(ValueError):
        r._check_campaign2()


def test_standard_schedule_is_unchanged_without_end_on_k(tmp_path):
    r, st = _runner(tmp_path)
    log, sched = [], r.cfg.timesteps_for(1)
    while True:
        p = r._plan_step(st, 1, {}, log, 0.0, 0.0, tmp_path)
        log.append(_entry(len(log), p["days"]))
        if p["final"]:
            break
    assert [e["days"] for e in log] == sched


def _cycle(r, st, monkeypatch, tmp_path, k0, slope):
    """Run _plan_step to the end of a cycle whose bank-out k is k0 + slope * day (search model)."""
    log = []

    def fake(in_core, mats, rods, workdir, kind):
        return k0 + slope * sum(e["days"] for e in log), 3e-4
    monkeypatch.setattr(r, "_precise_keff", fake)
    while True:
        p = r._plan_step(st, 1, {}, log, 0.0027, 2e-4, tmp_path)
        log.append(_entry(len(log), p["days"], **{k: v for k, v in p.items() if k == "bank_out"}))
        if p["final"]:
            return log
        assert len(log) < 40


def test_cycle_ends_on_k_or_at_the_design_length(tmp_path, monkeypatch):
    r, st = _runner(tmp_path, end_on_k=True)
    log = _cycle(r, st, monkeypatch, tmp_path, 1.06, -8e-5)
    assert sum(e["days"] for e in log) == pytest.approx(365.0)
    assert [e["days"] for e in log] == pytest.approx(r.cfg.timesteps_for(1))    # plenty of k: the usual steps
    log = _cycle(r, st, monkeypatch, tmp_path, 1.022, -8e-5)
    end = sum(e["days"] for e in log)
    k_end = 1.022 - 8e-5 * end + 0.0027
    assert end < 365 and 0.0 < k_end - 1.002 < 0.0025                           # inside 2 sigma of the limit
    assert sum("bank_out" in e for e in log) < len(log)


def test_offset_follows_the_steps_and_starts_from_the_measurement(tmp_path, monkeypatch):
    r, st = _runner(tmp_path)
    monkeypatch.setattr(type(r), "_smeared_search", property(lambda self: True))
    r._start_bias = (0.0027, 5e-4)
    assert r._step_bias(st, []) == (0.0027, 5e-4)
    b, s = r._step_bias(st, [_entry(i, 60, ks=1.0 - x) for i, x in enumerate((0.009, 0.001, 0.002, 0.003))])
    assert b == pytest.approx(0.002) and s < 6.5e-4                              # the last three only
    r.cfg.step_bias = False
    assert r._step_bias(st, [_entry(0, 60)])[0] == 0.0027


def _record(c, days, pred, k=1.0):
    return CycleRecord(cycle=c, boec_keff=k, boec_keff_unc=3e-4, eoec_keff=1.0, eoec_keff_unc=3e-4, conversion_ratio=0.7,
                       tru_mass_kg=2000.0, ma_tru_frac=0.1, discharged_tru_kg=1.0, fresh_tru_kg=1.0,
                       rod_insertion=[0.4], predicted_boec_keff=pred, cycle_days=days)


def test_equilibrium_uses_bank_out_k_and_cycle_length(tmp_path):
    r, st = _runner(tmp_path)
    ok = r.batch_mgr.is_at_equilibrium
    st.cycle_records = [_record(i, 365, 1.03 + i * 2e-4, k=1.0 + (i % 2) * 2e-3) for i in range(3)]
    assert ok(st)                                    # rods-in k wanders with the search, bank-out k is flat
    st.cycle_records[2].cycle_days = 330
    assert not ok(st)
    st.cycle_records[2].cycle_days, st.cycle_records[2].predicted_boec_keff = 365, 1.035
    assert not ok(st)


def test_old_state_loads(tmp_path):
    r, st = _runner(tmp_path)
    st.cycle_records = [_record(0, 300, 1.02), _record(1, 365, 1.02)]
    p = tmp_path / "s.json"
    st.to_json(str(p))
    d = json.loads(p.read_text())
    del d["elapsed_days"], d["plant_free_day"]
    p.write_text(json.dumps(d))
    assert CycleState.from_json(str(p)).elapsed_days == 665
