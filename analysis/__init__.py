"""Loaders and chart style for the notebooks in notebooks/.

Everything reads run directories under runs/ directly (h5py / JSON; openmc only for
nuclide masses and statepoint tallies), so the notebooks work on runs that
postprocess.py never saw: cycle runs, rod programmes, pin-level, GPU depletion.

    from analysis import runs, timing, compare, style
"""
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RUNS = REPO / "runs"
