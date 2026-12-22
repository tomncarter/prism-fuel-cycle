"""monitoring/prism_exporter.py: history counting from OpenMC batch lines, ownership, persistence."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("prism_exporter", ROOT / "monitoring" / "prism_exporter.py")
pe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pe)

BATCH = "{:>9d}/1    1.00100\n"


def _gpu_job(run: Path, name: str, host: str, particles: int = 1000) -> Path:
    job = run / "gpu_spool" / name
    job.mkdir(parents=True)
    (job / "settings.xml").write_text(f"<settings><particles>{particles}</particles><batches>10</batches></settings>")
    (job / "claim").write_text(json.dumps({"card": "0000:79:00.0", "host": host}))
    (job / "openmc.log").write_text(" Bat./Gen.      k\n")
    return job


def _append(log: Path, text: str) -> None:
    with open(log, "a") as f:
        f.write(text)


def test_counts_batches_once_and_only_own_host(tmp_path):
    run = tmp_path / "runs" / "r1"
    mine = _gpu_job(run, "a", "h1", 1000)
    other = _gpu_job(run, "b", "h2", 5000)
    c = pe.HistoryCounter("h1", tmp_path / "state")
    _append(mine / "openmc.log", "".join(BATCH.format(i) for i in (1, 2, 3)))
    _append(other / "openmc.log", BATCH.format(1))
    c.poll([run], [])
    assert c.totals == {"gpu/solve": 3000}
    c.poll([run], [])                                   # nothing new: no double count
    assert c.totals == {"gpu/solve": 3000}
    _append(mine / "openmc.log", BATCH.format(4) + "      5/1    1.0")   # partial line waits
    c.poll([run], [])
    assert c.totals == {"gpu/solve": 4000}
    assert c.running and c.running[0]["batches"] == 4


def test_finish_rates_and_restart(tmp_path):
    run = tmp_path / "runs" / "r1"
    job = _gpu_job(run, "a", "h1", 1000)
    state = tmp_path / "state"
    c = pe.HistoryCounter("h1", state)
    _append(job / "openmc.log", "".join(BATCH.format(i) for i in (1, 2)))
    c.poll([run], [])
    c.save()
    c2 = pe.HistoryCounter("h1", state)                 # restart mid-solve: offsets kept
    _append(job / "openmc.log", BATCH.format(3) + " Calculation Rate (active)   = 1.5e+05 particles/second\n")
    c2.poll([run], [])
    assert c2.totals == {"gpu/solve": 3000}
    assert c2.transports == {"gpu/solve": 1}
    assert c2.last_rate["0000:79:00.0"]["active"] == 1.5e5
    m = pe.Metrics()
    c2.emit(m)
    assert 'prism_histories_total{host="h1",backend="gpu",kind="solve"} 3000' in m.text()


def test_axial_companion_owned_by_matching_jobq_job(tmp_path):
    run = tmp_path / "runs" / "r1"
    ax = run / "cycle_000" / "gpu_deplete" / "axial_n001"
    ax.mkdir(parents=True)
    (ax / "settings.xml").write_text("<particles>100</particles>")
    (ax / "openmc.log").write_text(BATCH.format(1) + BATCH.format(2))
    (run / "run_config.json").write_text(json.dumps({"argv": ["x.json", "--pins"]}))
    jobs = [{"state": "running", "host": "h1", "argv": ["python", "-m", "fuel_cycle.cycle_runner", "x.json", "--pins"]}]
    c = pe.HistoryCounter("h1", tmp_path / "state")
    c.poll([run], jobs)
    assert c.totals == {"cpu/axial": 200}
    c2 = pe.HistoryCounter("h2", tmp_path / "state2")
    c2.poll([run], jobs)
    assert c2.totals == {}


def test_job_dir_removed_counts_transport(tmp_path):
    import shutil
    run = tmp_path / "runs" / "r1"
    job = _gpu_job(run, "a", "h1")
    c = pe.HistoryCounter("h1", tmp_path / "state")
    _append(job / "openmc.log", BATCH.format(1))
    c.poll([run], [])
    shutil.rmtree(job)
    c.poll([run], [])
    assert c.transports == {"gpu/solve": 1} and not c.logs
