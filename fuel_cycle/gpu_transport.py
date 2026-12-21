# fuel_cycle/gpu_transport.py
"""
Search transports on the GPUs, through the host's GPU worker (gpuq.py).

The cycle runner lives in the prism-openmc container and cannot start GPU containers, so a
transport is handed over through a spool directory under the run:

    runs/<run>/gpu_spool/<job>/      geometry.xml materials.xml settings.xml tallies.xml
                                     [source_in.h5]  job.json (written last: "ready")
    gpuq.py claims the job (claim, O_EXCL), runs the fork image on a free card and writes
    openmc.log, [source.h5], result.json {"k", "k_sd", "exit", "card", ...}

submit() exports the model, converts it (fuel_cycle.gpu_xml; source files lose/regain the
0.15 `time` field), waits for result.json and returns k, 1σ and the output fission source in
0.15 format.  It raises GPUUnavailable when no worker has a fresh heartbeat or the job fails
or times out, so callers can fall back to the CPU; in strict mode (set_strict, PRISM_GPU_STRICT)
it waits and retries instead and raises GPUStrictError, which no caller turns into a CPU run.
"""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

import numpy as np
import h5py

from fuel_cycle.gpu_xml import ConversionError, filter_tallies, material_nuclides, settings_to_v013

HEARTBEAT = "queue/gpuq_heartbeat.json"   # relative to the repo root, written by gpuq.py
HEARTBEAT_DIR = "queue/gpuq"                # per-host heartbeats (several gpuq workers)
HEARTBEAT_MAX_AGE_S = 120.0


class GPUUnavailable(RuntimeError):
    pass


class GPUStrictError(RuntimeError):
    """Strict mode: the GPU could not run a transport (retries spent, model not convertible).
    Not a GPUUnavailable, so no caller catches it and falls back to the CPU: the run stops and
    resumes later (jobq.py restart)."""


# Strict mode (cycle_runner --gpu-strict / fuel_cycle.gpu_strict, or PRISM_GPU_STRICT=1): never
# fall back to the CPU.  submit() waits for a worker heartbeat instead of raising, keeps a queued
# job waiting through a worker restart, resubmits a failed or timed-out job STRICT_RETRIES times,
# then raises GPUStrictError.
STRICT = os.environ.get("PRISM_GPU_STRICT", "") not in ("", "0")
STRICT_RETRIES = 2
STRICT_WAIT_S = 12 * 3600.0     # longest wait for a worker heartbeat before giving up


def set_strict(on: bool = True) -> None:
    global STRICT
    STRICT = bool(on)


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def worker_alive(root: Optional[Path] = None) -> bool:
    """A gpuq worker on any host (queue/gpuq/<host>.json, or the single-host file) is fresh."""
    root = root or repo_root()
    for hb in [root / HEARTBEAT, *sorted((root / HEARTBEAT_DIR).glob("*.json"))]:
        try:
            doc = json.loads(hb.read_text())
        except (OSError, ValueError):
            continue
        if time.time() - float(doc.get("time", 0)) < HEARTBEAT_MAX_AGE_S and doc.get("cards", 0) > 0:
            return True
    return False


# ---------------------------------------------------------------- source files

def source_to_v013(src: Path, dst: Path) -> None:
    """Copy a 0.15 source file without the `time` field the fork's reader rejects."""
    with h5py.File(src, "r") as f:
        bank = f["source_bank"][()]
        attrs = dict(f.attrs)
    names = [n for n in bank.dtype.names if n != "time"]
    out = np.empty(bank.shape, dtype=[(n, bank.dtype[n]) for n in names])
    for n in names:
        out[n] = bank[n]
    with h5py.File(dst, "w") as f:
        for k, v in attrs.items():
            f.attrs[k] = v
        f.create_dataset("source_bank", data=out)


def source_to_v015(src: Path, dst: Path) -> None:
    """Copy a fork source file with time = 0 added, as OpenMC 0.15 expects."""
    with h5py.File(src, "r") as f:
        bank = f["source_bank"][()]
        attrs = dict(f.attrs)
    if "time" in bank.dtype.names:
        shutil.copyfile(src, dst)
        return
    fields = []
    for n in bank.dtype.names:
        fields.append((n, bank.dtype[n]))
        if n == "E":
            fields.append(("time", np.float64))
    out = np.zeros(bank.shape, dtype=fields)
    for n in bank.dtype.names:
        out[n] = bank[n]
    with h5py.File(dst, "w") as f:
        for k, v in attrs.items():
            f.attrs[k] = v
        f.create_dataset("source_bank", data=out)


# ---------------------------------------------------------------- jobs

STATEPOINT_VERSION_V015 = (18, 1)


def statepoint_to_v015(src: Path, dst: Path) -> None:
    """
    Copy a fork statepoint (format 17.0) as one OpenMC 0.15 reads (18.1).  The groups 0.15
    reads (keff, tallies, filters, source bank) have the same layout; only the version check
    differs (checked 2026-12-15 against the t1 bench: every cell tally within 0.5% of 0.15's).
    """
    tmp = Path(str(dst) + ".tmp")
    shutil.copyfile(src, tmp)
    with h5py.File(tmp, "r+") as f:
        f.attrs["version"] = np.array(STATEPOINT_VERSION_V015, dtype=np.int32)
    os.replace(tmp, dst)


def prepare_job(xml_dir: Path, job_dir: Path, source: Optional[Path], write_source: bool,
                tallies: str = "none") -> None:
    """Convert the 0.15 XML in xml_dir (model.export_to_xml) into a fork job in job_dir.
    tallies: "none" (searches only need k) or "cell" (keep what the fork scores correctly)."""
    job_dir.mkdir(parents=True, exist_ok=True)
    for f in ("geometry.xml", "materials.xml"):
        shutil.copyfile(xml_dir / f, job_dir / f)
    mats = ET.parse(xml_dir / "materials.xml").getroot()
    tal_path = xml_dir / "tallies.xml"
    tal = ET.parse(tal_path) if tal_path.exists() else ET.ElementTree(ET.Element("tallies"))
    filter_tallies(tal.getroot(), tallies, material_nuclides(mats))
    tal.write(job_dir / "tallies.xml", xml_declaration=True, encoding="utf-8")

    st = ET.parse(xml_dir / "settings.xml")
    s = st.getroot()
    if source is not None:
        source_to_v013(source, job_dir / "source_in.h5")
    try:
        settings_to_v013(s, "source_in.h5" if source is not None else None)
    except ConversionError as e:
        raise GPUUnavailable(f"model not convertible for the GPU fork: {e}") from e
    sp = s.find("source_point")
    if sp is not None:
        s.remove(sp)
    if write_source:
        sp = ET.SubElement(s, "source_point")
        ET.SubElement(sp, "batches").text = s.findtext("batches")
        for tag in ("separate", "write", "overwrite_latest"):
            ET.SubElement(sp, tag).text = "true"
    st.write(job_dir / "settings.xml", xml_declaration=True, encoding="utf-8")


def submit(xml_dir: Path, spool: Path, source: Optional[Path] = None, source_out: Optional[Path] = None,
           timeout_s: float = 6 * 3600, poll_s: float = 2.0, label: str = "",
           tallies: str = "none", statepoint_out: Optional[Path] = None, cards: int = 1) -> dict:
    """submit_once(), or in strict mode (STRICT) with waits and retries and no GPUUnavailable."""
    kw = dict(source=source, source_out=source_out, timeout_s=timeout_s, poll_s=poll_s, label=label,
              tallies=tallies, statepoint_out=statepoint_out, cards=cards)
    if not STRICT:
        return submit_once(xml_dir, spool, **kw)
    last = None
    for attempt in range(STRICT_RETRIES + 1):
        _wait_for_worker()
        try:
            return submit_once(xml_dir, spool, **kw)
        except GPUUnavailable as e:
            if "not convertible" in str(e):
                raise GPUStrictError(str(e)) from e
            last = e
            print(f"  WARNING: GPU transport attempt {attempt + 1}/{STRICT_RETRIES + 1} failed ({e}); "
                  + ("resubmitting" if attempt < STRICT_RETRIES else "giving up (strict: no CPU fallback)"),
                  flush=True)
    raise GPUStrictError(f"GPU transport failed {STRICT_RETRIES + 1} times: {last}") from last


def _wait_for_worker(poll_s: float = 30.0) -> None:
    t0 = time.time()
    while not worker_alive():
        if time.time() - t0 > STRICT_WAIT_S:
            raise GPUStrictError(f"no GPU worker heartbeat for {STRICT_WAIT_S / 3600:.0f} h")
        if int(time.time() - t0) % 600 < poll_s:
            print("  waiting for a GPU worker heartbeat (strict mode: no CPU fallback)", flush=True)
        time.sleep(poll_s)


def submit_once(xml_dir: Path, spool: Path, source: Optional[Path] = None, source_out: Optional[Path] = None,
                timeout_s: float = 6 * 3600, poll_s: float = 2.0, label: str = "",
                tallies: str = "none", statepoint_out: Optional[Path] = None, cards: int = 1) -> dict:
    """
    Run the exported model in xml_dir on a GPU; block until done.  Returns result.json
    (k, k_sd, card, ...).  With source_out, the final fission source is written there in 0.15
    format (result["source"] = True) when the fork produced one.  tallies="cell" keeps the
    tallies the fork scores correctly; statepoint_out then receives the statepoint, made
    readable by OpenMC 0.15 (statepoint_to_v015).  cards: GPUs to split the transport over
    (one MPI rank each; gpuq.py caps it at what the host has).
    """
    root = repo_root()
    if not worker_alive(root):
        raise GPUUnavailable("no GPU worker (gpuq.py) heartbeat")
    t_prep = time.time()
    job = spool / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    prepare_job(Path(xml_dir), job, source, write_source=source_out is not None, tallies=tallies)
    # the container writes as root and gpuq.py runs as the user: let it write its results here
    for d in (spool, job):
        os.chmod(d, 0o777)
    tmp = job / "job.json.tmp"
    tmp.write_text(json.dumps({"created": time.time(), "label": label, "pid": os.getpid(), "cards": cards}))
    os.replace(tmp, job / "job.json")

    t0 = time.time()
    res_path = job / "result.json"
    while not res_path.exists():
        if time.time() - t0 > timeout_s:
            (job / "cancel").touch()
            raise GPUUnavailable(f"GPU job {job.name} timed out after {timeout_s:.0f} s")
        if not STRICT and not (job / "claim").exists() and not worker_alive(root):
            raise GPUUnavailable("GPU worker heartbeat lost before the job was claimed")
        time.sleep(poll_s)
    t_done = time.time()
    res = json.loads(res_path.read_text())
    if res.get("exit") != 0 or res.get("k") is None:
        raise GPUUnavailable(f"GPU job {job.name} failed (exit {res.get('exit')}); see {job}/openmc.log")
    res["source"] = False
    if source_out is not None and (job / "source.h5").exists():
        source_to_v015(job / "source.h5", Path(source_out))
        res["source"] = True
    if statepoint_out is not None:
        sps = sorted(job.glob("statepoint.*.h5"), key=lambda p: int(p.stem.split(".")[1]))
        if not sps:
            raise GPUUnavailable(f"GPU job {job.name} wrote no statepoint")
        statepoint_to_v015(sps[-1], Path(statepoint_out))
    res["job"] = job.name
    # where the time went (s): prepare = XML/source conversion into the spool; wait = job.json
    # written -> result.json seen (gpuq's wall_s of it is claim -> finish, elapsed_s the fork's
    # own "Total time elapsed"); convert = source/statepoint back to 0.15
    res["timing"] = {"prepare_s": round(t0 - t_prep, 2), "wait_s": round(t_done - t0, 2),
                     "convert_s": round(time.time() - t_done, 2)}
    shutil.rmtree(job, ignore_errors=True)   # failed jobs are kept for their logs
    return res


# ---------------------------------------------------------------- k-eff helper for search tools

def run_keffs(jobs: list, backend: str = "cpu", spool: Optional[Path] = None,
              timeout_s: float = 4 * 3600, label: str = "") -> list[dict]:
    """
    k-eff of several transport-only models: [{"k", "k_sd", "backend"}], in job order.

    jobs: (workdir, build) pairs; build(gpu: bool) -> openmc.Model, called in this thread
    (build_model chdirs), with gpu=True for the statistics used on the GPU.  With backend
    "gpu" every model is exported first, then all are submitted at once (gpuq.py runs one
    per card); any that fail fall back to sequential CPU runs (build(False)) in this process.
    """
    results: list[Optional[dict]] = [None] * len(jobs)
    cpu_todo = list(range(len(jobs)))
    if backend == "gpu":
        if spool is None:
            raise ValueError("backend 'gpu' needs a spool directory")
        if not worker_alive() and not STRICT:
            print("  WARNING: no GPU worker (gpuq.py) heartbeat; running on the CPU")
        else:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            cpu_todo, pending = [], []
            for i, (wd, build) in enumerate(jobs):
                wd = Path(wd)
                wd.mkdir(parents=True, exist_ok=True)
                xml = wd / "gpu_xml"
                build(True).export_to_xml(directory=str(xml))
                pending.append((i, xml))
            with ThreadPoolExecutor(max_workers=len(pending)) as ex:
                futs = {ex.submit(submit, xml, Path(spool), timeout_s=timeout_s, label=label): i
                        for i, xml in pending}
                for f in as_completed(futs):
                    i = futs[f]
                    try:
                        res = f.result()
                    except GPUUnavailable as e:
                        print(f"  WARNING: GPU transport failed ({e}); running it on the CPU")
                        cpu_todo.append(i)
                        continue
                    results[i] = {"k": float(res["k"]), "k_sd": float(res["k_sd"]),
                                  "backend": f"gpu:{res['card']}"}
    if cpu_todo:
        import openmc
        for i in sorted(cpu_todo):
            wd, build = jobs[i]
            Path(wd).mkdir(parents=True, exist_ok=True)
            with openmc.StatePoint(build(False).run(cwd=str(wd))) as sp:
                k = sp.keff
            results[i] = {"k": float(k.n), "k_sd": float(k.s), "backend": "cpu"}
    return results
