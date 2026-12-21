"""jobq.py scheduler: node assignment, dependencies, run-dir guard, pause, cloud target."""
import argparse

import pytest

import jobq


class FakeBackend(jobq.LocalBackend):
    def __init__(self, nodes=(0, 1), docker_nodes=(), docker_dirs=()):
        super().__init__(nodes)
        self.docker_nodes, self.docker_dirs = set(docker_nodes), set(docker_dirs)
        self.exits = {}          # job id -> exit code once "finished"

    def busy(self, doc):
        used, dirs = {n: jobq.NODE_UNITS for n in self.docker_nodes}, set(self.docker_dirs)
        for j in doc["jobs"]:
            if j["state"] == "running":
                used[j["node_used"]] = used.get(j["node_used"], 0) + jobq.units(j)
                dirs.add(j.get("run_dir"))
        return used, dirs

    def launch(self, job, node):
        job.update(state="running", backend="local", node_used=node, pid=0)

    def poll(self, job):
        if job["id"] in self.exits:
            rc = self.exits[job["id"]]
            job.update(state="done" if rc == 0 else "failed", exit_code=rc, ended_at=jobq.now())


@pytest.fixture(autouse=True)
def qdir(tmp_path, monkeypatch):
    monkeypatch.setattr(jobq, "QDIR", tmp_path)
    monkeypatch.setattr(jobq, "QFILE", tmp_path / "queue.json")
    monkeypatch.setattr(jobq, "JOBDIR", tmp_path / "jobs")
    monkeypatch.setattr(jobq, "PAUSED", tmp_path / "PAUSED")


def add(*argv, **kw):
    a = argparse.Namespace(name=None, node="any", after=None, threads=None, reserve_cores=None,
                           target="local", top=False, hold=False, host=None, argv=["--", *argv])
    vars(a).update(kw)
    jobq.cmd_add(a)
    return jobq.load()["jobs"][-1]["id"]


def states():
    return {j["id"]: (j["state"], j.get("node_used")) for j in jobq.load()["jobs"]}


CR = ["python", "-m", "fuel_cycle.cycle_runner"]


def test_fills_free_nodes_in_order():
    a, b, c = (add(*CR, f"core_loadouts/x{i}.json") for i in range(3))
    be = FakeBackend()
    jobq.tick(be, log=lambda s: None)
    s = states()
    assert s[a] == ("running", 0) and s[b] == ("running", 1) and s[c][0] == "queued"
    be.exits[a] = 0
    jobq.tick(be, log=lambda s: None)
    s = states()
    assert s[a][0] == "done" and s[c] == ("running", 0)


def test_respects_manual_containers_and_pinned_nodes():
    a = add("python", "build_prism_core.py", "x.json", node="1")
    b = add("python", "build_prism_core.py", "y.json")
    jobq.tick(FakeBackend(docker_nodes={1}), log=lambda s: None)
    s = states()
    assert s[a][0] == "queued"          # wants node 1, which a hand-started job holds
    assert s[b] == ("running", 0)       # later job takes the free node


def test_dependencies_and_failure():
    a = add("python", "a.py")
    b = add("python", "b.py", after=str(a))
    be = FakeBackend(nodes=(0,))
    jobq.tick(be, log=lambda s: None)
    assert states()[b][0] == "queued"
    be.exits[a] = 1
    jobq.tick(be, log=lambda s: None)
    doc = jobq.load()
    assert states()[a][0] == "failed" and states()[b][0] == "queued"
    assert "did not finish" in jobq.blocked_reason(jobq.find(doc, b), doc)


def test_run_dir_guard():
    add(*CR, "core_loadouts/prism_breeder_k103.json", "--pins")
    run_dir = jobq.load()["jobs"][0]["run_dir"]
    assert run_dir and run_dir.startswith("prism_breeder_k103__cycles")
    jobq.tick(FakeBackend(docker_dirs={run_dir}), log=lambda s: None)
    assert states()[1][0] == "queued"   # a container is already writing that run dir


def test_pause_hold_and_cloud():
    a = add("python", "a.py", hold=True)
    b = add("python", "b.py", target="cloud")
    jobq.PAUSED.touch()
    c = add("python", "c.py")
    jobq.tick(FakeBackend(), log=lambda s: None)
    assert states()[c][0] == "queued"
    jobq.PAUSED.unlink()
    jobq.tick(FakeBackend(), log=lambda s: None)
    s = states()
    assert s[a][0] == "held" and s[b][0] == "queued" and s[c][0] == "running"


class FakeCloud(jobq.CloudBackend):
    def __init__(self, max_vms=1):
        super().__init__(max_vms)
        self.outcome = {}        # job id -> exit code, or "preempt"

    def launch(self, job):
        job.update(state="running", backend="cloud", node_used="cloud", instance=f"vm{job['id']}",
                   zone="z", attempt=job.get("attempt", 0) + 1, started_at=jobq.now(), note=None)

    def poll(self, job):
        out = self.outcome.pop(job["id"], None)
        if out == "preempt":
            job.update(state="queued", preemptions=job.get("preemptions", 0) + 1, note="preempted")
        elif out is not None:
            job.update(state="done" if out == 0 else "failed", exit_code=out, ended_at=jobq.now())


def test_cloud_slots_and_run_dir_across_backends():
    a = add("python", "a.py", target="cloud")
    b = add("python", "b.py", target="cloud")
    c = add(*CR, "core_loadouts/prism_breeder_k103.json", target="cloud")
    d = add(*CR, "core_loadouts/prism_breeder_k103.json")      # same run dir, local
    local, cloud = FakeBackend(nodes=(0,)), FakeCloud(max_vms=1)
    jobq.tick([local, cloud], log=lambda s: None)
    s = states()
    assert s[a] == ("running", "cloud") and s[b][0] == "queued"   # one VM slot
    assert s[d] == ("running", 0)
    cloud.outcome[a] = "preempt"
    jobq.tick([local, cloud], log=lambda s: None)
    s = states()
    assert s[a] == ("running", "cloud")                          # requeued, first in line again
    assert jobq.find(jobq.load(), a)["attempt"] == 2
    cloud.outcome[a] = 0
    jobq.tick([local, cloud], log=lambda s: None)
    s = states()
    assert s[a][0] == "done" and s[b] == ("running", "cloud")
    cloud.outcome[b] = 0
    jobq.tick([local, cloud], log=lambda s: None)
    assert states()[c][0] == "queued"     # local job #d is writing that run dir


def test_vm_script_renders():
    job = {"id": 7, "argv": ["python", "-m", "x", "a b.json"]}
    s = jobq.VM_SCRIPT.replace("@@ARGV@@", __import__("shlex").join(job["argv"]))
    assert "'a b.json'" in s and s.startswith("#!/bin/bash")


def test_dashboard_run_dir_rods_suffix():
    from status_dashboard import _cycle_run_dir
    base = ["python", "-m", "fuel_cycle.cycle_runner", "core_loadouts/prism_unf_recycle_k103_rods.json",
            "--profile", "cycle"]
    assert _cycle_run_dir(base) == "prism_unf_recycle_k103_rods__cycles__sh-low_leakage__rods__cycle"
    assert _cycle_run_dir(base + ["--no-rods"]) == "prism_unf_recycle_k103_rods__cycles__sh-low_leakage__cycle"
    plain = ["python", "-m", "fuel_cycle.cycle_runner", "core_loadouts/prism_unf_recycle_k103.json", "--rods"]
    assert _cycle_run_dir(plain) == "prism_unf_recycle_k103__cycles__rods"


def test_dashboard_add_form_rejects_bad_fields(monkeypatch):
    import status_dashboard as d
    called = []
    monkeypatch.setattr(d, "_jobq", lambda *a: called.append(a))
    lo = "prism_unf_recycle_k103_rods.json"
    for form in ({"loadout": ["../etc/passwd"], "profile": ["cycle"]},
                 {"loadout": [lo], "profile": ["cycle; rm"]},
                 {"loadout": [lo], "profile": ["cycle"], "k_target": ["7"]},
                 {"loadout": [lo], "profile": ["cycle"], "name": ["x y"]},
                 {"loadout": [lo], "profile": ["cycle"], "after": ["1;2"]}):
        ok, _ = d.add_job(form)
        assert not ok
    assert called == []


def test_dashboard_add_form_builds_command(monkeypatch):
    import subprocess
    import status_dashboard as d
    seen = []
    monkeypatch.setattr(d, "_jobq", lambda *a: seen.append(a) or subprocess.CompletedProcess(a, 0, "#9 x queued", ""))
    ok, _ = d.add_job({"loadout": ["prism_breeder_k103_rods.json"], "profile": ["cycle"], "cycles": ["5"],
                       "rods": ["on"], "node": ["1"], "hold": ["1"]})
    assert ok
    args = seen[0]
    sep = args.index("--")
    assert args[:sep] == ("add", "--node", "1", "--target", "local", "--hold")
    assert args[sep + 1:] == ("python", "-m", "fuel_cycle.cycle_runner", "core_loadouts/prism_breeder_k103_rods.json",
                              "--profile", "cycle", "--cycles", "5", "--rods")


def test_remove_and_restart(capsys):
    a = add(*CR, "core_loadouts/x0.json")
    b = add(*CR, "core_loadouts/x1.json", after=str(a))
    c = add(*CR, "core_loadouts/x2.json")
    jobq.cmd_cancel(argparse.Namespace(id=a, kill=False))
    jobq.cmd_cancel(argparse.Namespace(id=c, kill=False))
    # a waiting job (#b) still depends on #a, so only #c goes; running/queued jobs are refused
    with pytest.raises(SystemExit):
        jobq.cmd_remove(argparse.Namespace(ids=[b], cancelled=False, failed=False, done=False))
    jobq.cmd_remove(argparse.Namespace(ids=[], cancelled=True, failed=False, done=False))
    assert set(states()) == {a, b}
    # restart: new job replaces #a, and #b now waits on the new one
    jobq.cmd_retry(argparse.Namespace(id=a, replace=True))
    doc = jobq.load()
    new = doc["jobs"][-1]
    assert a not in states() and new["state"] == "queued" and new["retry_of"] == a
    assert jobq.find(doc, b)["after"] == [new["id"]]
    be = FakeBackend()
    jobq.tick(be, log=lambda s: None)
    assert states()[new["id"]][0] == "running" and states()[b][0] == "queued"
    # plain retry keeps the old entry
    jobq.cmd_cancel(argparse.Namespace(id=b, kill=False))
    jobq.cmd_retry(argparse.Namespace(id=b))
    assert states()[b][0] == "cancelled"


def test_dashboard_queue_buttons(monkeypatch):
    import status_dashboard as sd
    monkeypatch.setattr(sd, "CONTROL_TOKEN", "t")
    a = add(*CR, "core_loadouts/x0.json")
    jobq.cmd_cancel(argparse.Namespace(id=a, kill=False))
    doc = jobq.load()
    doc["jobs"][0]["ended_at"] = "2020-01-01T00:00:00+00:00"     # older than 24 h: still listed
    html = sd.queue_section(doc)
    assert 'action="/restart"' in html and 'action="/remove"' in html and "Remove 1 cancelled" in html
    monkeypatch.setattr(sd, "CONTROL_TOKEN", None)
    assert "Queue empty" in sd.queue_section(doc)
    assert sd.queue_action("restart", "abc")[0] is False


def test_gpu_jobs_pair_up_on_a_node():
    g = [add(*CR, f"core_loadouts/x{i}.json", "--depletion-backend", "gpu") for i in range(5)]
    c = add("python", "build_prism_core.py", "x.json")
    be = FakeBackend()
    jobq.tick(be, log=lambda s: None)
    s = states()
    assert [s[i] for i in g[:4]] == [("running", 0), ("running", 0), ("running", 1), ("running", 1)]
    assert s[g[4]][0] == "queued" and s[c][0] == "queued"
    be.exits[g[0]] = be.exits[g[1]] = 0
    jobq.tick(be, log=lambda s: None)
    s = states()
    assert s[g[4]] == ("running", 0) and s[c][0] == "queued"     # CPU job needs a whole node


def test_cpu_job_keeps_whole_node_and_hand_started_containers_count_full():
    c = add("python", "build_prism_core.py", "x.json")
    g = add(*CR, "core_loadouts/x.json", "--depletion-backend", "gpu")
    jobq.tick(FakeBackend(docker_nodes={1}), log=lambda s: None)
    s = states()
    assert s[c] == ("running", 0) and s[g][0] == "queued"


@pytest.mark.parametrize("argv,gpu", [
    (CR + ["core_loadouts/x.json", "--depletion-backend", "gpu"], True),
    (CR + ["core_loadouts/x.json", "--depletion-backend=cpu"], False),
    (["python", "-m", "fuel_cycle.loading_check", "run", "core_loadouts/x.json"], True),
    (["python", "-m", "fuel_cycle.loading_check", "run", "x.json", "--backend", "cpu"], False),
    (["python", "-m", "fuel_cycle.rod_worth", "x.json", "--backend", "gpu"], True),
    (["python", "-m", "fuel_cycle.rod_worth", "x.json"], False),
    (["python", "build_prism_core.py", "x.json"], False),
])
def test_gpu_job_detection(argv, gpu):
    assert jobq.gpu_job(argv) is gpu


def test_gpu_job_from_loadout_and_override(tmp_path, monkeypatch):
    lo = tmp_path / "lo.json"
    lo.write_text('{"fuel_cycle": {"depletion_backend": "gpu"}}')
    monkeypatch.setattr(jobq, "ROOT", tmp_path)
    assert jobq.gpu_job(CR + ["lo.json"])
    j = add(*CR, "lo.json", gpu=False)
    assert jobq.load()["jobs"][-1]["gpu"] is False and j


def _as_host(monkeypatch, host):
    monkeypatch.setattr(jobq, "HOST", host)


class HostBackend(FakeBackend):
    """FakeBackend that, like LocalBackend, counts only this host's running jobs and records host."""
    def busy(self, doc):
        used = {n: jobq.NODE_UNITS for n in self.docker_nodes}
        for j in doc["jobs"]:
            if j["state"] == "running" and jobq.mine(j):
                used[j["node_used"]] = used.get(j["node_used"], 0) + jobq.units(j)
        return used, set()

    def launch(self, job, node):
        job.update(state="running", backend="local", host=jobq.HOST, node_used=node, pid=0)

    def kill(self, job):
        self.killed = job["id"]


def test_two_hosts_share_the_queue(monkeypatch):
    ids = [add("python", "build_prism_core.py", f"x{i}.json") for i in range(3)]
    pinned = add("python", "build_prism_core.py", "y.json", host="c1")
    _as_host(monkeypatch, "c2")
    c2 = HostBackend()
    jobq.tick(c2, log=lambda s: None)
    doc = jobq.load()
    run = {j["id"]: j.get("host") for j in doc["jobs"] if j["state"] == "running"}
    assert run == {ids[0]: "c2", ids[1]: "c2"}          # c2's two nodes; the pinned job waits for c1
    _as_host(monkeypatch, "c1")
    c1 = HostBackend()
    c1.exits = {ids[0]: 0}                               # c1 must not poll c2's jobs
    jobq.tick(c1, log=lambda s: None)
    s = {j["id"]: (j["state"], j.get("host"), j.get("node_used")) for j in jobq.load()["jobs"]}
    assert s[ids[0]] == ("running", "c2", 0)
    assert s[pinned][1] == "c1" and s[ids[2]][1] == "c1" and s[pinned][0] == s[ids[2]][0] == "running"
    assert set(jobq.heartbeats()) == {"c1", "c2"}


def test_kill_request_goes_to_the_owner(monkeypatch):
    j = add("python", "build_prism_core.py", "x.json")
    _as_host(monkeypatch, "c1")
    c1 = HostBackend()
    jobq.tick(c1, log=lambda s: None)
    _as_host(monkeypatch, "c2")
    jobq.cmd_cancel(argparse.Namespace(id=j, kill=True))
    assert jobq.load()["jobs"][0]["state"] == "running" and jobq.load()["jobs"][0]["kill_requested"]
    _as_host(monkeypatch, "c1")
    jobq.tick(c1, log=lambda s: None)
    assert jobq.load()["jobs"][0]["state"] == "cancelled" and c1.killed == j


def test_lock_is_posix(monkeypatch):
    calls = []
    real = jobq.fcntl.lockf
    monkeypatch.setattr(jobq.fcntl, "lockf", lambda f, op: calls.append(op) or real(f, op))
    add("python", "a.py")
    assert jobq.fcntl.LOCK_EX in calls and jobq.fcntl.LOCK_UN in calls
