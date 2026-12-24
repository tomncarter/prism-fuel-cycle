"""fuel_cycle/seeds.py: a new recorded seed per transport, continued on resume; old runs untouched."""
import json
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from fuel_cycle.gpu_deplete import GPUCoupledOperator as Op
from fuel_cycle.seeds import SeedLog


def _lines(run):
    return [json.loads(x) for x in (run / "seeds.jsonl").read_text().splitlines()]


def test_unique_recorded_and_resumed(tmp_path):
    run = tmp_path / "r"
    a = SeedLog(run)
    s = [a.draw("rod", 0) for _ in range(50)]
    b = SeedLog(run)                                      # resume
    s += [b.draw("depletion", 1) for _ in range(50)]
    assert len(set(s)) == 100 and all(0 < x < 2**31 for x in s)
    rec = _lines(run)
    assert rec[0] == {"base": a.base} and [x["seed"] for x in rec[1:]] == s
    assert [x["n"] for x in rec[1:]] == list(range(100)) and rec[-1]["cycle"] == 1


def test_same_base_repeats_other_base_differs(tmp_path):
    x, y, z = (SeedLog(tmp_path / n, b) for n, b in (("x", 7), ("y", 7), ("z", 8)))
    sx, sy, sz = ([q.draw("rod") for _ in range(5)] for q in (x, y, z))
    assert sx == sy != sz
    assert SeedLog(tmp_path / "m1").base != SeedLog(tmp_path / "m2").base     # default: from the run name
    with pytest.raises(ValueError):
        SeedLog(tmp_path / "x", 9)


def test_run_from_before_keeps_default(tmp_path):
    (tmp_path / "cycle_000").mkdir()
    (tmp_path / "cycle_000" / "depletion_results.h5").touch()
    log = SeedLog(tmp_path)
    assert log.draw("rod") is None and log.base is None and not log.path.exists()


@pytest.mark.parametrize("seed", [None, 12345])
def test_gpu_and_axial_settings_carry_seed(tmp_path, seed):
    op = SimpleNamespace(gpu_settings=dict(particles=10, batches=9, inactive=4), warm_inactive=2, source_path=None,
                         axial_settings=dict(particles=10, batches=9, inactive=4))
    for write in (lambda p: Op._settings_xml(op, p, False, seed), lambda p: Op._axial_settings_xml(op, p, None, seed)):
        p = tmp_path / "settings.xml"
        p.write_text("<settings><seed>1</seed><particles>1</particles></settings>")
        write(p)
        assert [e.text for e in ET.parse(p).getroot().findall("seed")] == [str(seed or 1)]


@pytest.mark.parametrize("warm,first,want", [(False, None, (9, 4)), (False, 65, (69, 4)), (True, 65, (7, 2))])
def test_first_solve_gets_more_active_batches(tmp_path, warm, first, want):
    op = SimpleNamespace(gpu_settings=dict(particles=10, batches=9, inactive=4), warm_inactive=2,
                         source_path=tmp_path / "s.h5", first_active=first)
    p = tmp_path / "settings.xml"
    p.write_text("<settings/>")
    Op._settings_xml(op, p, warm)
    r = ET.parse(p).getroot()
    assert (int(r.findtext("batches")), int(r.findtext("inactive"))) == want
    assert int(r.find("state_point").findtext("batches")) == want[0]
