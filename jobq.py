#!/usr/bin/env python3
"""
Job queue for OpenMC runs: start the next job when a NUMA node is free.

Host Python, stdlib only (like status_dashboard.py) - NOT through run_openmc.sh.

    python3 jobq.py add [--name N] [--node any|0|1] [--after ID[,ID]] [--threads n]
                        [--reserve-cores k] [--target local|cloud] [--machine TYPE] [--max-hours h]
                        [--top] -- <args for run_openmc.sh>
    python3 jobq.py list [--all]         queued / running / recent jobs
    python3 jobq.py show ID | log ID [-n 40]
    python3 jobq.py cancel ID [--kill]   drop a queued job; --kill also stops a running one
    python3 jobq.py hold ID | release ID keep a job in the queue without starting it
    python3 jobq.py top ID | move ID --before ID2
    python3 jobq.py retry ID             requeue a failed / cancelled job (new ID)
    python3 jobq.py restart ID           same, and drop the old entry (cycle runs resume from saved state)
    python3 jobq.py remove ID... | --cancelled [--failed] [--done]   delete finished entries (logs/runs kept)
    python3 jobq.py kick ID              move a queued job to the cloud (target=cloud)
    python3 jobq.py pause | resume       stop / restart launching (running jobs carry on)
    python3 jobq.py run [--nodes 0,1] [--no-cloud] [--interval 30] [--once]    the scheduler loop

Example:
    python3 jobq.py add -- python -m fuel_cycle.cycle_runner core_loadouts/prism_breakeven_k103.json \\
        --pins --axial-zones 5 --profile burnup --cycles 20

A node holds two GPU-backed jobs or one other job (2026-12-21; NODE_UNITS).  GPU-backed (`gpu_job`:
--depletion-backend gpu, a GPU loading_check/rod_worth/loading_search, or a cycle_runner loadout whose
fuel_cycle block sets depletion_backend gpu; `add --gpu/--cpu` overrides) jobs barely use the CPU
between GPU transports, so they take one unit, run with SHARE=2 (half the node's OpenMP threads) and
share its cpuset.  A prism-openmc container pinned to a node that isn't a running queue job (launched
by hand) takes the whole node, so jobs started manually are respected.  A cycle_runner job
whose run directory is already in use by a running container waits rather than starting a
second writer on it.  Each job runs detached (own session), so restarting the scheduler
does not stop it; its exit code goes to queue/jobs/<id>.exit and its output to logs/<name>.log.

Several hosts (2026-12-21): run one scheduler per host on the same repo (compute1 mounts compute2's
over NFS).  Each scheduler launches on its own host's NUMA nodes, records job["host"] and polls,
counts and kills only its own jobs; a running job without a host belongs to the host whose user
owns queue/ (jobs from before).  `add --host H` keeps a job to one host.  `cancel --kill` on
another host's job sets kill_requested and that host's scheduler stops it.  The lock is a POSIX
lock (fcntl.lockf), which NFS shares between hosts (flock and NFS locks don't exclude each other).
queue/ and logs/ are group prism (setgid, umask 002), the uid compute1's scheduler runs as.
Each scheduler writes queue/hosts/<host>.json every tick; `list` shows them.

Jobs with target "cloud" (`add --target cloud`, or `kick` a queued one) run on their own GCE spot
VM (CloudBackend: project prism-reactor-testing, c2d-highcpu-32, one at a time because the
CPUS_ALL_REGIONS quota is 32).  The scheduler uploads the code (git tracked + untracked-not-ignored
files) and the job's run dir, mirrors the VM's log into logs/<name>.log every 2 min, and when the
job ends copies gs://.../jobs/<id>/runs back into runs/ and deletes the VM.  A preempted job gets its
partial run dir copied home and is requeued (cycle_runner resumes from it), up to 3 times.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
QDIR = ROOT / "queue"
QFILE = QDIR / "queue.json"
JOBDIR = QDIR / "jobs"
PAUSED = QDIR / "PAUSED"
LOGS = ROOT / "logs"
NODES = (0, 1)
NODE_UNITS = 2          # per node: a GPU-backed job takes 1, any other job 2
HOST = os.environ.get("JOBQ_HOST") or socket.gethostname().split(".")[0]
HOSTS_DIR_NAME = "hosts"
HOST_STALE_S = 300
STATES = ("queued", "held", "running", "done", "failed", "cancelled")

sys.path.insert(0, str(ROOT))
from status_dashboard import _cycle_run_dir, jobs as docker_jobs  # noqa: E402


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- storage
@contextmanager
def locked():
    """Exclusive lock around a read-modify-write of queue.json; yields the doc."""
    QDIR.mkdir(exist_ok=True)
    JOBDIR.mkdir(exist_ok=True)
    os.umask(0o002)                       # queue/ and logs/ are shared with the other hosts' group
    lock = QDIR / ".lock"
    with open(lock, "a") as lk:
        fcntl.lockf(lk, fcntl.LOCK_EX)    # POSIX: excludes the other hosts' schedulers over NFS
        try:
            doc = load()
            yield doc
            tmp = QFILE.with_suffix(f".tmp-{HOST}")
            tmp.write_text(json.dumps(doc, indent=1))
            tmp.replace(QFILE)
        finally:
            fcntl.lockf(lk, fcntl.LOCK_UN)


def load() -> dict:
    """Read-only view (atomic writes, so no lock needed)."""
    try:
        return json.loads(QFILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"next_id": 1, "jobs": []}


def find(doc: dict, jid) -> dict:
    jid = int(jid)
    for j in doc["jobs"]:
        if j["id"] == jid:
            return j
    sys.exit(f"no job {jid}")


def default_name(argv: list[str]) -> str:
    rd = _cycle_run_dir(argv)
    if rd:
        return rd
    js = [Path(a).stem for a in argv if a.endswith(".json")]
    mod = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-m"), None)
    base = (mod.rsplit(".", 1)[-1] if mod else Path(argv[-1]).stem)
    return "_".join([base] + js[:1])


# ---------------------------------------------------------------- local backend
def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie child of a scheduler that has since exited still answers kill(0)
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _git_rev() -> str:
    try:
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                             text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                               capture_output=True, text=True).stdout.strip()
        return rev + ("+uncommitted" if dirty else "")
    except OSError:
        return "?"


def gpu_job(argv: list[str]) -> bool:
    """Whether a run_openmc.sh command does its transports on the GPUs (see the module docstring)."""
    def opt(name):
        for i, a in enumerate(argv):
            if a == name and i + 1 < len(argv):
                return argv[i + 1]
            if a.startswith(name + "="):
                return a.split("=", 1)[1]
        return None
    mod = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-m"), "")
    if mod in ("fuel_cycle.loading_check",):
        return (opt("--backend") or "gpu") == "gpu"
    if mod == "fuel_cycle.eoc_margin":   # backfills campaign runs, whose searches are on the GPUs
        return True
    if mod in ("fuel_cycle.rod_worth", "fuel_cycle.loading_search"):
        return opt("--backend") == "gpu"
    if mod != "fuel_cycle.cycle_runner":
        return False
    dep = opt("--depletion-backend")
    if dep is None:
        loadout = next((a for a in argv if a.endswith(".json")), None)
        try:
            dep = json.loads((ROOT / loadout).read_text()).get("fuel_cycle", {}).get("depletion_backend")
        except (OSError, ValueError, TypeError):
            dep = None
    return dep == "gpu"


def units(job: dict) -> int:
    return 1 if job.get("gpu") else NODE_UNITS


def _legacy_host() -> bool:
    """Whether this host owns running jobs launched before jobs carried a host (queue/'s owner)."""
    try:
        return QDIR.stat().st_uid == os.getuid()
    except OSError:
        return True


def owner(job: dict) -> str | None:
    """The host whose scheduler polls and kills this job (None: another host's legacy job)."""
    if job.get("host"):
        return job["host"]
    return HOST if _legacy_host() else None


def mine(job: dict) -> bool:
    return job.get("backend") == "local" and owner(job) == HOST


def write_heartbeat(nodes) -> None:
    d = QDIR / HOSTS_DIR_NAME
    try:
        d.mkdir(exist_ok=True)
        tmp = d / f".{HOST}.tmp"
        tmp.write_text(json.dumps({"host": HOST, "time": time.time(), "pid": os.getpid(), "nodes": list(nodes)}))
        tmp.replace(d / f"{HOST}.json")
    except OSError:
        pass


def heartbeats() -> dict[str, dict]:
    out = {}
    for p in sorted((QDIR / HOSTS_DIR_NAME).glob("*.json")):
        try:
            doc = json.loads(p.read_text())
            out[doc["host"]] = doc
        except (OSError, ValueError, KeyError):
            continue
    return out


class LocalBackend:
    """Runs a job with ./run_openmc.sh pinned to one NUMA node of this host."""

    name = "local"

    def __init__(self, nodes=NODES):
        self.nodes = tuple(nodes)

    def busy(self, doc: dict) -> tuple[dict[int, int], set[str]]:
        """({node: units in use}, run dirs in use) from docker containers and our own running jobs."""
        used: dict[int, int] = {}
        dirs = set()
        ours = {f"jobq-{j['id']}" for j in doc["jobs"] if j["state"] == "running" and mine(j)}
        for j in docker_jobs():
            if j.get("name") not in ours:          # launched by hand (or not ours): whole node
                for n in str(j["node"]).split(","):
                    if n.isdigit():
                        used[int(n)] = used.get(int(n), 0) + NODE_UNITS
            if j["run_dir"]:
                dirs.add(j["run_dir"])
        for j in doc["jobs"]:
            if j["state"] == "running" and mine(j):
                used[j["node_used"]] = used.get(j["node_used"], 0) + units(j)
                if j.get("run_dir"):
                    dirs.add(j["run_dir"])
        return used, dirs

    def launch(self, job: dict, node: int) -> None:
        LOGS.mkdir(exist_ok=True)
        log = LOGS / f"{job['name']}.log"
        exit_file = JOBDIR / f"{job['id']}.exit"
        exit_file.unlink(missing_ok=True)
        env = dict(os.environ, NUMA_NODE=str(node), DOCKER_NAME=f"jobq-{job['id']}")
        if job.get("gpu"):
            env["SHARE"] = str(NODE_UNITS)
        if job.get("threads"):
            env["THREADS"] = str(job["threads"])
        if job.get("reserve_cores") is not None:
            env["RESERVE_CORES"] = str(job["reserve_cores"])
        rev = _git_rev()
        with open(log, "a") as fh:
            fh.write(f"===== jobq #{job['id']} {now()} node {node} commit {rev}: "
                     f"{shlex.join(job['argv'])} =====\n")
            fh.flush()
            script = './run_openmc.sh "$@"; echo $? > "$JOBQ_EXIT"'
            env["JOBQ_EXIT"] = str(exit_file)
            p = subprocess.Popen(["bash", "-c", script, "jobq", *job["argv"]], cwd=ROOT, env=env,
                                 stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
        job.update(state="running", backend=self.name, host=HOST, node_used=node, pid=p.pid,
                   log=str(log.relative_to(ROOT)),
                   started_at=now(), commit=rev)

    def poll(self, job: dict) -> None:
        exit_file = JOBDIR / f"{job['id']}.exit"
        if exit_file.exists():
            rc = int(exit_file.read_text().strip() or -1)
        elif _alive(job.get("pid")):
            return
        else:
            rc = None            # vanished without an exit code (host reboot, kill -9)
        job.update(state="done" if rc == 0 else "failed", exit_code=rc, ended_at=now())

    def kill(self, job: dict) -> None:
        subprocess.run(["docker", "kill", f"jobq-{job['id']}"], capture_output=True)
        if _alive(job.get("pid")):
            os.killpg(job["pid"], signal.SIGTERM)


# ---------------------------------------------------------------- cloud backend (GCE spot VMs)
GCP_PROJECT = "prism-reactor-testing"
GCP_REGION = "us-central1"
GCP_ZONES = ("us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f")  # tried in order
GCP_BUCKET = "gs://prism-reactor-testing-runs"   # data/xs, data/chain; jobs/<id>/{code.tgz,runs/,job.log,exit}
GCP_IMAGE = f"{GCP_REGION}-docker.pkg.dev/{GCP_PROJECT}/prism/prism-openmc:v0.15.3-1"
GCP_CLI_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:slim"
GCP_SA = f"prism-runner@{GCP_PROJECT}.iam.gserviceaccount.com"
CLOUD_MACHINE = "c2d-highcpu-32"   # 32 vCPU / 64 GB; CPUS_ALL_REGIONS quota is 32, so one VM at a time
CLOUD_MAX_VMS = 1
CLOUD_MAX_HOURS = 72.0             # VM's --max-run-duration (spot VMs are deleted when it runs out)
CLOUD_MAX_PREEMPTIONS = 3          # requeue after a spot preemption at most this many times
CLOUD_POLL_S = 120
STAGE = QDIR / "cloud"             # downloads land here before being copied into runs/


def _gcloud() -> str:
    """gcloud is in ~/google-cloud-sdk, which a systemd unit's PATH doesn't include."""
    import shutil
    return shutil.which("gcloud") or str(Path.home() / "google-cloud-sdk/bin/gcloud")


def gcloud(*args, check=True, **kw) -> subprocess.CompletedProcess:
    p = subprocess.run([_gcloud(), "--quiet", f"--project={GCP_PROJECT}", *args],
                       capture_output=True, text=True, **kw)
    if check and p.returncode:
        raise RuntimeError(f"gcloud {' '.join(args[:3])}: {p.stderr.strip()[-500:]}")
    return p


# Startup script of a job VM (Container-Optimized OS: docker but no gcloud, no external IP, so
# storage goes through the cloud-cli container and Private Google Access).  It mirrors
# run_openmc.sh: same image, same mounts, all vCPUs.  job.log and runs/ are pushed to the bucket
# every 5 min (so a preempted cycle_runner job can resume) and at the end, then `exit` holds the
# return code and the VM powers off; the scheduler copies the results home and deletes it.
VM_SCRIPT = r"""#!/bin/bash
# jobq cloud job #@@ID@@ (generated by jobq.py)
set -uo pipefail
W=/var/jobq; JOB=@@JOB@@; CLI=@@CLI@@; RC=255; SYNC=
export HOME=$W
mkdir -p $W/work/runs $W/data/xs $W/data/chain
exec >>$W/job.log 2>&1
G() { docker run --rm -i -v $W:$W $CLI gcloud --quiet --no-user-output-enabled "$@"; }
push() { G storage cp $W/job.log $JOB/job.log; [ -f $W/ready ] && G storage rsync -r $W/work/runs $JOB/runs; }
finish() {
  set +e
  [ -n "$SYNC" ] && kill $SYNC
  echo "===== jobq: exit $RC $(date -Is)"
  push; echo $RC | G storage cp - $JOB/exit
  shutdown -h now
}
trap finish EXIT
set -e
echo "===== jobq: VM $(hostname) $(nproc) vCPU, setup $(date -Is)"
curl -s -H Metadata-Flavor:Google \
  http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token \
  | sed -E 's/.*"access_token":"([^"]+)".*/\1/' \
  | docker login -u oauth2accesstoken --password-stdin https://@@REGISTRY@@
docker pull -q @@IMAGE@@
docker pull -q $CLI
( set +e; while sleep 300; do push; done ) >/dev/null 2>&1 & SYNC=$!
G storage cp $JOB/code.tgz $W/code.tgz && tar xzf $W/code.tgz -C $W/work
G storage cp -r @@BUCKET@@/data/xs/endfb-viii.0-hdf5 $W/data/xs/
G storage cp @@BUCKET@@/data/chain/chain_endfb80_fast.xml $W/data/chain/
if G storage ls $JOB/runs/ >/dev/null 2>&1; then G storage rsync -r $JOB/runs $W/work/runs; fi
touch $W/ready
T=$(nproc)
echo "===== jobq: run $(date -Is)"
set +e
docker run --rm --shm-size=2g -v $W/work:/work -v $W/data/xs:/xs:ro -v $W/data/chain:/chain:ro \
  -e OPENMC_CROSS_SECTIONS=/xs/endfb-viii.0-hdf5/cross_sections.xml \
  -e OMP_NUM_THREADS=$T -e OPENBLAS_NUM_THREADS=$T -e MKL_NUM_THREADS=$T -w /work \
  @@IMAGE@@ bash -lc 'exec "$@"' -- @@ARGV@@
RC=$?
"""


class CloudBackend:
    """Runs a job on its own GCE spot VM (one per job; CLOUD_MAX_VMS at a time)."""

    name = "cloud"

    def __init__(self, max_vms=CLOUD_MAX_VMS):
        self.max_vms = max_vms
        self._last_poll: dict[int, float] = {}

    @staticmethod
    def uri(job: dict) -> str:
        return f"{GCP_BUCKET}/jobs/{job['id']}"

    def capacity(self, doc: dict) -> int:
        return self.max_vms - sum(j["state"] == "running" and j.get("backend") == self.name
                                  for j in doc["jobs"])

    def _upload(self, job: dict) -> None:
        """Code (tracked + untracked-not-ignored files) and, for a resumable job, its run dir."""
        import tarfile
        files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout.split("\0")
        STAGE.mkdir(parents=True, exist_ok=True)
        tgz = STAGE / f"{job['id']}-code.tgz"
        with tarfile.open(tgz, "w:gz") as tf:
            for f in files:
                if f and not f.startswith("runs/") and (ROOT / f).is_file():
                    tf.add(ROOT / f, arcname=f)
        gcloud("storage", "cp", str(tgz), f"{self.uri(job)}/code.tgz")
        tgz.unlink()
        rd = job.get("run_dir")
        if rd and (ROOT / "runs" / rd).is_dir():
            gcloud("storage", "rsync", "-r", str(ROOT / "runs" / rd), f"{self.uri(job)}/runs/{rd}")

    def launch(self, job: dict) -> None:
        LOGS.mkdir(exist_ok=True)
        log = LOGS / f"{job['name']}.log"
        rev = _git_rev()
        attempt = job.get("attempt", 0) + 1
        machine = job.get("machine") or CLOUD_MACHINE
        header = (f"===== jobq #{job['id']} {now()} cloud {machine} attempt {attempt} commit {rev}: "
                  f"{shlex.join(job['argv'])} =====\n")
        with open(log, "a") as fh:
            fh.write(header)
        gcloud("storage", "rm", "-r", f"{self.uri(job)}/exit", f"{self.uri(job)}/job.log", check=False)
        self._upload(job)
        script = STAGE / f"{job['id']}-startup.sh"
        script.write_text(VM_SCRIPT.replace("@@ID@@", str(job["id"])).replace("@@JOB@@", self.uri(job))
                          .replace("@@CLI@@", GCP_CLI_IMAGE).replace("@@IMAGE@@", GCP_IMAGE)
                          .replace("@@REGISTRY@@", f"{GCP_REGION}-docker.pkg.dev")
                          .replace("@@BUCKET@@", GCP_BUCKET).replace("@@ARGV@@", shlex.join(job["argv"])))
        inst = f"jobq-{job['id']}-{attempt}"
        hours = job.get("max_hours") or CLOUD_MAX_HOURS
        err = ""
        for zone in GCP_ZONES:
            p = gcloud("compute", "instances", "create", inst, f"--zone={zone}", f"--machine-type={machine}",
                       "--provisioning-model=SPOT", "--instance-termination-action=DELETE",
                       f"--max-run-duration={int(hours * 3600)}s",
                       "--image-family=cos-stable", "--image-project=cos-cloud",
                       "--boot-disk-size=100GB", "--boot-disk-type=pd-balanced", "--no-address",
                       f"--service-account={GCP_SA}", "--scopes=cloud-platform",
                       f"--labels=jobq={job['id']}", f"--metadata-from-file=startup-script={script}",
                       check=False)
            if p.returncode == 0:
                break
            err = p.stderr.strip()
            if not any(s in err for s in ("RESOURCE_POOL_EXHAUSTED", "does not have enough resources",
                                          "ZONE_RESOURCE_POOL_EXHAUSTED", "unsupported")):
                break           # quota / permission / syntax: other zones won't help
        else:
            zone = None
        if p.returncode:
            raise RuntimeError(f"could not create {inst}: {err[-400:]}")
        job.update(state="running", backend=self.name, node_used="cloud", instance=inst, zone=zone,
                   machine=machine, attempt=attempt, log=str(log.relative_to(ROOT)), log_header=header,
                   started_at=now(), commit=rev, note=None)

    def _fetch_log(self, job: dict) -> None:
        p = gcloud("storage", "cat", f"{self.uri(job)}/job.log", check=False)
        if p.returncode == 0:
            (ROOT / job["log"]).write_text(job.get("log_header", "") + p.stdout)

    def _download(self, job: dict) -> None:
        """jobs/<id>/runs -> runs/ (copied by a container: existing run dirs are root-owned)."""
        stage = STAGE / str(job["id"])
        if gcloud("storage", "ls", f"{self.uri(job)}/runs/", check=False).returncode:
            return
        stage.mkdir(parents=True, exist_ok=True)
        gcloud("storage", "rsync", "-r", f"{self.uri(job)}/runs", str(stage))
        p = subprocess.run(["docker", "run", "--rm", "-v", f"{ROOT}:/work", "prism-openmc",
                            "cp", "-a", f"/work/{stage.relative_to(ROOT)}/.", "/work/runs/"],
                           capture_output=True, text=True)
        if p.returncode:
            raise RuntimeError(f"copying results into runs/: {(p.stderr or p.stdout).strip()[-400:]}")
        subprocess.run(["rm", "-rf", str(stage)])

    def _status(self, job: dict) -> str | None:
        p = gcloud("compute", "instances", "describe", job["instance"], f"--zone={job['zone']}",
                   "--format=value(status)", check=False)
        return p.stdout.strip() if p.returncode == 0 else None

    def _delete(self, job: dict) -> None:
        gcloud("compute", "instances", "delete", job["instance"], f"--zone={job['zone']}", check=False)

    def poll(self, job: dict) -> None:
        t = time.monotonic()
        if t - self._last_poll.get(job["id"], 0) < CLOUD_POLL_S:
            return
        self._last_poll[job["id"]] = t
        self._fetch_log(job)
        p = gcloud("storage", "cat", f"{self.uri(job)}/exit", check=False)
        if p.returncode == 0:
            rc = int(p.stdout.strip() or -1)
            self._download(job)
            self._delete(job)
            job.update(state="done" if rc == 0 else "failed", exit_code=rc, ended_at=now())
            return
        status = self._status(job)
        if status in ("PROVISIONING", "STAGING", "RUNNING", "STOPPING"):
            return
        # VM gone (or stopped) without an exit code: preempted, out of time, or deleted by hand
        self._download(job)
        if status:
            self._delete(job)
        ran_h = (datetime.now().astimezone() - datetime.fromisoformat(job["started_at"])).total_seconds() / 3600
        if ran_h >= (job.get("max_hours") or CLOUD_MAX_HOURS) - 0.1:
            job.update(state="failed", exit_code=None, ended_at=now(), note="hit max run time")
        elif job.get("preemptions", 0) < CLOUD_MAX_PREEMPTIONS:
            job["preemptions"] = job.get("preemptions", 0) + 1
            job.update(state="queued", note=f"preempted {job['preemptions']}x, partial runs/ copied home")
        else:
            job.update(state="failed", exit_code=None, ended_at=now(), note="preempted too often")

    def kill(self, job: dict) -> None:
        if job.get("instance"):
            self._delete(job)


BACKENDS = {"local": LocalBackend, "cloud": CloudBackend}


# ---------------------------------------------------------------- scheduler
def ready(job: dict, doc: dict, target: str = "local") -> bool:
    if job["state"] != "queued" or job.get("target", "local") != target:
        return False
    deps = {d: find(doc, d)["state"] for d in job.get("after", [])}
    return all(s == "done" for s in deps.values())


def blocked_reason(job: dict, doc: dict, cloud_enabled: bool = True) -> str:
    bad = [d for d in job.get("after", []) if find(doc, d)["state"] in ("failed", "cancelled")]
    if bad:
        return f"dependency {', '.join(f'#{d}' for d in bad)} did not finish"
    wait = [d for d in job.get("after", []) if find(doc, d)["state"] != "done"]
    if wait:
        return f"after {', '.join(f'#{d}' for d in wait)}"
    if PAUSED.exists():
        return "paused"
    if job.get("target", "local") == "cloud":
        return (job.get("note") or "waiting for a cloud VM slot") if cloud_enabled else "cloud disabled"
    return "waiting for a free node"


def tick(backends, log=print) -> None:
    """Poll running jobs, then start ready ones: local jobs on free NUMA nodes, cloud jobs on VMs."""
    backends = list(backends) if isinstance(backends, (list, tuple)) else [backends]
    local = next((b for b in backends if b.name == "local"), None)
    cloud = next((b for b in backends if b.name == "cloud"), None)
    with locked() as doc:
        if local:
            write_heartbeat(local.nodes)
            for j in doc["jobs"]:          # another host asked us to stop one of ours
                if j["state"] == "running" and mine(j) and j.get("kill_requested"):
                    local.kill(j)
                    j.update(state="cancelled", ended_at=now(), exit_code=None)
                    log(f"{now()} #{j['id']} {j['name']} killed (requested {j['kill_requested']})")
        for be in backends:
            for j in doc["jobs"]:
                if j["state"] == "running" and j.get("backend") == be.name and (be.name != "local" or mine(j)):
                    try:
                        be.poll(j)
                    except Exception as e:  # noqa: BLE001 - a flaky gcloud call must not stop the loop
                        log(f"{now()} #{j['id']} poll error: {e}")
                    if j["state"] != "running":
                        log(f"{now()} #{j['id']} {j['name']} {j['state']} (exit {j.get('exit_code')})"
                            + (f" - {j['note']}" if j.get("note") else ""))
        if PAUSED.exists():
            return
        used, dirs = local.busy(doc) if local else ({}, set())
        dirs |= {j["run_dir"] for j in doc["jobs"] if j["state"] == "running" and j.get("run_dir")}
        for j in doc["jobs"]:
            if j.get("run_dir") and j["run_dir"] in dirs:
                continue
            if local and ready(j, doc, "local") and j.get("host_want", "any") in ("any", HOST):
                need = units(j)
                # fullest node that still fits: GPU jobs pair up, leaving whole nodes for CPU jobs
                free = sorted((n for n in local.nodes if used.get(n, 0) + need <= NODE_UNITS),
                              key=lambda n: (-used.get(n, 0), n))
                want = j.get("node", "any")
                free = free if want == "any" else [n for n in free if n == int(want)]
                if not free:
                    continue    # later jobs may still fit another node (e.g. pinned to the free one)
                local.launch(j, free[0])
                used[free[0]] = used.get(free[0], 0) + need
                log(f"{now()} #{j['id']} {j['name']} started on node {free[0]} (pid {j['pid']})")
            elif cloud and ready(j, doc, "cloud") and cloud.capacity(doc) > 0:
                try:
                    cloud.launch(j)
                except Exception as e:  # noqa: BLE001
                    j.update(state="failed", ended_at=now(), exit_code=None, note=str(e)[-300:])
                    log(f"{now()} #{j['id']} {j['name']} cloud launch failed: {e}")
                    continue
                log(f"{now()} #{j['id']} {j['name']} started on {j['instance']} ({j['zone']})")
            else:
                continue
            if j.get("run_dir"):
                dirs.add(j["run_dir"])


def cmd_run(a):
    backends = [LocalBackend([int(n) for n in a.nodes.split(",")] if a.nodes else [])]
    if not a.no_cloud:
        backends.append(CloudBackend(a.cloud_vms))
    print(f"{now()} jobq scheduler: nodes {backends[0].nodes}, cloud VMs "
          f"{0 if a.no_cloud else a.cloud_vms}, every {a.interval} s", flush=True)
    while True:
        tick(backends, log=lambda s: print(s, flush=True))
        if a.once:
            return
        time.sleep(a.interval)


# ---------------------------------------------------------------- commands
def cmd_add(a):
    argv = a.argv[1:] if a.argv and a.argv[0] == "--" else a.argv
    if not argv:
        sys.exit("nothing to run: jobq.py add [options] -- <args for run_openmc.sh>")
    with locked() as doc:
        after = [int(x) for x in a.after.split(",")] if a.after else []
        for d in after:
            find(doc, d)
        job = dict(id=doc["next_id"], name=a.name or default_name(argv), argv=argv, node=a.node,
                   after=after, gpu=gpu_job(argv) if getattr(a, "gpu", None) is None else a.gpu,
                   host_want=getattr(a, "host", None) or "any", threads=a.threads, reserve_cores=a.reserve_cores, target=a.target,
                   machine=getattr(a, "machine", None), max_hours=getattr(a, "max_hours", None), run_dir=_cycle_run_dir(argv), state="held" if a.hold else "queued", added_at=now())
        doc["next_id"] += 1
        if a.top:
            first = next((i for i, j in enumerate(doc["jobs"]) if j["state"] in ("queued", "held")), len(doc["jobs"]))
            doc["jobs"].insert(first, job)
        else:
            doc["jobs"].append(job)
    print(f"#{job['id']} {job['name']} {job['state']}" + (" (GPU, half node)" if job["gpu"] else ""))


def _age(ts: str | None) -> str:
    if not ts:
        return ""
    s = (datetime.now().astimezone() - datetime.fromisoformat(ts)).total_seconds()
    return f"{s / 3600:.1f} h" if s >= 3600 else f"{s / 60:.0f} min"


def cmd_list(a):
    doc = load()
    show = [j for j in doc["jobs"] if a.all or j["state"] in ("queued", "held", "running")
            or (j.get("ended_at") and (datetime.now().astimezone()
                                       - datetime.fromisoformat(j["ended_at"])).total_seconds() < 86400)]
    print("PAUSED - no new jobs start (jobq.py resume)\n" if PAUSED.exists() else "", end="")
    if not show:
        print("queue empty")
        return
    hbs = heartbeats()
    if hbs:
        print("schedulers: " + ", ".join(
            f"{h} ({'ok' if time.time() - d['time'] < HOST_STALE_S else 'STALE %.0f min' % ((time.time() - d['time']) / 60)})"
            for h, d in hbs.items()))
    print(f"{'id':>4}  {'state':9} {'node':>11} {'age':>7}  name / note")
    for j in show:
        node = j.get("node_used", j.get("node", "any")) if j["state"] != "queued" else j.get("node", "any")
        if j["state"] != "queued" and j.get("host"):
            node = f"{j['host']}:{node}"
        elif j["state"] == "queued" and j.get("host_want", "any") != "any":
            node = f"{j['host_want']}:{node}"
        when = _age(j.get("started_at") if j["state"] == "running" else j.get("ended_at") or j.get("added_at"))
        note = blocked_reason(j, doc) if j["state"] == "queued" else (
            f"exit {j.get('exit_code')}" + (f": {j['note']}" if j.get("note") else "")
            if j["state"] == "failed" else "")
        print(f"{j['id']:>4}  {j['state']:9} {str(node):>11} {when:>7}  {j['name']}"
              + (f"  [{note}]" if note else ""))


def cmd_show(a):
    print(json.dumps(find(load(), a.id), indent=1))


def cmd_log(a):
    j = find(load(), a.id)
    if not j.get("log"):
        sys.exit("not started yet")
    os.execvp("tail", ["tail", "-n", str(a.n), str(ROOT / j["log"])])


def _set_state(jid, frm, to):
    with locked() as doc:
        j = find(doc, jid)
        if j["state"] not in frm:
            sys.exit(f"#{jid} is {j['state']}")
        j["state"] = to
    print(f"#{jid} {to}")


def cmd_cancel(a):
    with locked() as doc:
        j = find(doc, a.id)
        if j["state"] == "running":
            if not a.kill:
                sys.exit(f"#{a.id} is running; use --kill to stop it")
            if j["backend"] == "local" and not mine(j):
                j["kill_requested"] = now()
                print(f"#{a.id} runs on {j.get('host') or 'another host'}: asked its scheduler to stop it")
                return
            BACKENDS[j["backend"]]().kill(j)
            j.update(state="cancelled", ended_at=now(), exit_code=None)
        elif j["state"] in ("queued", "held"):
            j.update(state="cancelled", ended_at=now())
        else:
            sys.exit(f"#{a.id} is {j['state']}")
    print(f"#{a.id} cancelled")


def cmd_move(a, top=False):
    with locked() as doc:
        j = find(doc, a.id)
        doc["jobs"].remove(j)
        if top:
            i = next((k for k, x in enumerate(doc["jobs"]) if x["state"] in ("queued", "held")), len(doc["jobs"]))
        else:
            i = doc["jobs"].index(find(doc, a.before))
        doc["jobs"].insert(i, j)
    print(f"#{a.id} moved")


def cmd_retry(a):
    with locked() as doc:
        old = find(doc, a.id)
        if old["state"] not in ("failed", "cancelled", "done"):
            sys.exit(f"#{a.id} is {old['state']}")
        gone = []
        keep = ("name", "argv", "node", "after", "gpu", "host_want", "threads", "reserve_cores", "target", "machine", "max_hours",
                "run_dir")
        job = {k: old.get(k) for k in keep} | dict(id=doc["next_id"], state="queued", added_at=now(),
                                                    retry_of=old["id"])
        doc["next_id"] += 1
        doc["jobs"].append(job)
        if getattr(a, "replace", False):     # restart: the new job takes the old one's place
            for j in doc["jobs"]:              # ... including in waiting jobs' dependencies
                if j["state"] in ("queued", "held") and old["id"] in j.get("after", []):
                    j["after"] = [job["id"] if d == old["id"] else d for d in j["after"]]
            gone, _ = remove_jobs(doc, [old["id"]])
    print(f"#{job['id']} {job['name']} queued (retry of #{a.id}"
          + (", old entry removed" if getattr(a, "replace", False) and gone else "") + ")")


REMOVABLE = ("cancelled", "failed", "done")


def remove_jobs(doc: dict, ids: list[int]) -> tuple[list[int], list[str]]:
    """Delete finished/cancelled jobs from the queue.  A job that a waiting job still lists in
    `after` is kept (the dependency check needs it); its log and run dir are never touched."""
    waiting = {d for j in doc["jobs"] if j["state"] in ("queued", "held") for d in j.get("after", [])}
    gone, why = [], []
    for jid in ids:
        j = next((x for x in doc["jobs"] if x["id"] == jid), None)
        if j is None:
            why.append(f"#{jid}: no such job")
        elif j["state"] not in REMOVABLE:
            why.append(f"#{jid} is {j['state']} (cancel it first)")
        elif jid in waiting:
            why.append(f"#{jid}: a waiting job depends on it")
        else:
            doc["jobs"].remove(j)
            gone.append(jid)
    return gone, why


def cmd_remove(a):
    with locked() as doc:
        states = (("cancelled",) if a.cancelled else ()) + (("failed",) if a.failed else ()) \
            + (("done",) if a.done else ())
        ids = list(a.ids) + [j["id"] for j in doc["jobs"] if j["state"] in states and j["id"] not in a.ids]
        if not ids:
            sys.exit("nothing to remove: give job IDs or --cancelled / --failed / --done")
        gone, why = remove_jobs(doc, ids)
    if gone:
        print("removed " + ", ".join(f"#{i}" for i in gone))
    for w in why:
        print(w, file=sys.stderr)
    if why and not gone:
        sys.exit(1)


def cmd_kick(a):
    with locked() as doc:
        j = find(doc, a.id)
        if j["state"] not in ("queued", "held"):
            sys.exit(f"#{a.id} is {j['state']}; only waiting jobs can move to the cloud")
        j["target"] = "cloud"
    print(f"#{a.id} will run on a cloud VM ({j.get('machine') or CLOUD_MACHINE}, spot)")


def main():
    ap = argparse.ArgumentParser(description="Job queue for OpenMC runs (one job per NUMA node).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    p.add_argument("--name")
    p.add_argument("--node", default="any", choices=["any", *map(str, NODES)])
    p.add_argument("--after", help="comma-separated job IDs that must finish first (exit 0)")
    p.add_argument("--threads", type=int)
    p.add_argument("--reserve-cores", type=int)
    p.add_argument("--target", default="local", choices=["local", "cloud"])
    p.add_argument("--machine", help=f"cloud machine type (default {CLOUD_MACHINE})")
    p.add_argument("--max-hours", type=float, help=f"cloud VM run-time cap (default {CLOUD_MAX_HOURS:g})")
    p.add_argument("--host", help="only start on this host (its scheduler's JOBQ_HOST / short hostname)")
    p.add_argument("--gpu", action=argparse.BooleanOptionalAction, default=None,
                   help="GPU-backed: half a node (two per node, SHARE=2); default: detected (gpu_job)")
    p.add_argument("--top", action="store_true", help="put at the head of the queue")
    p.add_argument("--hold", action="store_true", help="add but don't start until `release`")
    p.add_argument("argv", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("list")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_list)
    for name, fn in (("show", cmd_show), ("retry", cmd_retry), ("kick", cmd_kick)):
        p = sub.add_parser(name)
        p.add_argument("id", type=int)
        p.set_defaults(fn=fn)
    p = sub.add_parser("restart", help="requeue a stopped/failed job (cycle runs resume from their "
                                       "saved state) and drop the old entry")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_retry, replace=True)
    p = sub.add_parser("remove", help="delete cancelled/failed/done jobs from the queue (logs and runs kept)")
    p.add_argument("ids", type=int, nargs="*")
    p.add_argument("--cancelled", action="store_true", help="every cancelled job")
    p.add_argument("--failed", action="store_true", help="every failed job")
    p.add_argument("--done", action="store_true", help="every done job")
    p.set_defaults(fn=cmd_remove)
    p = sub.add_parser("log")
    p.add_argument("id", type=int)
    p.add_argument("-n", type=int, default=40)
    p.set_defaults(fn=cmd_log)
    p = sub.add_parser("cancel")
    p.add_argument("id", type=int)
    p.add_argument("--kill", action="store_true")
    p.set_defaults(fn=cmd_cancel)
    p = sub.add_parser("hold")
    p.add_argument("id", type=int)
    p.set_defaults(fn=lambda a: _set_state(a.id, ("queued",), "held"))
    p = sub.add_parser("release")
    p.add_argument("id", type=int)
    p.set_defaults(fn=lambda a: _set_state(a.id, ("held",), "queued"))
    p = sub.add_parser("top")
    p.add_argument("id", type=int)
    p.set_defaults(fn=lambda a: cmd_move(a, top=True))
    p = sub.add_parser("move")
    p.add_argument("id", type=int)
    p.add_argument("--before", type=int, required=True)
    p.set_defaults(fn=cmd_move)
    p = sub.add_parser("pause")
    p.set_defaults(fn=lambda a: (QDIR.mkdir(exist_ok=True), PAUSED.touch(), print("paused")))
    p = sub.add_parser("resume")
    p.set_defaults(fn=lambda a: (PAUSED.unlink(missing_ok=True), print("resumed")))
    p = sub.add_parser("run")
    p.add_argument("--nodes", default=",".join(map(str, NODES)), help="local NUMA nodes ('' = none)")
    p.add_argument("--no-cloud", action="store_true", help="don't start cloud jobs")
    p.add_argument("--cloud-vms", type=int, default=CLOUD_MAX_VMS)
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--once", action="store_true")
    p.set_defaults(fn=cmd_run)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
