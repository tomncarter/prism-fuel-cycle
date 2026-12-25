"""analysis/solid.py: axial power shares per slot, and the page's data placeholder."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analysis import rods, solid  # noqa: E402


def test_axial_power_sums_zones_into_the_assemblys_slot(monkeypatch, tmp_path):
    f = tmp_path / "sp.h5"
    f.touch()
    names = {1: "inner_fuel_q+0_r+1_c000_z0", 2: "inner_fuel_q+0_r+1_c000_z1", 3: "radial_blanket_q+1_r+0_c000_z0"}
    mean = np.array([[3.0, 0.0], [0.0, 5.0], [2.0, 0.0]])
    monkeypatch.setattr(rods, "_tally", lambda *a: (np.array([1, 2, 3]), None, mean, None))
    slot_of = {"inner_fuel_q+0_r+1_c000": 1, "radial_blanket_q+1_r+0_c000": 0}
    share = solid._axial_power(f, names, slot_of, 2)
    np.testing.assert_allclose(share, [[0.2, 0.0], [0.3, 0.5]])


def test_page_embeds_data(monkeypatch):
    meta = dict(run="</script>", quantities=[dict(key="power")])
    monkeypatch.setattr(solid, "collect", lambda run: dict(meta=meta, values=dict(power=np.ones((1, 1, 2), np.float32))))
    page = solid.html("x")
    assert "/*DATA*/" not in page and '"</script>"' not in page
    assert page.count("</script>") == 2
