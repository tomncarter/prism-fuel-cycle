"""GPU depletion operator: inputs it writes for the fork and how it reads the tallies back."""
import types
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from fuel_cycle import gpu_deplete as gd
from fuel_cycle.gpu_deplete import GPUCoupledOperator as Op


class _Number:
    nuclides = ["U235", "U238", "Pu239", "Xe135", "Kr83"]

    def __init__(self, dens):
        self._d = dens          # {mat: {nuc: atoms/cm3}}

    def get_atom_density(self, mat, nuc):
        return self._d[mat].get(nuc, 0.0)


def _fake(tmp_path, **kw):
    f = types.SimpleNamespace(
        local_mats=["10", "11"], burnable_mats=["10", "11"],
        number=_Number({"10": {"U235": 1e21, "U238": 2e22, "Pu239": 3e21, "Xe135": -5.0},
                        "11": {"U238": 4e22, "Kr83": 1e18}}),
        nuclides_with_data={"U235", "U238", "Pu239", "Xe135"},          # Kr83: no data
        _direct_nuclides=["U238", "Pu239"], _direct_reactions=["fission", "(n,gamma)"],
        _energies=np.array([1e-5, 1e5, 2e7]),
        gpu_settings={"particles": 500_000, "batches": 30, "inactive": 20},
        warm_inactive=5, source_path=tmp_path / "source.h5")
    f.__dict__.update(kw)
    return f


def test_materials_xml_writes_current_atom_densities(tmp_path):
    p = tmp_path / "materials.xml"
    p.write_text('<materials><material id="10" temperature="900"><density units="g/cm3" value="9"/>'
                 '<nuclide name="U238" wo="1"/></material>'
                 '<material id="11"><density units="g/cm3" value="9"/><nuclide name="U238" ao="1"/></material>'
                 '<material id="5"><density units="g/cm3" value="0.8"/><nuclide name="Na23" ao="1"/></material>'
                 '</materials>')
    written = Op._materials_xml(_fake(tmp_path), p)
    root = ET.parse(p).getroot()
    m10 = root.find("material[@id='10']")
    assert m10.get("temperature") == "900"
    assert m10.find("density").get("units") == "sum"
    got = {n.get("name"): float(n.get("ao")) for n in m10.findall("nuclide")}
    assert got == pytest.approx({"U235": 1e-3, "U238": 2e-2, "Pu239": 3e-3})   # Xe135 < 0 dropped
    # absent direct nuclide floored, no-data nuclide skipped
    assert written["11"] == pytest.approx({"U238": 4e-2, "Pu239": gd.DENSITY_FLOOR})
    # non-burnable material untouched
    assert root.find("material[@id='5']/nuclide").get("name") == "Na23"


def test_tallies_xml_appends_flux_and_rate_tallies(tmp_path):
    p = tmp_path / "tallies.xml"
    p.write_text('<tallies><filter id="1" type="cell"><bins>3</bins></filter>'
                 '<tally id="1" name="fission_inner"><filters>1</filters><scores>fission</scores></tally></tallies>')
    Op._tallies_xml(_fake(tmp_path), p)
    root = ET.parse(p).getroot()
    assert [t.get("name") for t in root.findall("tally")] == ["fission_inner", "gpu_deplete_flux",
                                                               "gpu_deplete_rates"]
    mf = root.find(f"filter[@id='{gd.MAT_FILTER_ID}']")
    assert mf.get("type") == "material" and mf.findtext("bins") == "10 11"
    ef = root.find(f"filter[@id='{gd.ENERGY_FILTER_ID}']")
    assert len(ef.findtext("bins").split()) == 3
    rt = root.find(f"tally[@id='{gd.RATE_TALLY_ID}']")
    assert rt.findtext("nuclides") == "U238 Pu239" and rt.findtext("scores") == "fission (n,gamma)"
    assert all(t.findtext("estimator") == "tracklength" for t in root.findall("tally")[1:])


@pytest.mark.parametrize("warm", [False, True])
def test_settings_xml(tmp_path, warm):
    p = tmp_path / "settings.xml"
    p.write_text('<settings><particles>5000</particles><batches>60</batches><inactive>20</inactive>'
                 '<source type="independent"><space type="box"/></source>'
                 '<state_point><batches>60</batches></state_point></settings>')
    Op._settings_xml(_fake(tmp_path), p, warm)
    s = ET.parse(p).getroot()
    batches = 15 if warm else 30
    assert s.findtext("particles") == "500000"
    assert s.findtext("batches") == str(batches) and s.findtext("inactive") == ("5" if warm else "20")
    assert s.findtext("state_point/batches") == str(batches)     # else the fork writes no statepoint
    assert s.findtext("output/tallies") == "false"
    src = s.findall("source")
    assert len(src) == 1 and (src[0].get("type") == "file") == warm


def test_inject_divides_direct_rates_by_written_density(tmp_path, monkeypatch):
    n_mat, n_grp = 2, 2
    flux_mean = np.arange(n_mat * n_grp, dtype=float).reshape(-1, 1, 1)
    # statepoint order differs from the helper's: nuclides [Pu239, U238], scores [(n,gamma), fission]
    rate_mean = np.array([[[1.0, 2.0], [3.0, 4.0]],
                          [[5.0, 6.0], [7.0, 8.0]]])

    class SP:
        def __init__(self, path, autolink=True):
            self.tallies = {
                gd.FLUX_TALLY_ID: types.SimpleNamespace(mean=flux_mean),
                gd.RATE_TALLY_ID: types.SimpleNamespace(mean=rate_mean, nuclides=["Pu239", "U238"],
                                                        scores=["(n,gamma)", "fission"])}
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(gd.openmc, "StatePoint", SP)
    got = {}
    helper = types.SimpleNamespace(_rate_tally=types.SimpleNamespace(nuclides=["U238", "Pu239"]),
                                   _reactions_direct=["fission", "(n,gamma)"],
                                   inject=lambda f, r: got.update(flux=f, rates=r))
    fake = _fake(tmp_path, _rate_helper=helper, _energies=np.array([0.0, 1.0, 2.0]))
    written = {"10": {"U238": 2.0, "Pu239": 0.5}, "11": {"U238": 4.0, "Pu239": 1.0}}
    Op._inject(fake, tmp_path / "sp.h5", written)
    assert got["flux"].tolist() == [0.0, 1.0, 2.0, 3.0]
    # row = material; columns = helper order (U238 fission, U238 (n,gamma), Pu239 fission, Pu239 (n,gamma))
    assert got["rates"][0].tolist() == pytest.approx([4.0 / 2, 3.0 / 2, 2.0 / 0.5, 1.0 / 0.5])
    assert got["rates"][1].tolist() == pytest.approx([8.0 / 4, 7.0 / 4, 6.0 / 1, 5.0 / 1])
