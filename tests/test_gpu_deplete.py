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


# ------------------------------------------------------------ axial companion

_TALLIES = ('<tallies><mesh id="7"><dimension>1 1 20</dimension></mesh>'
            '<mesh id="8"><dimension>9 9 6</dimension></mesh>'
            '<filter id="1" type="material"><bins>10 11</bins></filter>'
            '<filter id="2" type="mesh"><bins>7</bins></filter>'
            '<filter id="3" type="surface"><bins>4</bins></filter>'
            '<tally id="1" name="fission_by_assembly"><filters>1</filters><scores>fission</scores></tally>'
            '<tally id="2" name="power_axial"><filters>1 2</filters><scores>kappa-fission</scores></tally>'
            '<tally id="3" name="leakage_axial_top"><filters>3</filters><scores>current</scores></tally>'
            '</tallies>')


def _axial_fake(tmp_path, **kw):
    f = _fake(tmp_path, workdir=tmp_path / "work", _axial_pending=None, _axial_running=None,
              axial_settings={"particles": 100_000, "batches": 45, "inactive": 20}, **kw)
    f._discard_axial = types.MethodType(Op._discard_axial, f)
    f._timed = types.MethodType(Op._timed, f)
    f._collect_axial = types.MethodType(Op._collect_axial, f)
    f.timing = gd.defaultdict(float)
    f.workdir.mkdir()
    return f


def _export(tmp_path, tallies=_TALLIES):
    xml = tmp_path / "xml"
    xml.mkdir()
    for name in ("geometry.xml", "materials.xml", "settings.xml"):
        (xml / name).write_text(f"<{name[:-4]}/>")
    if tallies:
        (xml / "tallies.xml").write_text(tallies)
    return xml


def test_prepare_axial_keeps_only_power_axial_and_its_filters(tmp_path):
    f = _axial_fake(tmp_path)
    out = Op._prepare_axial(f, _export(tmp_path))
    assert out == f.workdir / "axial_pending"
    root = ET.parse(out / "tallies.xml").getroot()
    assert [t.get("name") for t in root.findall("tally")] == ["power_axial"]
    assert sorted(x.get("id") for x in root.findall("filter")) == ["1", "2"]
    assert [m.get("id") for m in root.findall("mesh")] == ["7"]
    assert all((out / n).exists() for n in ("geometry.xml", "materials.xml", "settings.xml"))


def test_prepare_axial_off_or_without_tally(tmp_path):
    f = _axial_fake(tmp_path)
    f.axial_settings = None
    assert Op._prepare_axial(f, _export(tmp_path)) is None
    (tmp_path / "b").mkdir()
    f2 = _axial_fake(tmp_path / "b")
    assert Op._prepare_axial(f2, _export(tmp_path / "b", tallies=None)) is None


@pytest.mark.parametrize("warm", [False, True])
def test_axial_settings_xml(tmp_path, warm):
    p = tmp_path / "settings.xml"
    p.write_text('<settings><particles>5000</particles><batches>60</batches><inactive>20</inactive>'
                 '<source type="independent"><space type="box"/></source>'
                 '<output><tallies>true</tallies></output>'
                 '<state_point><batches>60</batches></state_point></settings>')
    src = tmp_path / "source.h5" if warm else None
    Op._axial_settings_xml(_axial_fake(tmp_path), p, src)
    s = ET.parse(p).getroot()
    batches = 30 if warm else 45
    assert s.findtext("particles") == "100000"
    assert s.findtext("batches") == str(batches) and s.findtext("inactive") == ("5" if warm else "20")
    assert s.findtext("state_point/batches") == str(batches)
    assert len(s.findall("output")) == 1 and s.findtext("output/summary") == "false"
    srcs = s.findall("source")
    assert len(srcs) == 1 and (srcs[0].get("file") == str(src) if warm else srcs[0].get("type") == "independent")


def _fake_companion(tmp_path, name, sleep_s):
    """A running 'companion': a subprocess that writes statepoint.1.h5 after sleep_s."""
    import subprocess
    import sys
    import time
    run = tmp_path / f"axial_{name}"
    run.mkdir()
    log = open(run / "openmc.log", "w")
    proc = subprocess.Popen([sys.executable, "-c",
                             f"import time, pathlib; time.sleep({sleep_s}); "
                             f"pathlib.Path({str(run)!r}, 'statepoint.1.h5').write_text('sp')"],
                            stdout=log, stderr=subprocess.STDOUT)
    return (proc, run, tmp_path / f"openmc_axial_{name}.h5", time.time(), log)


def test_finalize_detaches_companion_and_cycle_end_collects(tmp_path, monkeypatch):
    import time
    from openmc.deplete import CoupledOperator
    monkeypatch.setattr(CoupledOperator, "finalize", lambda self: None)
    monkeypatch.setattr(gd, "_DETACHED_AXIAL", None)
    f = Op.__new__(Op)                                   # finalize() calls super()
    f.__dict__.update(vars(_axial_fake(tmp_path)))
    f._axial_running = _fake_companion(tmp_path, "n4", 1.0)
    t0 = time.time()
    f.finalize()
    assert time.time() - t0 < 0.5                       # did not wait for it
    assert f._axial_running is None and gd._DETACHED_AXIAL is not None
    assert gd.collect_detached_axial() > 0.0
    assert (tmp_path / "openmc_axial_n4.h5").read_text() == "sp"
    assert gd._DETACHED_AXIAL is None and gd.collect_detached_axial() == 0.0


def test_next_launch_collects_detached_companion(tmp_path, monkeypatch):
    monkeypatch.setattr(gd, "_DETACHED_AXIAL", _fake_companion(tmp_path, "n2", 0.2))
    f = _axial_fake(tmp_path)
    Op._launch_axial(f, 3)                              # nothing pending: only collects
    assert (tmp_path / "openmc_axial_n2.h5").exists() and gd._DETACHED_AXIAL is None
    assert f.timing["axial_wait"] > 0.0


def test_axial_statepoint_prefers_companion(tmp_path):
    from plot_axial_power import axial_statepoint
    sp = tmp_path / "openmc_simulation_n3.h5"
    sp.touch()
    assert axial_statepoint(sp) == sp
    (tmp_path / "openmc_axial_n3.h5").touch()
    assert axial_statepoint(sp) == tmp_path / "openmc_axial_n3.h5"
    other = tmp_path / "statepoint.100.h5"
    assert axial_statepoint(other) == other


def _twice(a, n0, dt):
    return a @ n0 * dt


class _Chain:
    def __init__(self, yields):
        self.fission_yields = yields

    def form_matrix(self, rates, fy):
        return np.diag(rates.ravel()[:2]) * fy["y"]


@pytest.mark.parametrize("shared_yields", [True, False])
def test_parallel_deplete_matches_openmc(shared_yields):
    from openmc.deplete import pool
    n = [np.array([1.0 + i, 2.0]) for i in range(9)]
    rates = np.arange(36, dtype=float).reshape(9, 2, 2)
    chain = _Chain([{"y": 1.0 + i} for i in range(1 if shared_yields else 9)])
    ref = pool.deplete(_twice, chain, n, rates, 3.0)
    got = gd.parallel_deplete(_twice, chain, n, rates, 3.0)
    assert len(got) == 9 and all((a == b).all() for a, b in zip(ref, got))


def test_collapse_is_flux_weighted_and_direct_rates_win(monkeypatch):
    """Rates = W @ flux, except the direct nuclides' direct reactions (from the tally)."""
    w = np.arange(12, dtype=float).reshape(2, 2, 3)          # 2 nuclides, 2 reactions, 3 groups
    monkeypatch.setattr(gd, "collapse_matrix", lambda *a: w)
    h = gd._InjectedFluxHelper(3, 2, np.array([1.0, 2.0, 3.0, 4.0]), ["fission"], ["U238"])
    h._materials = [types.SimpleNamespace(temperature=900.0)] * 2
    h._mts, h._scores = [102, 18], ["(n,gamma)", "fission"]
    h._rate_tally = types.SimpleNamespace(nuclides=["U238"])
    h._nuclides = ["Xe135", "U238"]
    flux = np.array([1.0, 1.0, 1.0, 0.0, 2.0, 0.0])
    h.inject(flux, np.array([[7.0], [9.0]]))
    got = h.get_material_rates(1, [2, 0], [0, 1])
    assert got[2].tolist() == [2.0, 8.0]                     # Xe135: collapsed
    assert got[0].tolist() == [14.0, 9.0]                    # U238: capture collapsed, fission direct
    assert got[1].tolist() == [0.0, 0.0]


def _timing_fake(tmp_path, **kw):
    from collections import defaultdict
    f = _fake(tmp_path, timing=defaultdict(float), solves=[], _bos_stale=False, **kw)
    f._timed = types.MethodType(Op._timed, f)
    return f


def test_write_bos_data_skipped_after_zero_source_call(tmp_path, monkeypatch):
    """A non-final rod step's closing call runs no transport: no statepoint copy, no companion
    (the next step's own BOS solve writes that step's files)."""
    sp = tmp_path / "last.h5"
    sp.write_text("corrector")
    launched = []
    f = _timing_fake(tmp_path, _last_statepoint=sp)
    f._launch_axial = launched.append
    monkeypatch.chdir(tmp_path)
    f._bos_stale = True
    Op.write_bos_data(f, 3)
    assert not (tmp_path / "openmc_simulation_n3.h5").exists() and launched == []
    f._bos_stale = False
    Op.write_bos_data(f, 3)
    assert (tmp_path / "openmc_simulation_n3.h5").read_text() == "corrector" and launched == [3]
    assert f.timing["bos_write"] >= 0.0


def test_split_submit_accounts_for_all_of_submit(tmp_path):
    f = _timing_fake(tmp_path)
    rec = {}
    res = {"wall_s": 700.0, "elapsed_s": 650.0,
           "timing": {"prepare_s": 20.0, "wait_s": 710.0, "convert_s": 5.0}}
    Op._split_submit(f, res, 740.0, rec)
    assert rec == {"gpu_prepare": 20.0, "gpu_queue": 10.0, "gpu_container": 50.0,
                   "gpu_transport": 650.0, "gpu_convert": 5.0, "gpu_other": 5.0}
    assert sum(f.timing.values()) == pytest.approx(740.0)
    # an older worker without elapsed_s / timing: everything lands in transport
    f2, rec2 = _timing_fake(tmp_path), {}
    Op._split_submit(f2, {"wall_s": 300.0}, 300.0, rec2)
    assert rec2["gpu_transport"] == 300.0 and rec2["gpu_queue"] == 0.0
