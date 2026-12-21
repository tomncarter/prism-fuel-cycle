"""GPU search transports: XML conversion for the 0.13 fork and source-file round trips."""
import json
import xml.etree.ElementTree as ET

import h5py
import numpy as np
import pytest

from fuel_cycle import gpu_transport as gt
from fuel_cycle.gpu_xml import ConversionError, filter_tallies, parse_keff, settings_to_v013


def _settings(xml: str) -> ET.Element:
    return ET.fromstring(f"<settings>{xml}<batches>10</batches></settings>")


def test_fissionable_box_becomes_fission_space():
    s = _settings('<source type="independent"><space type="box"><parameters>0 0 0 1 1 1</parameters>'
                  '</space><constraints><fissionable>true</fissionable></constraints></source>')
    settings_to_v013(s)
    src = s.find("source")
    assert src.find("constraints") is None
    assert src.find("space").get("type") == "fission"
    assert s.findtext("event_based") == "true"


def test_other_constraints_are_refused():
    s = _settings('<source><space type="box"/><constraints><domain_type>cell</domain_type></constraints></source>')
    with pytest.raises(ConversionError):
        settings_to_v013(s)


def test_file_source_attribute_becomes_child_and_is_redirected():
    s = _settings('<source type="file" strength="1.0" file="/work/runs/x/search_source.h5"/>')
    settings_to_v013(s, "source_in.h5")
    src = s.find("source")
    assert src.get("file") is None and src.get("type") is None
    assert src.findtext("file") == "source_in.h5"


def test_absent_tally_nuclides_dropped():
    t = ET.fromstring('<tallies><filter id="1" type="cell"><bins>1</bins></filter>'
                      '<tally id="1"><filters>1</filters><nuclides>U235 Pu239</nuclides><scores>fission</scores></tally>'
                      '<tally id="2"><filters>1</filters><nuclides>U235</nuclides><scores>fission</scores></tally>'
                      '</tallies>')
    kept = filter_tallies(t, "cell", {"Pu239", "U238"})
    assert kept == ["1"]
    assert t.find("tally").findtext("nuclides") == "Pu239"


def test_parse_keff():
    assert parse_keff(" Combined k-effective        = 1.02985 +/- 0.00054\n") == (1.02985, 0.00054)
    assert parse_keff("nothing") is None


def _v015_source(path, n=5):
    pos = np.dtype([("x", "<f8"), ("y", "<f8"), ("z", "<f8")])
    dt = np.dtype([("r", pos), ("u", pos), ("E", "<f8"), ("time", "<f8"), ("wgt", "<f8"),
                   ("delayed_group", "<i4"), ("surf_id", "<i4"), ("particle", "<i4")])
    bank = np.zeros(n, dtype=dt)
    bank["E"] = np.arange(n) + 1.0
    bank["wgt"] = 1.0
    bank["r"]["z"] = np.linspace(-1, 1, n)
    with h5py.File(path, "w") as f:
        f.attrs["filetype"] = np.bytes_(b"source")
        f.create_dataset("source_bank", data=bank)
    return bank


def test_source_round_trip(tmp_path):
    bank = _v015_source(tmp_path / "a.h5")
    gt.source_to_v013(tmp_path / "a.h5", tmp_path / "b.h5")
    with h5py.File(tmp_path / "b.h5") as f:
        b = f["source_bank"][()]
        assert "time" not in b.dtype.names
        assert f.attrs["filetype"] == b"source"
    gt.source_to_v015(tmp_path / "b.h5", tmp_path / "c.h5")
    with h5py.File(tmp_path / "c.h5") as f:
        c = f["source_bank"][()]
    assert c.dtype.names == bank.dtype.names
    for n in ("E", "wgt", "particle"):
        assert np.array_equal(c[n], bank[n])
    assert np.array_equal(c["r"]["z"], bank["r"]["z"])
    assert not c["time"].any()


def test_submit_without_worker_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(gt, "repo_root", lambda: tmp_path)
    with pytest.raises(gt.GPUUnavailable):
        gt.submit(tmp_path, tmp_path / "spool")


def test_worker_alive_reads_heartbeat(tmp_path, monkeypatch):
    import time
    (tmp_path / "queue").mkdir()
    hb = tmp_path / gt.HEARTBEAT
    hb.write_text(json.dumps({"time": time.time(), "cards": 2}))
    assert gt.worker_alive(tmp_path)
    hb.write_text(json.dumps({"time": time.time() - 3600, "cards": 2}))
    assert not gt.worker_alive(tmp_path)


def test_worker_alive_reads_any_host(tmp_path):
    import time
    d = tmp_path / gt.HEARTBEAT_DIR
    d.mkdir(parents=True)
    (d / "compute2.json").write_text(json.dumps({"time": time.time() - 3600, "cards": 2}))
    assert not gt.worker_alive(tmp_path)
    (d / "compute1.json").write_text(json.dumps({"time": time.time(), "cards": 2}))
    assert gt.worker_alive(tmp_path)


class _FakeModel:
    def __init__(self, tag, gpu):
        self.tag, self.gpu = tag, gpu

    def export_to_xml(self, directory):
        from pathlib import Path
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / "tag").write_text(self.tag)

    def run(self, cwd):
        return f"{cwd}/{self.tag}"


def test_run_keffs_parallel_gpu_with_cpu_fallback(tmp_path, monkeypatch):
    import types
    import openmc

    built = []

    def job(tag):
        def build(gpu):
            built.append((tag, gpu))
            return _FakeModel(tag, gpu)
        return (tmp_path / tag, build)

    def fake_submit(xml, spool, **kw):
        tag = (xml / "tag").read_text()
        if tag == "bad":
            raise gt.GPUUnavailable("boom")
        return {"k": 1.0 + len(tag) / 100, "k_sd": 1e-4, "card": "0000:79:00.0"}

    class FakeSP:
        def __init__(self, path):
            self.keff = types.SimpleNamespace(n=0.99, s=2e-4)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(gt, "worker_alive", lambda root=None: True)
    monkeypatch.setattr(gt, "submit", fake_submit)
    monkeypatch.setattr(openmc, "StatePoint", FakeSP)

    res = gt.run_keffs([job("a"), job("bad"), job("ccc")], "gpu", spool=tmp_path / "spool")
    assert [r["backend"] for r in res] == ["gpu:0000:79:00.0", "cpu", "gpu:0000:79:00.0"]
    assert res[0]["k"] == pytest.approx(1.01) and res[2]["k"] == pytest.approx(1.03)
    assert res[1] == {"k": 0.99, "k_sd": 2e-4, "backend": "cpu"}
    assert ("bad", False) in built and ("a", False) not in built


def test_run_keffs_no_worker_goes_to_cpu(tmp_path, monkeypatch):
    import types
    import openmc

    class FakeSP:
        def __init__(self, path):
            self.keff = types.SimpleNamespace(n=1.0, s=1e-4)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(gt, "worker_alive", lambda root=None: False)
    monkeypatch.setattr(openmc, "StatePoint", FakeSP)
    gpu_calls = []
    res = gt.run_keffs([(tmp_path / "x", lambda gpu: gpu_calls.append(gpu) or _FakeModel("x", gpu))],
                       "gpu", spool=tmp_path / "spool")
    assert res[0]["backend"] == "cpu" and gpu_calls == [False]


def test_strict_retries_then_raises_without_cpu_fallback(monkeypatch, tmp_path):
    from fuel_cycle import gpu_transport as gt
    calls = []

    def fail(*a, **k):
        calls.append(1)
        raise gt.GPUUnavailable("GPU job x failed (exit 1)")

    monkeypatch.setattr(gt, "submit_once", fail)
    monkeypatch.setattr(gt, "worker_alive", lambda *a: True)
    monkeypatch.setattr(gt, "STRICT", True)
    with pytest.raises(gt.GPUStrictError):
        gt.submit(tmp_path, tmp_path)
    assert len(calls) == gt.STRICT_RETRIES + 1
    assert not issubclass(gt.GPUStrictError, gt.GPUUnavailable)   # callers' CPU fallbacks don't catch it


def test_strict_not_convertible_is_not_retried(monkeypatch, tmp_path):
    from fuel_cycle import gpu_transport as gt
    calls = []

    def fail(*a, **k):
        calls.append(1)
        raise gt.GPUUnavailable("model not convertible for the GPU fork: x")

    monkeypatch.setattr(gt, "submit_once", fail)
    monkeypatch.setattr(gt, "worker_alive", lambda *a: True)
    monkeypatch.setattr(gt, "STRICT", True)
    with pytest.raises(gt.GPUStrictError):
        gt.submit(tmp_path, tmp_path)
    assert len(calls) == 1


def test_non_strict_still_raises_unavailable(monkeypatch, tmp_path):
    from fuel_cycle import gpu_transport as gt

    def fail(*a, **k):
        raise gt.GPUUnavailable("GPU job x failed (exit 1)")

    monkeypatch.setattr(gt, "submit_once", fail)
    monkeypatch.setattr(gt, "STRICT", False)
    with pytest.raises(gt.GPUUnavailable):
        gt.submit(tmp_path, tmp_path)
