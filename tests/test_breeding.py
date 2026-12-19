"""analysis.breeding on a synthetic two-material, two-zone cycle run."""
import json

import h5py
import numpy as np
import pytest

from analysis import breeding


def _write_cycle(run, cycle, names, number, days=(0.0, 100.0)):
    d = run / f"cycle_{cycle:03d}"
    d.mkdir(parents=True)
    xml = "".join(f'<material id="{i + 1}" name="{n}" depletable="true"/>' for i, n in enumerate(names))
    (d / "materials.xml").write_text(f"<materials>{xml}</materials>")
    nucs = ["U238", "Pu239", "Pu240", "Na23"]
    with h5py.File(d / "depletion_results.h5", "w") as h:
        for i, n in enumerate(names):
            h.create_group(f"materials/{i + 1}").attrs["index"] = i
        for j, n in enumerate(nucs):
            h.create_group(f"nuclides/{n}").attrs["atom number index"] = j
        h["number"] = number
        h["time"] = np.array([[days[0] * 86400, 0], [days[1] * 86400, 0]])
    return nucs


def test_blanket_gain_zones_summed(tmp_path):
    run = tmp_path / "run"
    names = ["radial_blanket_q-8_r+1_c000_z0", "radial_blanket_q-8_r+1_c000_z1", "inner_fuel_q+1_r+0_c000_z0"]
    na = 6.02214076e23
    # (steps, mats, nucs) atoms: blanket zones gain 1 mol Pu239 each; fuel loses 2 mol Pu239
    number = np.zeros((2, 3, 4))
    number[:, :, 0] = 100 * na
    number[0, 2, 1], number[1, 0, 1], number[1, 1, 1] = 5 * na, 1 * na, 1 * na
    number[1, 2, 1] = 3 * na
    number[1, 0, 2] = 0.05 * na
    _write_cycle(run, 0, names, number)
    (run / "cycle_state.json").write_text(json.dumps({"cycle_records": [{"cycle": 0}], "in_core": {}}))

    a = breeding.assembly_table(run)
    assert list(a["assembly"]) == ["radial_blanket_q-8_r+1_c000"]
    row = a.iloc[0]
    assert (row.q, row.r, row.cycle_loaded, row.cycles_in_core) == (-8, 1, 0, 1)
    assert row.fissile_gain_kg == pytest.approx(2 * 239.052e-3, rel=1e-4)
    assert row.pu240_pu_eoc_pct == pytest.approx(100 * 0.05 * 240.054 / (2 * 239.052 + 0.05 * 240.054), rel=1e-4)
    assert row.pu_grade_eoc == "weapons"
    assert row.fissile_gain_kg_per_yr == pytest.approx(row.fissile_gain_kg * 365.25 / 100)

    z = breeding.zone_totals(run).set_index("assembly_type")
    assert z.loc["inner_fuel", "fissile_gain_kg"] == pytest.approx(-2 * 239.052e-3, rel=1e-4)
    assert z["complete"].all()
    ax = breeding.axial_table(run, 0)
    assert sorted(ax["zone"]) == [0, 1]


def test_grade_bounds():
    assert [breeding.grade(x) for x in (0.05, 0.10, 0.25)] == ["weapons", "fuel", "reactor"]
    assert breeding.grade(float("nan")) == ""
