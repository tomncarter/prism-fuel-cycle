"""A shorter startup cycle (CycleRunnerConfig.first_cycle_days) changes cycle 0 only."""
from fuel_cycle.cycle_runner import CycleRunnerConfig
from fuel_cycle.state import CycleRecord


def test_first_cycle_days_only_changes_cycle_zero():
    cfg = CycleRunnerConfig(cycle_length_days=700.0, first_cycle_days=320.0)
    assert cfg.days_for(0) == 320.0 and cfg.days_for(1) == 700.0 and cfg.days_for(5) == 700.0
    assert abs(sum(cfg.timesteps_for(0)) - 320.0) < 1e-9
    assert cfg.timesteps_for(1) == cfg.timesteps                 # standard cycles unchanged
    assert cfg.timesteps_for(0)[:2] == [5.0, 25.0]               # Xe/Sm lead steps kept
    assert max(cfg.timesteps_for(0)[2:]) <= cfg.max_step_days


def test_no_first_cycle_days_is_the_old_behaviour():
    cfg = CycleRunnerConfig(cycle_length_days=365.0)
    assert cfg.days_for(0) == 365.0 and cfg.timesteps_for(0) == cfg.timesteps


def test_cycle_record_without_cycle_days_still_loads():
    rec = dict(cycle=0, boec_keff=1.0, boec_keff_unc=0.0, eoec_keff=1.0, eoec_keff_unc=0.0,
               conversion_ratio=None, tru_mass_kg=0.0, ma_tru_frac=0.0, discharged_tru_kg=0.0,
               fresh_tru_kg=0.0)
    assert CycleRecord(**rec).cycle_days is None
    assert CycleRecord(**rec, cycle_days=320.0).cycle_days == 320.0
