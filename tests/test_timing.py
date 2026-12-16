"""cycle_NNN/timing.json: phases, search transports and per-step records."""
import json
import types

from fuel_cycle.cycle_runner import CycleRunner


def _runner(tmp_path):
    r = CycleRunner("core_loadouts/prism_breakeven_k103.json", str(tmp_path / "run"))
    r._axial = types.SimpleNamespace(axial_zones=5)
    r.cfg.cycle_length_days = 700.0
    return r


def test_timing_record_round_trip(tmp_path):
    r = _runner(tmp_path)
    cycle_dir = tmp_path / "cycle_000"
    cycle_dir.mkdir()
    r._start_timing(0, str(cycle_dir))
    with r._timed("build"):
        pass
    with r._timed("depletion"):
        pass
    with r._timed("depletion"):
        pass
    r._write_timing(str(cycle_dir))
    t = json.loads((cycle_dir / "timing.json").read_text())
    assert t["cycle"] == 0 and t["axial_zones"] == 5 and not t["resumed"]
    assert t["phases"]["depletion"]["count"] == 2 and t["phases"]["build"]["count"] == 1
    assert t["wall_s"] >= 0 and "t0" not in t
    assert t["profile"] == r.cfg.profile and t["n_steps"] == len(r.cfg.timesteps)


def test_search_transports_are_recorded_with_their_kind(tmp_path, monkeypatch):
    r = _runner(tmp_path)
    (tmp_path / "c").mkdir()
    r._start_timing(1, str(tmp_path / "c"))

    def fake(self, in_core, mats, rods, workdir):
        self._last_search_backend, self._last_search_warm = "gpu:0000:79:00.0", True
        return 1.0, 1e-4, True

    monkeypatch.setattr(CycleRunner, "_search_keff_inner", fake)
    r._search_kind = "rod"
    r._search_keff({}, {}, {}, tmp_path / "w")
    r._search_kind = "reload"
    r._search_keff({}, {}, {}, tmp_path / "w")
    s = r._timing["searches"]
    assert [x["kind"] for x in s] == ["rod", "reload"]
    assert s[0]["backend"].startswith("gpu") and s[0]["warm"] is True


def test_no_record_outside_a_cycle(tmp_path, monkeypatch):
    r = _runner(tmp_path)
    monkeypatch.setattr(CycleRunner, "_search_keff_inner",
                        lambda self, *a: (1.0, 1e-4, False))
    assert r._search_keff({}, {}, {}, tmp_path / "w")[0] == 1.0   # loading_search etc.: no cycle
