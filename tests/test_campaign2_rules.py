"""Campaign 2 runner rules that need no transport: cycle end, release by decay heat, makeup and Pu reports."""
import math

import numpy as np
import pytest

from fuel_cycle import cycle_end, decay_heat, disposition, makeup
from fuel_cycle.batch_manager import BatchConfig, BatchManager
from fuel_cycle.state import CoolingEntry, CycleState


def _line(days, k0=1.03, slope=-5e-5, sd=3e-4):
    return [(t, k0 + slope * t, sd) for t in days]


def test_end_is_where_the_lower_bound_meets_the_limit():
    p = cycle_end.predict_end(_line([300, 360, 420, 480], sd=1e-6), 480, 700, 1.002)
    assert p["reason"] == "k" and p["t_end"] == pytest.approx(560, abs=1)      # 1.03 - 5e-5 t = 1.002
    noisy = cycle_end.predict_end(_line([300, 360, 420, 480]), 480, 700, 1.002, other_sd=5e-4)
    assert 530 < noisy["t_end"] < 541                                         # at least 2 x 50 pcm sooner


def test_design_length_is_the_cap_and_late_is_flagged():
    assert cycle_end.predict_end(_line([30, 90]), 90, 365, 1.002)["reason"] == "design"
    assert cycle_end.predict_end(_line([30], k0=1.0), 30, 365, 1.002)["t_end"] == 365     # no slope yet
    assert cycle_end.predict_end(_line([500, 560, 620]), 620, 700, 1.002)["reason"] == "late"


def test_steps_end_exactly_and_leave_no_sliver():
    for end in (31.0, 95.0, 118.0, 121.0, 170.0, 333.3):
        t, n = 30.0, 0
        while True:
            d, last = cycle_end.next_step(t, end, 60.0)
            assert cycle_end.MIN_STEP_DAYS <= d <= 60.0 + 1e-6
            t, n = t + d, n + 1
            if last:
                break
        assert t == pytest.approx(max(end, 35.0)) and n <= 7


def test_bank_out_points_are_taken_where_they_matter():
    w = cycle_end.point_wanted
    assert not w([], 5.0, 700, 60) and w([], 30.0, 700, 60)
    two = _line([30, 90])
    assert not w(two, 150, 700, 60) and w(two, 270, 700, 60) and w(two, 150, 280, 60)


def test_days_to_limit_uses_the_last_crossing():
    days = (0, 10, 20, 30)
    assert decay_heat.days_to_limit(np.array([4.0, 3.0, 2.0, 1.0]), 5.0, days) == 0.0
    assert math.isinf(decay_heat.days_to_limit(np.array([9.0, 8.0, 7.0, 6.0]), 5.0, days))
    assert 10 < decay_heat.days_to_limit(np.array([9.0, 6.0, 4.0, 3.0]), 5.0, days) < 20


def test_batch_schedule_matches_the_plan_and_queues_at_the_plant():
    s = decay_heat.schedule_batch({"a": 202.0, "b": 150.0}, 3600.0, 365.0)      # UNF batch in CAMPAIGN2_PLAN.md
    assert s["delay_days"] == pytest.approx(260, abs=1) and s["release_day"] == pytest.approx(625, abs=1)
    busy = decay_heat.schedule_batch({"a": 10.0}, 3600.0, 365.0, plant_free_day=600.0)
    assert busy["plant_start_day"] == 600.0


def test_release_day_decides_the_refuelling():
    st = CycleState("t", 1, {}, [CoolingEntry("new", "outer_fuel", 1, 0, release_day=625.0),
                                 CoolingEntry("old", "outer_fuel", 1, 0)], [])
    m = BatchManager(BatchConfig.prism_breeder())
    st.elapsed_days = 600.0
    assert [e.material_id for e in m.step(st, 0)[0]] == ["old"]                 # old entries count cycles
    st.elapsed_days = 625.0
    assert [e.material_id for e in m.step(st, 1)[0]] == ["new"]


def test_makeup_closes_and_counts_zero_reloads():
    from fuel_cycle.nfrc import atomic_mass
    pu, u = 0.2, 0.8
    fresh = [({"Pu239": pu, "U238": u}, 1000.0)]
    g = {"Pu239": pu * 1000 * atomic_mass("Pu239"), "U238": u * 1000 * atomic_mass("U238")}
    src = {"recovered_tru": {"Pu239": 0.75 * g["Pu239"]}, "external_tru": {"Pu239": 0.25 * g["Pu239"]},
           "makeup_u": {"U238": g["U238"]}}
    used = 0.75 * g["Pu239"]
    d = makeup.report(3, src, fresh, 1e5, used, 1e5, 0.0)
    assert d["closes"] and d["external_fissile_kg"] == pytest.approx(0.25 * g["Pu239"] / 1e3)
    assert not makeup.report(3, src, fresh, 1e5, used, 0.9e5, 0.0)["closes"]     # stock lost 10 kg
    docs = [{**d, "reload": i, "external_fissile_kg": x} for i, x in enumerate((90.0, 9.0, 0.0, 0.0, 0.0), 1)]
    assert makeup.judge(docs)["status"] == "pass" and makeup.judge(docs)["zero_from_reload"] == 3
    assert makeup.judge(docs[:4])["status"] == "pending"


def test_plutonium_ratio_judges_drivers_and_reports_blankets():
    hot, cold = {"Pu239": 100.0, "Pu240": 12.0}, {"Pu239": 100.0, "Pu240": 9.0}
    d = disposition.report(4, [("outer_fuel_a", hot, 0.10), ("radial_blanket_b", {"Pu239": 50.0, "Pu240": 1.0}, 0.01)])
    assert d["pass"] and d["blankets"]["below_limit"] == 1 and d["all"]["batch"] == pytest.approx(13 / 150)
    assert d["meets_bn800_burnup"]
    assert not disposition.report(4, [("outer_fuel_a", hot, 0.10), ("outer_fuel_c", cold, 0.10)])["pass"]


def test_reports_can_be_saved_when_masses_are_numpy():
    """The runner's masses are NumPy floats; the first trial run died saving disposition.json."""
    import json
    f = np.float64
    hm = {"Pu239": f(100.0), "Pu240": f(9.0)}
    docs = [disposition.report(0, [("outer_fuel_a", hm, f(0.1)), ("radial_blanket_b", hm, f(0.01))]),
            decay_heat.schedule_batch({"a": f(202.0)}, f(3600.0), f(365.0)),
            makeup.report(0, {"external_tru": hm}, [({"Pu239": f(1.0)}, f(2.0))], f(1.0), f(1.0), f(1.0), f(0.0)),
            cycle_end.predict_end([(t, f(k), f(s)) for t, k, s in _line([300, 360])], 360, 700, 1.002)]
    json.dumps(docs)
    assert docs[0]["drivers"]["below_limit"] == 1
