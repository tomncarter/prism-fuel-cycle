"""monitoring/job_progress.py: run lookup, time left of running jobs, start times of queued ones."""
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("job_progress", ROOT / "monitoring" / "job_progress.py")
jp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jp)

T0 = 1_800_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def job(i, argv=(), state="running", **kw):
    return dict(id=i, name=f"j{i}", argv=["python", *argv], state=state, gpu=True, host="h1", node_used=0,
                backend="local", started_at=iso(T0) if state != "queued" else None, **kw)


def check_job(i=1, **kw):
    return job(i, ["-m", "fuel_cycle.loading_check", "run", "core_loadouts/a.json", "--lengths", "100,150"], **kw)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "core_loadouts").mkdir()
    (tmp_path / "core_loadouts" / "a.json").write_text(json.dumps({"cycle_length_days": 100}))
    (tmp_path / "queue" / "hosts").mkdir(parents=True)
    (tmp_path / "queue" / "hosts" / "h1.json").write_text(json.dumps({"host": "h1", "time": T0, "nodes": [0, 1]}))
    (tmp_path / "runs").mkdir()
    return tmp_path


def seeds(root, times):
    run = root / "runs" / "loading_check__a__gpu"
    run.mkdir(exist_ok=True)
    (run / "seeds.jsonl").write_text('{"base": 1}\n' + "".join(
        json.dumps({"kind": k, "time": iso(T0 + t)}) + "\n" for k, t in times))


def test_step_rule_matches_cycle_runner():
    import status_dashboard as sd
    for days in (20, 30, 31, 90, 91, 365, 700, 912, 1400, 1580):
        assert jp.n_steps(days) == len(sd._default_timesteps(days)), days


def test_loading_check_counts_solves_at_its_own_pace(root):
    # 150 d = 4 steps = 9 solves; cold first solve 50 s, then 100 s each; the 4th started 40 s ago
    seeds(root, [("search", 0), ("depletion", 10), ("depletion", 60), ("depletion", 160), ("depletion", 260)])
    r = jp.Progress(root).rows([check_job()], now=T0 + 300)[0]
    assert (r["phase"], r["done"], r["total"]) == ("depletion", 3, 9)
    assert r["left"] == pytest.approx(6 * 100 - 40)
    assert r["basis"] == "this job's solves"


def test_early_job_uses_history_or_nothing(root):
    seeds(root, [("stuck_rod", 5)])
    r = jp.Progress(root).rows([check_job()], now=T0 + 10)[0]
    assert r["phase"] == "stuck rod" and r["left"] is None and r["basis"] == "no estimate"
    old = check_job(9, state="done", ended_at=iso(T0 + 900))        # 900 s for 9 solves
    r = jp.Progress(root).rows([old, check_job()], now=T0 + 10)[0]
    assert r["left"] == pytest.approx(900) and r["basis"] == "similar jobs"


def test_past_its_estimate_is_not_zero(root):
    old = job(1, ["bench/x.py"], state="done", ended_at=iso(T0 + 100))
    r = jp.Progress(root).rows([old, job(2, ["bench/x.py"])], now=T0 + 500)[0]
    assert r["left"] is None and r["basis"] == "longer than similar jobs"


def test_cycle_run_found_by_argv_and_timed_by_its_cycles(root):
    argv = ["a.json", "--profile", "burnup", "--cycles", "4"]
    run = root / "runs" / "a__cycles__gpudep__burnup"              # not the name jobq predicts
    for c in (0, 1):
        (run / f"cycle_00{c}").mkdir(parents=True)
    (run / "run_config.json").write_text(json.dumps(
        {"argv": argv, "target_cycles": 4, "timesteps_days": [1] * 10, "first_cycle_timesteps_days": [1] * 5}))
    (run / "cycle_state.json").write_text(json.dumps({"current_cycle": 1}))
    (run / "cycle_000" / "timing.json").write_text(json.dumps({"wall_s": 500, "n_steps": 5}))
    for i in range(3):
        f = run / "cycle_001" / f"openmc_simulation_n{i}.h5"
        f.touch()
        os.utime(f, (T0 + i, T0 + i))
    j = job(1, ["-m", "fuel_cycle.cycle_runner", *argv], run_dir="a__cycles__burnup")
    r = jp.Progress(root).rows([j], now=T0 + 10)[0]
    assert (r["done"], r["total"]) == (7.5, 35)
    assert r["left"] == pytest.approx(27.5 * 100) and r["phase"].startswith("cycle 2/4")


def row(i, left=None, duration=None, state="queued", gpu=True, node="any", host=None, used=None, **kw):
    return dict(id=i, state=state, left=left, duration=duration, start_in=None, blocked=False,
                job=dict(id=i, gpu=gpu, node=node, host=host, node_used=used, **kw))


def test_simulate_shares_nodes_and_follows_dependencies():
    rows = [row(1, left=100, state="running", host="h1", used=0), row(2, left=50, state="running", host="h1", used=1),
            row(3, duration=10, gpu=False),             # needs a whole node: node 1 at 50
            row(4, duration=30),                        # shares node 0 now
            row(5, duration=5, after=[3]), row(6)]
    jp.simulate(rows, {"h1": [0, 1]})
    got = {r["id"]: (r["start_in"], r["left"]) for r in rows}
    assert got[4][1] == got[4][0] + 30
    assert got[3][1] == got[3][0] + 10
    assert got[5][0] >= got[3][1]
    assert got[6][1] is None                            # started, but nobody knows for how long
    rows = [row(1, left=100, state="running", host="h1", used=0, gpu=False), row(2, duration=10, node="0")]
    jp.simulate(rows, {"h1": [0, 1]})
    assert (rows[1]["start_in"], rows[1]["left"]) == (100, 110)


def test_unknown_running_job_blocks_only_its_node():
    rows = [row(1, state="running", host="h1", used=0, gpu=False), row(2, duration=10, node="0"), row(3, duration=10)]
    jp.simulate(rows, {"h1": [0, 1]})
    assert rows[1]["start_in"] is None and rows[1]["left"] is None
    assert rows[2]["start_in"] == 0


def test_failed_dependency_and_hold_have_no_start(root):
    jobs = [job(1, ["x.py"], state="failed"), job(2, ["x.py"], state="queued", after=[1]),
            job(3, ["x.py"], state="held")]
    rows = {r["id"]: r for r in jp.Progress(root).rows(jobs, now=T0)}
    assert rows[2]["phase"] == "blocked: #1 did not finish" and rows[2]["start_in"] is None
    assert rows[3]["phase"] == "held" and rows[3]["start_in"] is None
