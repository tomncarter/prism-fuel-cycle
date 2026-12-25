"""analysis/placement.py: the error split adds up, and the cm conversion has the right sign and size."""
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analysis import placement  # noqa: E402


def test_needed_insertion():
    # k too high -> the bank should have been deeper; 25 % -> 50 % in is 24.9 % of the worth
    assert abs(placement.needed_insertion(0.25, 249.0, 1000.0) - 0.5) < 1e-3
    assert placement.needed_insertion(0.5, -100.0, 5000.0) < 0.5
    assert np.isnan(placement.needed_insertion(0.0, -100.0, 5000.0))       # already out


def test_steps_split_and_status(tmp_path, monkeypatch):
    d = tmp_path / "run" / "cycle_000"
    d.mkdir(parents=True)
    base = dict(days=10.0, k_search_unc=3e-4, k_unc=4e-4, search_target=1.001)
    d.joinpath("rod_program.json").write_text(json.dumps(dict(rod_k_target=1.0, steps=[
        dict(base, step=0, insertion=0.4, status="converged", k=1.0025, k_search=1.0015),
        dict(base, step=1, insertion=0.0, status="withdrawn", k=0.99, k_search=0.991)])))
    monkeypatch.setattr(placement, "worth", lambda run: dict(pcm=5000.0))
    monkeypatch.setattr(placement, "_height", lambda run: 100.0)
    df = placement.steps(tmp_path / "run")
    np.testing.assert_allclose(df["error_pcm"], [250, -1000])
    np.testing.assert_allclose(df["search_pcm"] + df["offset_pcm"], df["error_pcm"])
    np.testing.assert_allclose(df["search_pcm"][0], 50, atol=1e-6)
    assert list(df["held"]) == [True, False] and not df["within"][0]
    assert 2 < df["off_cm"][0] < 8 and np.isnan(df["off_cm"][1])           # too far out; not judged when withdrawn
    s = placement.summary(tmp_path / "run")
    assert s["steps"] == 1 and s["bank_out"] == 1 and s["within_pct"] == 0


def test_b10_reads_the_control_rods_material(tmp_path):
    mat = '<material id="{}" name="{}"><nuclide ao="{}" name="B10"/><nuclide ao="{}" name="B11"/></material>'
    f = tmp_path / "materials.xml"
    f.write_text("<materials>" + mat.format(1, "b4c", 0.8, 3.2) + mat.format(2, "b4c_control", 3.6, 0.4) + "</materials>")
    assert abs(placement._b10(str(f)) - 0.9) < 1e-9
