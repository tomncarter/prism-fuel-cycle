"""Two gpuq workers racing for one job: the loser must leave the winner's claim alone (2026-12-24)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gpuq  # noqa: E402

CARDS = [dict(pci="0000:01:00.0", render="/dev/null", node=0, cpus="0")]


def _setup(tmp_path, monkeypatch, start_ok=True):
    job = tmp_path / "runs" / "r" / "gpu_spool" / "j1"
    job.mkdir(parents=True)
    (job / "job.json").write_text("{}")
    started = []
    monkeypatch.setattr(gpuq, "ROOT", tmp_path)
    monkeypatch.setattr(gpuq, "HOST", "loser")
    monkeypatch.setattr(gpuq, "heartbeats", lambda: {})
    monkeypatch.setattr(gpuq, "running_containers", lambda: set())
    monkeypatch.setattr(gpuq, "start", lambda j, use: started.append(j.name) or start_ok)
    return job, started


def test_lost_race_keeps_the_winners_claim(tmp_path, monkeypatch):
    job, started = _setup(tmp_path, monkeypatch)
    real = gpuq._claim

    def race(j, use):   # the other host claims between our scan and our attempt
        (j / "claim").write_text(json.dumps({"card": "x", "time": 0, "host": "winner"}))
        return real(j, use)

    monkeypatch.setattr(gpuq, "_claim", race)
    assert gpuq.step(CARDS) == {}
    assert started == []
    assert json.loads((job / "claim").read_text())["host"] == "winner"


def test_failed_start_releases_our_claim(tmp_path, monkeypatch):
    job, started = _setup(tmp_path, monkeypatch, start_ok=False)
    assert gpuq.step(CARDS) == {}
    assert started == ["j1"] and not (job / "claim").exists()


def test_free_job_is_started(tmp_path, monkeypatch):
    job, started = _setup(tmp_path, monkeypatch)
    assert gpuq.step(CARDS) == {"0000:01:00.0": "j1"}
    assert json.loads((job / "claim").read_text())["host"] == "loser"
