"""monitoring/run_results.py: verdicts match the status dashboard, caching, loading checks."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "monitoring")]
import job_progress  # noqa: E402
import run_results as rr  # noqa: E402
import status_dashboard as sd  # noqa: E402


def make(root: Path, cycles: int = 2):
    run = root / "runs" / "prism_x__cycles"
    run.mkdir(parents=True, exist_ok=True)
    recs = [dict(cycle=c, boec_keff=1.03, boec_keff_unc=1e-4, eoec_keff=1.01, eoec_keff_unc=1e-4,
                 conversion_ratio=0.9, tru_mass_kg=1.0) for c in range(cycles)]
    (run / "cycle_state.json").write_text(json.dumps(dict(cycle_records=recs, current_cycle=cycles)))
    (run / "run_config.json").write_text(json.dumps(dict(target_cycles=3, timesteps_days=[1], k_target=1.03)))
    (root / "missions.json").write_text(json.dumps({"missions": [
        {"id": "x", "loadout": "core_loadouts/prism_x.json", "targets": {"cr": 0.9}}]}))
    return run


def test_verdicts_records_and_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(sd, "jobs", lambda: [])
    run = make(tmp_path)
    res = rr.Results(tmp_path, job_progress.Progress(tmp_path))
    s = res.samples([])
    got = {x[2]["test"]: x[1] for x in s if x[0] == "prism_run_test"}
    want = {t: rr.CODES[v] for t, v, _ in sd.tests(sd.run_info(run, None), {"cr": 0.9})}
    assert got == want and got["T1.4"] == 1
    rec = {(x[2]["cycle"], x[2]["field"]): x[1] for x in s if x[0] == "prism_run_record"}
    assert rec[1, "boec_keff"] == 1.03 and rec[1, "cr_target"] == 0.9
    make(tmp_path, cycles=3)                                   # new cycle: re-read despite the cache
    import os
    os.utime(run / "cycle_state.json", (1, 1))
    assert ("prism_run_cycles_done", 3) in [x[:2] for x in res.samples([])]


def test_loading_check_states(tmp_path):
    p = tmp_path / "runs" / "loading_check__a__gpu" / "check.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"stuck_rod": {"margin_pcm": 500.0}}))
    s = rr.check_samples(p, True)
    assert s[0][2] == {"check": "a__gpu", "state": "running", "fuel": "smeared"}
    assert ("prism_check_value", 500.0, {"check": "a__gpu", "field": "stuck_rod_margin_pcm"}) in [x[:3] for x in s]
    p.write_text(json.dumps({"k_t": {"days": [0, 5], "k": [1.1, 1.0]}, "analysis": {
        "k_boc_out": 1.1, "by_length": [{"days": 365.0, "k_eoc": 1.0, "eoc_ok": True}]}}))
    s = rr.check_samples(p, False)
    assert s[0][2]["state"] == "done"
    assert [x[1] for x in s if x[0] == "prism_check_k"] == [1.1, 1.0]
    assert ("prism_check_length", 1.0, {"check": "a__gpu", "days": "365", "field": "eoc_ok"}) in [x[:3] for x in s]
