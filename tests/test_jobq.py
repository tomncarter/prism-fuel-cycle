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
        nodes, dirs = set(self.docker_nodes), set(self.docker_dirs)
        for j in doc["jobs"]:
            if j["state"] == "running":
                nodes.add(j["node_used"])
                dirs.add(j.get("run_dir"))
        return nodes, dirs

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
                           target="local", top=False, hold=False, argv=["--", *argv])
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
