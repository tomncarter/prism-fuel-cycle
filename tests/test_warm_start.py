"""Warm-started search transports: settings overrides and the core identity they key on."""
from pathlib import Path

import openmc

from build_prism_core import RUN_PROFILES
from fuel_cycle.cycle_runner import CycleRunner, warm_settings
from fuel_cycle.state import InCoreEntry


def test_cold_start_is_the_profile():
    prof = RUN_PROFILES["quick"]
    out = warm_settings(prof, None, 5)
    assert out == {"particles": prof["particles"], "batches": prof["batches"], "inactive": prof["inactive"]}


def test_warm_start_keeps_active_batches_and_uses_the_file():
    prof = RUN_PROFILES["quick"]            # 60 batches, 20 inactive
    out = warm_settings(prof, Path("/tmp/source.h5"), 5)
    assert out["inactive"] == 5
    assert out["batches"] - out["inactive"] == prof["batches"] - prof["inactive"]
    assert out["particles"] == prof["particles"]
    assert isinstance(out["source"], openmc.FileSource)
    assert str(out["source"].path).endswith("source.h5")


def test_warm_inactive_never_exceeds_the_profile():
    prof = {"particles": 1000, "batches": 10, "inactive": 3}
    out = warm_settings(prof, Path("s.h5"), 5)
    assert out["inactive"] == 3 and out["batches"] == 10


def _entry(mid, slot):
    return InCoreEntry(material_id=mid, q=0, r=0, assembly_type="inner_fuel", cycle_loaded=0,
                       position_id=slot)


def test_core_key_is_order_free_and_sees_moves():
    a = {"A": _entry("A", "s1"), "B": _entry("B", "s2")}
    b = {"B": _entry("B", "s2"), "A": _entry("A", "s1")}
    swapped = {"A": _entry("A", "s2"), "B": _entry("B", "s1")}
    reloaded = {"A": _entry("A", "s1"), "C": _entry("C", "s2")}
    assert CycleRunner._core_key(a) == CycleRunner._core_key(b)
    assert CycleRunner._core_key(a) != CycleRunner._core_key(swapped)
    assert CycleRunner._core_key(a) != CycleRunner._core_key(reloaded)
