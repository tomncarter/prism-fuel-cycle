"""fuel_cycle.loading_check.analyse: swing, cycle length and bank limits from k(t)."""
import pytest

from fuel_cycle.loading_check import analyse, k_of_rho, rho


def _res(k, days=(0, 100, 200, 300, 400), lengths=(200.0, 400.0), worth=None, margin=200.0):
    r = {"k_t": {"days": list(days), "k": list(k), "k_sd": [3e-4] * len(k)},
         "margin_pcm": margin, "lengths_days": list(lengths), "rod_k_target": 1.0, "k_max": 1.04}
    if worth is not None:       # bank worth via a fully-in / fully-out pair on the search model
        r["k_bank_out_search"] = [1.03, 3e-4]
        r["k_bank_in"] = [k_of_rho(rho(1.03) - worth / 1e5), 3e-4]
    return r


def test_rho_round_trip():
    for k in (0.97, 1.0, 1.05):
        assert k_of_rho(rho(k)) == pytest.approx(k)


def test_swing_eoc_and_needed_boc_k():
    a = analyse(_res([1.03, 1.02, 1.01, 1.00, 0.99]))
    row = {r["days"]: r for r in a["by_length"]}
    assert row[200.0]["k_eoc"] == pytest.approx(1.01)
    assert row[200.0]["eoc_ok"]                                   # 1.01 >= 1.002
    assert not row[400.0]["eoc_ok"]
    swing = (rho(1.03) - rho(0.99)) * 1e5
    assert row[400.0]["swing_pcm"] == pytest.approx(swing)
    # a loading that ends at 1.002 after the same swing
    assert rho(row[400.0]["k_boc_needed"]) == pytest.approx(rho(1.002) + swing / 1e5)
    assert row[400.0]["within_k_max"] is False                    # needs ~1.044


def test_longest_cycle_interpolated():
    a = analyse(_res([1.03, 1.02, 1.01, 1.00, 0.99]))
    # k crosses 1.002 between day 200 (1.01) and 300 (1.00): 1.002 is 80% of the way
    assert a["max_days_at_limit"] == pytest.approx(280.0)


def test_never_below_limit():
    a = analyse(_res([1.05, 1.045, 1.04, 1.035, 1.03]))
    assert a["max_days_at_limit"] is None and "stays above" in a["max_days_note"]


def test_bank_hold_limit():
    a = analyse(_res([1.03, 1.02, 1.01, 1.00, 0.99], worth=5000.0))
    assert a["bank_worth_pcm"] == pytest.approx(5000.0)
    assert rho(a["k_hold_max"]) == pytest.approx(0.05)           # rho(1.0) + 5000 pcm
    rows = {r["days"]: r for r in a["by_length"]}
    assert rows[400.0]["bank_can_hold"] is True                   # needs ~1.044 < ~1.053
    tight = analyse(_res([1.03, 1.02, 1.01, 1.00, 0.99], worth=3000.0))
    assert {r["days"]: r for r in tight["by_length"]}[400.0]["bank_can_hold"] is False


def test_lengths_beyond_the_run_are_skipped():
    a = analyse(_res([1.03, 1.02, 1.01, 1.00, 0.99], lengths=(400.0, 500.0)))
    assert [r["days"] for r in a["by_length"]] == [400.0]


def test_stuck_rod_limit():
    """T3.6: worth of the bank with its worst rod stuck sets the highest bank-out BOC k that
    keeps the required shutdown margin."""
    r = _res([1.03, 1.02, 1.01, 1.00, 0.99], worth=5000.0)
    k_stuck = k_of_rho(rho(1.03) - 0.04)                         # stuck bank worth 4000 pcm
    r["stuck_rod"] = {"k_stuck": k_stuck, "margin_pcm": -rho(k_stuck) * 1e5, "margin_sd_pcm": 30.0,
                      "required_pcm": 1000.0, "pass": True, "worst_slot": "-3,0"}
    a = analyse(r)
    assert a["stuck_bank_worth_pcm"] == pytest.approx(4000.0)
    assert rho(a["k_stuck_rod_max"]) == pytest.approx(0.03)      # 4000 - 1000 pcm
    rows = {x["days"]: x for x in a["by_length"]}
    assert rows[200.0]["stuck_rod_ok"] is True                    # needs ~1.022 < ~1.031
    assert rows[400.0]["stuck_rod_ok"] is False                   # needs ~1.044
    assert "stuck_rod_ok" in rows[200.0] and analyse(_res([1.03] * 5))["by_length"][0]["stuck_rod_ok"] is None


def test_stuck_rod_eol_allowance_lowers_the_limit():
    """End-of-life absorber loss (reported only): the same stuck bank minus the allowance."""
    r = _res([1.03, 1.02, 1.01, 1.00, 0.99], worth=5000.0)
    k_stuck = k_of_rho(rho(1.03) - 0.04)
    r["stuck_rod"] = {"k_stuck": k_stuck, "margin_pcm": -rho(k_stuck) * 1e5, "margin_sd_pcm": 30.0,
                      "required_pcm": 1000.0, "pass": True, "worst_slot": "-3,0", "eol_allowance_pcm": 1500.0}
    a = analyse(r)
    assert rho(a["k_stuck_rod_max_eol"]) == pytest.approx(0.015)  # 4000 - 1500 - 1000 pcm
    assert a["stuck_rod_margin_eol_pcm"] == pytest.approx(a["stuck_rod_margin_pcm"] - 1500.0)
    rows = {x["days"]: x for x in a["by_length"]}
    assert rows[200.0]["stuck_rod_ok"] is True and rows[200.0]["stuck_rod_ok_eol"] is False


def test_runner_adds_eol_view():
    from types import SimpleNamespace
    from fuel_cycle.cycle_runner import CycleRunner
    me = SimpleNamespace(cfg=SimpleNamespace(stuck_rod_eol_allowance_pcm=1500.0))
    doc = CycleRunner._with_eol(me, {"margin_pcm": 3000.0, "margin_sd_pcm": 20.0, "required_pcm": 1000.0})
    assert doc["margin_eol_pcm"] == 1500.0 and doc["pass_eol"] is True
    doc = CycleRunner._with_eol(me, {"margin_pcm": 2400.0, "margin_sd_pcm": 20.0, "required_pcm": 1000.0})
    assert doc["pass_eol"] is False
