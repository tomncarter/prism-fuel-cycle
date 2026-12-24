"""fuel_cycle.nuclide_trim.keep_from_rates: the per-material dropping rule."""
import numpy as np

from fuel_cycle.nuclide_trim import ABS_ROWS, MTS, keep_from_rates


def _rates(absorption, scatter):
    """(n, len(MTS)) with the absorption on (n,gamma) and the rest on elastic."""
    r = np.zeros((len(absorption), len(MTS)))
    r[:, ABS_ROWS[1]] = absorption        # (n,gamma)
    r[:, 0] = scatter                     # elastic
    return r


def test_drops_smallest_within_eps():
    nucs = ["A", "B", "C", "D"]
    r = _rates([1.0, 1e-6, 2e-6, 1e-2], [1.0, 1e-6, 2e-6, 1e-2])
    keep = keep_from_rates(r, nucs, nucs, eps=1e-5, never_drop=[])
    assert keep == {"A", "D"}                 # B and C together ~3e-6 of each total


def test_stops_at_first_that_would_exceed():
    nucs = ["A", "B", "C"]
    r = _rates([1.0, 6e-5, 6e-5], [1.0, 6e-5, 6e-5])
    assert keep_from_rates(r, nucs, nucs, eps=1e-4, never_drop=[]) == {"A", "C"}


def test_both_shares_must_stay_below_eps():
    nucs = ["A", "B"]
    r = _rates([1.0, 1e-7], [1.0, 1e-2])      # tiny absorber, big scatterer
    assert keep_from_rates(r, nucs, nucs, eps=1e-4, never_drop=[]) == {"A", "B"}


def test_never_drop_and_unknown_and_no_flux():
    nucs = ["A", "U235"]
    r = _rates([1.0, 1e-9], [1.0, 1e-9])
    assert keep_from_rates(r, nucs, ["A", "U235", "X"], eps=1e-4, never_drop=["U235"]) == {"A", "U235", "X"}
    assert keep_from_rates(np.zeros((2, len(MTS))), nucs, nucs, eps=1e-4, never_drop=[]) == {"A", "U235"}


def test_trim_material_keeps_the_other_densities_and_protected_nuclides():
    import openmc
    from fuel_cycle.nuclide_trim import trim_materials
    m = openmc.Material(name="a_z0", temperature=900.0)
    m.set_density("g/cm3", 10.0)
    for n, v in (("U238", 0.9), ("Fe56", 0.05), ("Xe135", 0.05)):
        m.add_nuclide(n, v, "ao")
    before = m.get_nuclide_atom_densities()
    fresh = openmc.Material(name="new_z0")
    out = trim_materials({"a": [m], "new": [fresh]}, {"a_z0": ["Fe56", "Xe135", "Cs137"]}, {"Fe56"})
    t = out["a"][0]
    after = t.get_nuclide_atom_densities()
    assert set(after) == {"U238", "Fe56"} and t.name == "a_z0" and t.temperature == 900.0
    assert all(abs(after[n] / before[n] - 1) < 1e-9 for n in after)
    assert set(m.get_nuclides()) == {"U238", "Fe56", "Xe135"}      # the original is reused by the next search
    assert out["new"][0] is fresh                                  # not on the list yet: untouched


def test_dropped_lists_round_trip_by_name(tmp_path):
    import json
    from fuel_cycle.nuclide_trim import DROPPED_FILE, latest_dropped, write_dropped
    assert latest_dropped(tmp_path) is None
    for c in (0, 1):
        d = tmp_path / f"cycle_{c:03d}" / "gpu_deplete"
        d.mkdir(parents=True)
        write_dropped(d / DROPPED_FILE, {"7": {"U238": 1.0, "Xe135": 1e-9}}, {"7": {"U238"}}, {"7": f"m{c}"})
    p = latest_dropped(tmp_path)
    assert json.loads(p.read_text()) == {"m1": ["Xe135"]}
