"""Campaign 2 loadouts carry the decided settings (2026-12-25)."""
import json
from pathlib import Path

import pytest

from build_prism_core import RUN_PROFILES

LOADOUTS = sorted(Path("core_loadouts").glob("prism_c2_*.json"))
DRIVERS = ("inner_fuel", "outer_fuel")


def test_there_are_eight():
    assert len(LOADOUTS) == 8


@pytest.mark.parametrize("path", LOADOUTS, ids=lambda p: p.stem)
def test_settings(path):
    d = json.loads(path.read_text()); fc = d["fuel_cycle"]
    assert d["pin_level"] and d["axial_zones"] == 5 and fc["end_on_k"] and fc["gpu_strict"]
    assert d["assembly_types"]["control"]["absorber"] == {"pins": 37, "pin_od_cm": 2.1, "b10_atom_frac": 0.9}
    prof = RUN_PROFILES[fc["gpu_search_profile"]]
    assert prof["particles"] == 500_000 and prof["batches"] - prof["inactive"] == 6 and fc["warm_inactive"] == 8
    searched = path.stem in ("prism_c2_e1_unf_eg24", "prism_c2_e2_rgpu_eg24")
    if searched:
        assert not fc["fixed_reload"] and fc["k_target"] == 1.04 and "reload_tru_frac" not in fc
    elif fc["reload_mode"] == "tru":                    # Triplett cores: fixed reload, startup no richer than it
        assert fc["fixed_reload"] and "k_target" not in fc
        for t in DRIVERS:
            assert d["assembly_types"][t]["fuel_params"]["pu_hm_frac"] <= fc["reload_tru_frac"][t] + 1e-9
