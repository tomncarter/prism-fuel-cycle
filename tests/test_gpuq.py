"""GPU worker scheduling: one- and two-card jobs."""
import json
import os

import pytest

import gpuq

CARDS = [dict(pci="0000:79:00.0", render="/dev/dri/renderD128", node=0, cpus="0,48"),
         dict(pci="0000:a8:00.0", render="/dev/dri/renderD129", node=1, cpus="24,72")]


@pytest.fixture
def spool(tmp_path, monkeypatch):
    live, started = set(), []

    def docker(args, timeout=60):
        started.append(args)
        live.add(args[args.index("--name") + 1])
        return type("R", (), dict(returncode=0, stderr="", stdout=""))()

    monkeypatch.setattr(gpuq, "ROOT", tmp_path)
    monkeypatch.setattr(gpuq, "_docker", docker)
    monkeypatch.setattr(gpuq, "running_containers", lambda: set(live))

    def add(name, t, **doc):
        job = tmp_path / "runs" / "r" / "gpu_spool" / name
        job.mkdir(parents=True)
        (job / "job.json").write_text(json.dumps(doc))
        os.utime(job / "job.json", (t, t))
        return job

    def end(job):
        live.discard(gpuq.container_name(job))
        (job / "openmc.log").write_text(" Combined k-effective        = 1.00000 +/- 0.00050\n")
        (job / "exit_code").write_text("0\n")

    return add, end, started


def test_one_card_jobs_run_side_by_side(spool):
    add, _, started = spool
    add("a", 1), add("b", 2)
    assert set(gpuq.step(CARDS)) == {c["pci"] for c in CARDS}
    assert all(gpuq.IMAGE in a for a in started)


def test_two_card_job_takes_both_cards(spool):
    add, _, started = spool
    add("a", 1, cards=2), add("b", 2)
    assert gpuq.step(CARDS) == {c["pci"]: "a" for c in CARDS}
    args = started[0]
    assert len(started) == 1 and gpuq.IMAGE_MPI in args and args.count("--device") == 2
    assert args[args.index("--cpuset-mems") + 1] == "0,1"
    assert gpuq.step(CARDS) == {c["pci"]: "a" for c in CARDS}      # still busy, from the claim file


def test_two_card_job_waits_and_is_not_starved(spool):
    add, end, started = spool
    a = add("a", 1)
    gpuq.step(CARDS)
    b, _ = add("b", 2, cards=2), add("c", 3)
    assert set(gpuq.step(CARDS).values()) == {"a"}                 # c waits behind b
    end(a)
    gpuq.step(CARDS)
    assert set(gpuq.step(CARDS).values()) == {"b"}
    end(b)
    gpuq.step(CARDS)
    assert json.loads((b / "result.json").read_text())["card"] == "0000:79:00.0+0000:a8:00.0"
    assert set(gpuq.step(CARDS).values()) == {"c"}


def test_cards_capped_at_host(spool):
    add, _, started = spool
    add("a", 1, cards=2)
    assert gpuq.step(CARDS[:1]) == {CARDS[0]["pci"]: "a"}
    assert gpuq.IMAGE in started[0]
