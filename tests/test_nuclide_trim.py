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
