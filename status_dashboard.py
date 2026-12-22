#!/usr/bin/env python3
"""
Live status page: the machine (NUMA load, memory, disk, running OpenMC containers)
and every fuel-cycle run under runs/ (progress, ETA, k/CR history, testing status
against PRISM_Simulation_Testing_Requirements.md).

Standard library only.  Run it on the HOST, not through run_openmc.sh: it reads the
docker client processes and /proc to see which job runs where.

    python3 status_dashboard.py --serve            # http://127.0.0.1:8050, rebuilt on every load
    python3 status_dashboard.py --serve --port 9000 --host 0.0.0.0
    python3 status_dashboard.py --out dashboard.html   # one snapshot

From another machine: ssh -L 8050:127.0.0.1:8050 <server>, then open http://127.0.0.1:8050.

Missions come from missions.json.  A run belongs to a mission when its directory
starts with the mission loadout's stem.  Runs started before 2026-12-04 have no
run_config.json, so their step count, k target and cycle goal are inferred.
"""
from __future__ import annotations

import argparse
import glob
import html
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, quote, urlsplit
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MEM_PEAK_GBS = None   # per-socket peak for the bandwidth bar; set with --mem-peak-gbs
RUNS = ROOT / "runs"
PROFILES = ("smoke", "quick", "cycle", "burnup", "standard", "production")

# ---------------------------------------------------------------------------
# System
# ---------------------------------------------------------------------------


def _cpulist(text: str) -> list[int]:
    out = []
    for part in text.strip().split(","):
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def _cpu_times() -> dict[int, tuple[int, int]]:
    """cpu index -> (busy, total) jiffies."""
    out = {}
    for line in Path("/proc/stat").read_text().splitlines():
        m = re.match(r"cpu(\d+)\s+(.*)", line)
        if m:
            v = [int(x) for x in m.group(2).split()]
            idle = v[3] + v[4]
            out[int(m.group(1))] = (sum(v[:8]) - idle, sum(v[:8]))
    return out


IMC_EVENTS = ("cas_count_read", "cas_count_write")
BW_HELP = ("Memory bandwidth needs perf and system-wide counters: "
           "sudo dnf install -y perf && echo kernel.perf_event_paranoid=0 | "
           "sudo tee /etc/sysctl.d/90-perf.conf && sudo sysctl --system")


def _start_bw_sample(seconds: float):
    """Start `perf stat` on the memory-controller CAS counters, per socket; None if unavailable."""
    import subprocess
    if not shutil.which("perf") or not glob.glob("/sys/bus/event_source/devices/uncore_imc_*"):
        return None
    if int(Path("/proc/sys/kernel/perf_event_paranoid").read_text()) > 0:
        return None
    ev = ",".join(f"uncore_imc/{e}/" for e in IMC_EVENTS)
    return subprocess.Popen(["perf", "stat", "-a", "--per-socket", "-x", ",", "-e", ev,
                             "sleep", str(seconds)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def _read_bw_sample(proc, seconds: float) -> dict | None:
    """socket -> {"read": GB/s, "write": GB/s} from perf's CSV (lines like S0,1,1234.5,MiB,uncore_imc/cas_count_read/,...)."""
    if proc is None:
        return None
    _, err = proc.communicate()
    out: dict = {}
    for line in err.splitlines():
        f = line.split(",")
        if len(f) < 5 or not re.match(r"S\d+$", f[0]):
            continue
        try:
            v = float(f[2])
        except ValueError:
            continue
        kind = "read" if "read" in f[4] else "write" if "write" in f[4] else None
        if kind is None:
            continue
        b = v * 2**20 if f[3] == "MiB" else v * 64.0   # raw counts are 64-byte lines
        d = out.setdefault(int(f[0][1:]), {"read": 0.0, "write": 0.0})
        d[kind] += b / seconds / 1e9
    return out or None


# ---------------------------------------------------------------------------
# GPUs (Intel xe driver: the Arc Pro B60s).  All from sysfs/hwmon and DRM fdinfo, no root needed.
# ---------------------------------------------------------------------------

GPU_NAMES = {0xE211: ("Arc Pro B60", 24)}   # PCI device id -> (name, VRAM GiB)


def _rd(path: Path, default=None):
    try:
        return path.read_text().strip()
    except OSError:
        return default


def _xe_devices() -> list[Path]:
    out = []
    for d in sorted(Path("/sys/bus/pci/drivers/xe").glob("0000:*")) if Path("/sys/bus/pci/drivers/xe").exists() else []:
        out.append(d.resolve())
    return out


def _gpu_counters() -> dict[str, dict]:
    """Cumulative counters per card: card energy (uJ) and compute-GT idle residency (ms), with the time."""
    out = {}
    for d in _xe_devices():
        hw = next(iter(d.glob("hwmon/hwmon*")), None)
        energy = None
        if hw:
            for e in hw.glob("energy*_input"):
                if _rd(e.with_name(e.name.replace("_input", "_label"))) == "card":
                    energy = int(_rd(e, "0"))
        idle = _rd(d / "tile0/gt0/gtidle/idle_residency_ms")
        out[d.name] = dict(t=time.monotonic(), energy=energy, idle=int(idle) if idle else None)
    return out


def _gpu_clients() -> dict[str, list[dict]]:
    """Processes with a DRM fd on each xe card (only ones this user can read): pid, VRAM KiB, container."""
    per = {}
    for fdinfo in glob.glob("/proc/[0-9]*/fdinfo/*"):
        try:
            text = Path(fdinfo).read_text()
        except OSError:
            continue
        if "drm-driver:\txe" not in text:
            continue
        kv = dict(line.split(":\t", 1) for line in text.splitlines() if ":\t" in line)
        pdev, cid = kv.get("drm-pdev"), kv.get("drm-client-id")
        if not pdev:
            continue
        pid = fdinfo.split("/")[2]
        vram = sum(int(v.split()[0]) for k, v in kv.items() if k.startswith("drm-total-vram"))
        per.setdefault(pdev, {})[cid] = dict(pid=int(pid), vram_kib=vram)
    out = {}
    for pdev, clients in per.items():
        procs = {}
        for c in clients.values():
            p = procs.setdefault(c["pid"], dict(pid=c["pid"], vram_kib=0))
            p["vram_kib"] += c["vram_kib"]
            if "comm" not in p:
                p["comm"] = _rd(Path(f"/proc/{c['pid']}/comm"), "?")
                cg = _rd(Path(f"/proc/{c['pid']}/cgroup"), "") or ""
                m = re.search(r"docker[-/]([0-9a-f]{64})", cg)
                p["container_id"] = m.group(1) if m else None
        out[pdev] = sorted(procs.values(), key=lambda p: -p["vram_kib"])
    return out


def gpu_info(c0: dict[str, dict], c1: dict[str, dict]) -> list[dict]:
    """One dict per xe card, with busy %/power from two _gpu_counters() snapshots."""
    clients = _gpu_clients()
    out = []
    for d in _xe_devices():
        a, b = c0.get(d.name), c1.get(d.name)
        dt = (b["t"] - a["t"]) if a and b else 0
        busy = power = None
        if dt > 0 and a["idle"] is not None and b["idle"] is not None:
            busy = max(0.0, min(100.0, 100.0 * (1 - (b["idle"] - a["idle"]) / 1000.0 / dt)))
        if dt > 0 and a["energy"] is not None and b["energy"] is not None:
            power = (b["energy"] - a["energy"]) / 1e6 / dt
        hw = next(iter(d.glob("hwmon/hwmon*")), None)
        temps = {}
        cap = fan = None
        if hw:
            for t in hw.glob("temp*_label"):
                lab = _rd(t)
                if lab in ("pkg", "vram"):
                    v = _rd(t.with_name(t.name.replace("_label", "_input")))
                    temps[lab] = int(v) / 1000 if v else None
            c = _rd(hw / "power1_cap")
            cap = int(c) / 1e6 if c else None
            f = _rd(hw / "fan1_input")
            fan = int(f) if f else None
        fq = d / "tile0/gt0/freq0"
        thr = [p.name.removeprefix("reason_") for p in fq.glob("throttle/reason_*") if _rd(p) == "1"]
        dev_id = int(_rd(d / "device", "0x0"), 16)
        name, vram_gib = GPU_NAMES.get(dev_id, (f"Intel GPU 8086:{dev_id:04x}", None))
        node = _rd(d / "numa_node")
        procs = clients.get(d.name, [])
        out.append(dict(pci=d.name, name=name, node=node, busy=busy, power=power, cap=cap, temps=temps, fan=fan,
                        freq=_rd(fq / "act_freq"), freq_max=_rd(fq / "max_freq"), throttle=thr,
                        vram_used_gib=sum(p["vram_kib"] for p in procs) / 2**20, vram_gib=vram_gib, procs=procs))
    return out


def _gpu_container_names() -> dict[str, str]:
    """Full container id -> name for every running container (empty if docker isn't reachable)."""
    try:
        r = _docker("ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)


def gpu_tile(g: dict, names: dict[str, str]) -> str:
    busy = g["busy"]
    who = []
    for p in g["procs"]:
        cname = names.get(p["container_id"] or "", (p["container_id"] or "")[:12]) if p["container_id"] else ""
        who.append(f"{cname or p['comm']} ({p['vram_kib'] / 2**20:.1f} GiB)" if cname else
                   f"{p['comm']} pid {p['pid']} ({p['vram_kib'] / 2**20:.1f} GiB)")
    vram = (f"{g['vram_used_gib']:.1f} / {g['vram_gib']} GiB" if g["vram_gib"] else f"{g['vram_used_gib']:.1f} GiB")
    if not g["procs"] and busy is not None and busy > 5:
        # busy, but no client whose /proc/<pid>/fdinfo this process may read (another uid/gid,
        # e.g. a container started under `sg docker` before 2026-12-19): usage unknown, not 0
        vram = "? (GPU process not readable by the dashboard)"
    vbar = (f"<div class='bar'><span style='width:{min(100, 100 * g['vram_used_gib'] / g['vram_gib']):.0f}%'></span></div>"
            if g["vram_gib"] else "")
    t = g["temps"]
    temps = " · ".join(f"{k} {v:.0f} °C" for k, v in t.items() if v is not None)
    power = (f"{g['power']:.0f} W" if g["power"] is not None else "? W") + (f" / {g['cap']:.0f} W cap" if g["cap"] else "")
    thr = chip("fail", "throttled: " + ", ".join(g["throttle"])) if g["throttle"] else ""
    return (f"<div class='tile'><div class='l'>{esc(g['name'])} · {esc(g['pci'][5:])} · NUMA {esc(g['node'])}</div>"
            f"<div class='v'>{'?' if busy is None else f'{busy:.0f}%'}</div>"
            f"<div class='bar'><span style='width:{0 if busy is None else busy:.0f}%'></span></div>"
            f"<div class='l'>{esc(g['freq'] or '?')} / {esc(g['freq_max'] or '?')} MHz · {esc(power)}</div>"
            f"<div class='l'>{esc(temps)}" + (f" · fan {g['fan']} rpm" if g["fan"] is not None else "") + "</div>"
            f"<div class='l' style='margin-top:8px'>VRAM {esc(vram)}</div>{vbar}"
            + (f"<div>{thr}</div>" if thr else "")
            + f"<div class='l' style='margin-top:6px'>{esc(', '.join(who) or 'idle')}</div></div>")


def system_info() -> dict:
    nodes = {}
    for d in sorted(glob.glob("/sys/devices/system/node/node[0-9]*")):
        nodes[int(d.rsplit("node", 1)[1])] = _cpulist(Path(d, "cpulist").read_text())
    bw_proc = _start_bw_sample(1.0)
    t0 = _cpu_times()
    g0 = _gpu_counters()
    time.sleep(0.5)
    t1 = _cpu_times()
    g1 = _gpu_counters()
    bw = _read_bw_sample(bw_proc, 1.0)
    busy = {}
    for n, cpus in nodes.items():
        db = sum(t1[c][0] - t0[c][0] for c in cpus if c in t0)
        dt = sum(t1[c][1] - t0[c][1] for c in cpus if c in t0)
        busy[n] = 100.0 * db / dt if dt else 0.0
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":")
        mem[k] = int(v.split()[0]) / 1024 / 1024   # GiB
    du = shutil.disk_usage(ROOT)
    return dict(
        host=socket.gethostname(),
        load=Path("/proc/loadavg").read_text().split()[:3],
        nodes={n: dict(cpus=len(c), busy=busy[n],
                       bw=(bw or {}).get(_socket_of(c[0]))) for n, c in nodes.items()},
        bw_available=bw is not None,
        mem_total=mem.get("MemTotal", 0), mem_avail=mem.get("MemAvailable", 0),
        disk_total=du.total / 2**30, disk_free=du.free / 2**30,
        gpus=gpu_info(g0, g1),
    )


# ---------------------------------------------------------------------------
# Jobs: docker clients started by run_openmc.sh
# ---------------------------------------------------------------------------

def _socket_of(cpu: int) -> int:
    try:
        return int(Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/physical_package_id").read_text())
    except OSError:
        return -1


def _boot_time() -> float:
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("btime"):
            return float(line.split()[1])
    return 0.0


def _opt(args: list[str], flag: str):
    if flag in args:
        i = args.index(flag)
        return args[i + 1] if i + 1 < len(args) else None
    return None


def _cycle_run_dir(args: list[str]) -> str | None:
    """Run directory a cycle_runner command line writes to (same rule as its CLI)."""
    if "fuel_cycle.cycle_runner" not in args:
        return None
    rest = args[args.index("fuel_cycle.cycle_runner") + 1:]
    if _opt(rest, "--run-dir"):
        return Path(_opt(rest, "--run-dir")).name
    loadout = next((a for a in rest if a.endswith(".json")), "core_loadouts/prism_breakeven.json")
    try:
        doc = json.loads((ROOT / loadout).read_text())
    except (OSError, ValueError):
        doc = {}
    pins = "--pins" in rest or bool(doc.get("pin_level"))
    zones = int(_opt(rest, "--axial-zones") or doc.get("axial_zones", 1))
    profile = _opt(rest, "--profile") or "standard"
    shuffle = _opt(rest, "--shuffle") or doc.get("fuel_cycle", {}).get("shuffle", "in_place")
    rods = ("--rods" in rest or bool(doc.get("fuel_cycle", {}).get("rod_program"))) and "--no-rods" not in rest
    detail = (("__pins" if pins else "") + (f"__z{zones}" if zones > 1 else "")
              + ("" if shuffle == "in_place" else f"__sh-{shuffle}") + ("__rods" if rods else ""))
    name = Path(loadout).stem
    return f"{name}__cycles{detail}" + ("" if profile == "standard" else f"__{profile}")


def jobs() -> list[dict]:
    out = []
    clk = os.sysconf("SC_CLK_TCK")
    boot = _boot_time()
    for p in glob.glob("/proc/[0-9]*"):
        try:
            argv = Path(p, "cmdline").read_bytes().split(b"\0")
            argv = [a.decode(errors="replace") for a in argv if a]
            if len(argv) < 3 or Path(argv[0]).name != "docker" or argv[1] != "run" \
                    or "prism-openmc" not in argv or JUPYTER_CONTAINER in argv:
                continue
            stat = Path(p, "stat").read_text().rsplit(")", 1)[1].split()
            started = boot + int(stat[19]) / clk
            try:
                log = os.readlink(f"{p}/fd/1")
            except OSError:
                log = ""
        except OSError:
            continue
        inner = argv[argv.index("--", argv.index("prism-openmc")) + 1:] if "--" in argv[argv.index("prism-openmc"):] else []
        node = next((a.split("=")[1] for a in argv if a.startswith("--cpuset-mems=")), "?")
        threads = next((a.split("=")[1] for a in argv if a.startswith("OMP_NUM_THREADS=")), "?")
        name = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--name"),
                    next((a.split("=", 1)[1] for a in argv if a.startswith("--name=")), ""))
        out.append(dict(pid=int(Path(p).name), node=node, threads=threads, started=started, name=name,
                        cmd=" ".join(inner), log=log if log.startswith("/") else "",
                        run_dir=_cycle_run_dir(inner)))
    return sorted(out, key=lambda j: j["started"])


def log_tail(path: str, n: int = 6) -> list[str]:
    """Last meaningful lines of a log (OpenMC batch lines and banners dropped)."""
    if not path or not os.path.exists(path):
        return []
    with open(path, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 200_000))
        lines = f.read().decode(errors="replace").splitlines()
    keep = [l for l in lines if l.strip() and not re.match(r"\s+\d+/\d+\s", l)
            and "WARNING: Negative value" not in l and "UCX" not in l
            and not re.match(r"\s*[%#]+\s*$", l)]
    return keep[-n:]


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def _default_timesteps(length: float, max_step: float = 60.0) -> list[float]:
    lead = [5.0, 25.0]
    rest = length - sum(lead)
    if rest <= 0:
        return [length]
    n = math.ceil(rest / max_step)
    return lead + [rest / n] * n


def _rel_range(v: list[float]) -> float:
    m = sum(v) / len(v) if v else 0.0
    return (max(v) - min(v)) / m if m else 0.0


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def run_info(run: Path, job: dict | None) -> dict:
    state = _read_json(run / "cycle_state.json") or {}
    cfg = _read_json(run / "run_config.json") or {}
    detail = _read_json(run / "model_detail.json") or {"pin_level": False, "axial_zones": 1}
    if not state:   # first cycle still running: name the loadout from the config
        state = {"loadout_name": Path(cfg.get("loadout", "")).stem}
    records = state.get("cycle_records", [])
    current = state.get("current_cycle", 0)

    # timesteps: run_config, else the most files any finished cycle wrote, else the default rule
    steps = cfg.get("timesteps_days")
    if current == 0 and cfg.get("first_cycle_timesteps_days"):   # shorter startup cycle
        steps = cfg["first_cycle_timesteps_days"]
    n_sp = len(steps) + 1 if steps else None
    if n_sp is None:
        done = [len(glob.glob(str(run / f"cycle_{r['cycle']:03d}" / "openmc_simulation_n*.h5")))
                for r in records[-3:]]
        n_sp = max(done) if done and max(done) > 0 else None
    if n_sp is None:
        loadout = ROOT / "core_loadouts" / (state.get("loadout_name", "") + ".json")
        length = (_read_json(loadout) or {}).get("cycle_length_days", 365)
        n_sp = len(_default_timesteps(length)) + 1

    cdir = run / f"cycle_{current:03d}"
    sp_now = len(glob.glob(str(cdir / "openmc_simulation_n*.h5")))
    phase = ("reload search" if (cdir / "reload_search").exists()
             else f"rod search, step {len((_read_json(cdir / 'rod_program.json') or {}).get('steps', []))}"
             if (cdir / "rod_search").exists()
             else f"depletion {min(sp_now, n_sp)}/{n_sp} transports" if cdir.exists() else "queued")

    # cycle end times -> mean cycle duration (last 3)
    ends = []
    for r in records:
        f = run / f"cycle_{r['cycle']:03d}" / "reload_search.json"
        if not f.exists():
            f = run / f"cycle_{r['cycle']:03d}" / "depletion_results.h5"
        if f.exists():
            ends.append(f.stat().st_mtime)
    durations = [b - a for a, b in zip(ends, ends[1:])][-3:]
    cycle_s = sum(durations) / len(durations) if durations else None
    if cycle_s is None and job and records:
        cycle_s = (ends[-1] - job["started"]) / len(records) if ends else None
    if cycle_s is None and job and not records and sp_now > 0:   # first cycle: extrapolate
        cycle_s = (time.time() - job["started"]) / (sp_now / n_sp)

    k_target = cfg.get("k_target")
    if k_target is None:
        rs = sorted(run.glob("cycle_*/reload_search.json"))
        k_target = (_read_json(rs[-1]) or {}).get("k_target", 1.005) if rs else 1.005
    k_max = cfg.get("k_max", 1.010 if k_target <= 1.006 else round(k_target + 0.01, 4))
    target_cycles = cfg.get("target_cycles")

    eq = equilibrium(records)
    last_mtime = max([p.stat().st_mtime for p in run.glob("cycle_*")] + [run.stat().st_mtime])
    if job:
        status = "running"
    elif eq:
        status = "equilibrium"
    elif target_cycles and current >= target_cycles:
        status = "complete"
    elif records and not target_cycles and len(records) >= 20:
        status = "complete"
    else:
        status = "stopped"

    eta = None
    if job and cycle_s and target_cycles:
        frac_now = min(sp_now / n_sp, 1.0) if phase.startswith("depletion") else 0.95
        eta = (target_cycles - current - frac_now) * cycle_s

    return dict(
        name=run.name, path=run, loadout=state.get("loadout_name", ""), records=records,
        current=current, target_cycles=target_cycles, phase=phase, status=status,
        cycle_s=cycle_s, eta_s=eta, k_target=k_target, k_max=k_max, cfg=cfg, detail=detail,
        burnup=_read_json(run / "burnup" / "burnup_summary.json"), job=job,
        last_mtime=last_mtime, equilibrium=eq, rod=cfg.get("rod_program"),
    )


def equilibrium(records: list[dict], window: int = 3) -> bool:
    """Same criteria as BatchManager.is_at_equilibrium (T7.1)."""
    if len(records) < window:
        return False
    r = records[-window:]
    k = [x["boec_keff"] for x in r]
    if (max(k) - min(k)) * 1e5 >= 100:
        return False
    cr = [x["conversion_ratio"] for x in r if x.get("conversion_ratio") is not None]
    if len(cr) == window and _rel_range(cr) >= 0.01:
        return False
    if _rel_range([x["tru_mass_kg"] for x in r]) >= 0.01:
        return False
    if _rel_range([x.get("reload_scale", 1.0) for x in r]) >= 0.02:
        return False
    return True


# ---------------------------------------------------------------------------
# Testing status (PRISM_Simulation_Testing_Requirements.md)
# ---------------------------------------------------------------------------

def tests(run: dict, targets: dict) -> list[tuple[str, str, str]]:
    """[(test id, status pass|fail|pending|na, detail)]"""
    rec = run["records"]
    out = []
    last3 = rec[-3:]

    if len(rec) < 2:
        out.append(("T1.1", "pending", "needs a searched reload"))
    elif run.get("rod"):   # the bank holds k = rod target; the reload target is rods-out excess
        k, kt = rec[-1]["boec_keff"], run["rod"]["k_target"]
        d = (k - kt) * 1e5
        out.append(("T1.1", "pass" if abs(d) <= 200 else "fail",
                    f"BOEC k {k:.5f} with the bank at {(rec[-1].get('rod_insertion') or [0])[0]:.2f}, "
                    f"{d:+.0f} pcm from the rod target {kt} (reload target {run['k_target']} rods out)"))
    else:
        k = rec[-1]["boec_keff"]
        d = (k - run["k_target"]) * 1e5
        out.append(("T1.1", "pass" if abs(d) <= 200 else "fail",
                    f"BOEC k {k:.5f}, {d:+.0f} pcm from target {run['k_target']}"))

    if not rec:
        out.append(("T1.2", "pending", "no cycle yet"))
    else:
        worst = min(last3, key=lambda r: r["eoec_keff"])
        ok = worst["eoec_keff"] + 2 * worst["eoec_keff_unc"] >= 1.0
        out.append(("T1.2", "pass" if ok else "fail",
                    f"lowest EOEC k (last 3) {worst['eoec_keff']:.5f} ± {worst['eoec_keff_unc']:.5f}"))

    crs = [r["conversion_ratio"] for r in last3 if r.get("conversion_ratio") is not None]
    if targets.get("cr") is None:
        out.append(("T1.4", "na", "no published CR" + (f"; CR {crs[-1]:.3f}" if crs else "")))
    elif not crs:
        out.append(("T1.4", "pending", "no CR yet"))
    else:
        cr = sum(crs) / len(crs)
        dev = cr / targets["cr"] - 1
        out.append(("T1.4", "pass" if abs(dev) <= 0.05 else "fail",
                    f"CR {cr:.3f} (last {len(crs)}) vs {targets['cr']:.2f}: {dev:+.1%}"))

    bu = (run["burnup"] or [])[-3:]
    if targets.get("avg_burnup") is None:
        out.append(("T2.1", "na", "no published burnup" + (f"; avg {bu[-1]['avg_mwd_kg']:.1f}" if bu else "")))
    elif not bu:
        out.append(("T2.1", "pending", "no burnup table (fuel_cycle.burnup_map)"))
    else:
        avg = sum(b["avg_mwd_kg"] for b in bu) / len(bu)
        d = avg - targets["avg_burnup"]
        out.append(("T2.1", "pass" if abs(d) <= 5 else "fail",
                    f"avg discharge {avg:.1f} vs {targets['avg_burnup']} MWd/kg ({d:+.1f})"))
    if targets.get("peak_burnup") is None:
        out.append(("T2.2", "na", "no published peak" + (f"; peak {bu[-1]['peak_mwd_kg']:.1f}" if bu else "")))
    elif not bu:
        out.append(("T2.2", "pending", "no burnup table"))
    else:
        pk = max(b["peak_mwd_kg"] for b in bu)
        lim = 1.05 * targets["peak_burnup"]
        out.append(("T2.2", "pass" if pk <= lim else "fail",
                    f"peak discharge {pk:.1f} vs limit {lim:.1f} MWd/kg"))

    if not rec:
        out.append(("T5.1", "pending", "no cycle yet"))
    else:
        s = rec[-1]["boec_keff_unc"] * 1e5
        out.append(("T5.1", "pass" if s <= 15 else "fail", f"BOEC k σ {s:.0f} pcm (limit 15)"))

    if run["equilibrium"]:
        out.append(("T7.1", "pass", f"stable over cycles {rec[-3]['cycle']}–{rec[-1]['cycle']}"))
    elif run["status"] in ("complete", "stopped") and len(rec) >= 3:
        out.append(("T7.1", "fail", f"{len(rec)} cycles, never stable over 3"))
    else:
        out.append(("T7.1", "pending", f"{len(rec)} cycles, not yet stable"))

    # T3.6 stuck-rod shutdown margin: a safety limit, so every cycle counts (not the last 3)
    need = float(run["cfg"].get("stuck_rod_margin_pcm") or 1000.0)
    sr = [r for r in rec if r.get("stuck_rod_margin_pcm") is not None]
    if not sr:
        out.append(("T3.6", "pending" if run.get("rod") else "na",
                    "no stuck-rod check yet (runs from 2026-12-19)" if run.get("rod") else "no movable bank"))
    else:
        w = min(sr, key=lambda r: r["stuck_rod_margin_pcm"])
        k = w.get("stuck_rod_k") or 1.0
        sd = (w.get("stuck_rod_k_unc") or 0.0) / k ** 2 * 1e5
        ok = w["stuck_rod_margin_pcm"] - 2 * sd >= need
        out.append(("T3.6", "pass" if ok else "fail",
                    f"worst shutdown margin {w['stuck_rod_margin_pcm']:.0f} ± {sd:.0f} pcm with rod "
                    f"({w.get('stuck_rod_slot')}) stuck out, cycle {w['cycle']} (need {need:.0f}; "
                    f"{len(sr)} cycle(s) checked)"
                    + (f"; end of absorber life (-{float(run['cfg'].get('stuck_rod_eol_allowance_pcm') or 1500):.0f} "
                       f"pcm, reported only): {w['stuck_rod_margin_eol_pcm']:.0f} pcm"
                       if w.get("stuck_rod_margin_eol_pcm") is not None else "")))

    if rec:
        kmax = max(r["boec_keff"] for r in rec)
        out.append(("T7.4", "pass" if kmax <= run["k_max"] else "fail",
                    f"max BOEC k {kmax:.5f} (halt above {run['k_max']})"))
    return out


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

CSS = """
.viz-root { color-scheme: light;
  --page:#f9f9f9; --surface-1:#ffffff; --text-primary:#191919; --text-secondary:#666666;
  --grid:#e7e7e7; --axis:#c2c2c2; --series-1:#257de0; --series-2:#f47230; --series-3:#00b894;
  --good:#0aac23; --warning:#fbb315; --serious:#f18a59; --critical:#dc3c3d; --muted-chip:#e9e9e9; }
@media (prefers-color-scheme: dark) { :root:where(:not([data-theme="light"])) .viz-root { color-scheme: dark;
  --page:#0b0b0b; --surface-1:#191919; --text-primary:#efefef; --text-secondary:#9c9c9c;
  --grid:#303030; --axis:#474747; --series-1:#338ced; --series-2:#f47230; --series-3:#00b894; --muted-chip:#2a2a2a; } }
body { margin:0; }
.viz-root { background:var(--page); color:var(--text-primary); font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
  padding:20px 28px 40px; min-height:100vh; box-sizing:border-box; }
h1 { font-size:20px; margin:0 0 2px; } h2 { font-size:16px; margin:28px 0 10px; }
.sub { color:var(--text-secondary); font-size:12.5px; }
.tiles { display:flex; gap:12px; flex-wrap:wrap; }
.tile { background:var(--surface-1); border-radius:8px; padding:12px 16px; min-width:170px; box-shadow:0 0 0 1px var(--grid); }
.tile .v { font-size:24px; font-weight:600; } .tile .l { color:var(--text-secondary); font-size:12px; }
.bar { height:6px; background:var(--grid); border-radius:3px; overflow:hidden; margin-top:6px; }
.bar > span { display:block; height:100%; background:var(--series-1); border-radius:3px; }
table { border-collapse:collapse; width:100%; background:var(--surface-1); border-radius:8px; overflow:hidden;
  box-shadow:0 0 0 1px var(--grid); }
th, td { text-align:left; padding:7px 10px; border-bottom:1px solid var(--grid); vertical-align:top; font-size:13px; }
th { color:var(--text-secondary); font-weight:500; font-size:12px; }
td.num { font-variant-numeric:tabular-nums; white-space:nowrap; }
code, .mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }
.chip { display:inline-flex; align-items:center; gap:4px; padding:1px 8px; border-radius:10px; font-size:12px;
  white-space:nowrap; margin:1px 2px 1px 0; }
.s-pass { background:var(--good); color:#fff; } .s-fail { background:var(--critical); color:#fff; }
.s-pending { background:var(--warning); color:#0b0b0b; } .s-na { background:var(--muted-chip); color:var(--text-secondary); }
.s-running { background:var(--series-1); color:#fff; } .s-stopped { background:var(--serious); color:#0b0b0b; }
.s-equilibrium, .s-complete { background:var(--good); color:#fff; }
.mission { background:var(--surface-1); border-radius:8px; box-shadow:0 0 0 1px var(--grid); padding:14px 16px; margin-bottom:14px; }
.mission h3 { margin:0; font-size:15px; } .mission .lo { color:var(--text-secondary); font-size:12px; }
details { margin-top:10px; border-top:1px solid var(--grid); padding-top:8px; }
summary { cursor:pointer; list-style:none; display:flex; flex-wrap:wrap; gap:10px; align-items:center; }
summary::-webkit-details-marker { display:none; }
summary .rn { font-weight:600; } .charts { display:flex; flex-wrap:wrap; gap:18px; margin-top:8px; }
.tests td:first-child { white-space:nowrap; }
.legend { display:flex; gap:12px; font-size:12px; color:var(--text-secondary); margin:4px 0 0 4px; }
.legend i { display:inline-block; width:14px; height:2px; vertical-align:middle; margin-right:4px; }
.tail { white-space:pre-wrap; color:var(--text-secondary); margin:4px 0 0; }
.empty { color:var(--text-secondary); font-style:italic; }
svg text { fill:var(--text-secondary); font-size:11px; }
svg .dl { fill:var(--text-primary); }
form.inline { display:inline; margin:0; }
button, .btn { font:inherit; font-size:12px; padding:2px 10px; border-radius:6px; cursor:pointer;
  border:1px solid var(--axis); background:var(--surface-1); color:var(--text-primary); text-decoration:none; }
button.danger { border-color:var(--critical); color:var(--critical); }
button.primary, .btn.primary { background:var(--series-1); border-color:var(--series-1); color:#fff; }
.flash { margin:12px 0 0; padding:8px 12px; border-radius:6px; background:var(--surface-1);
  box-shadow:0 0 0 1px var(--grid); white-space:pre-wrap; }
.flash.err { box-shadow:0 0 0 1px var(--critical); }
.form { display:grid; grid-template-columns:max-content minmax(220px, 420px) 1fr; gap:8px 14px; align-items:center;
  background:var(--surface-1); padding:16px; border-radius:8px; box-shadow:0 0 0 1px var(--grid); }
.form label { font-weight:500; } .form .sub { font-size:12px; }
.form input[type=text], .form input[type=number], .form select { font:inherit; padding:3px 6px; width:100%;
  box-sizing:border-box; background:var(--page); color:var(--text-primary); border:1px solid var(--axis); border-radius:4px; }
"""


# ---------------------------------------------------------------------------
# Controls (serve mode): stop a running job, add / cancel queue jobs
# ---------------------------------------------------------------------------
# Every POST must carry CONTROL_TOKEN, a random value made at server start and embedded in
# the page's forms, so another web page cannot submit them (CSRF).  The page itself is
# open to anyone who can reach the port (LAN / Tailscale): the actions are limited to
# stopping prism-openmc containers and queueing fuel_cycle.cycle_runner commands built
# from validated fields.  --read-only (CONTROL_TOKEN None) removes them.
CONTROL_TOKEN: str | None = None
# JupyterLab (deploy/prism-jupyter.service) runs in a prism-openmc container but is not a job:
# jobs()/containers() skip it, so jobq never counts a NUMA node busy for it.  The header links
# to it on the host the page was loaded from; --jupyter-port 0 drops the link.
JUPYTER_CONTAINER = "prism-jupyter"
JUPYTER_PORT = 8888
# Grafana (deploy/prism-monitoring.service, on this host) holds the time series and logs; the header
# links to it the same way (--grafana-port 0 drops the link).  The stack's prism_exporter runs in a
# prism-openmc container (compose project prism-monitoring), which containers() skips.
GRAFANA_PORT = 3000
MONITORING_PREFIX = "prism-monitoring-"
SHUFFLES = ("in_place", "out_in", "low_leakage", "flatten")   # fuel_cycle.shuffle.STRATEGIES


def _docker(*args: str, timeout: float = 90) -> subprocess.CompletedProcess:
    """docker CLI; through `sg docker` when this process lacks the group (systemd unit)."""
    cmd = ["docker", *args]
    try:
        import grp
        in_group = os.geteuid() == 0 or grp.getgrnam("docker").gr_gid in os.getgroups()
    except KeyError:
        in_group = True
    if not in_group:
        cmd = ["sg", "docker", "-c", shlex.join(cmd)]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _jobq(*args: str) -> subprocess.CompletedProcess:
    """jobq.py command (cancel --kill calls docker, so it runs with the docker group too)."""
    cmd = [sys.executable, str(ROOT / "jobq.py"), *args]
    try:
        import grp
        if os.geteuid() != 0 and grp.getgrnam("docker").gr_gid not in os.getgroups():
            cmd = ["sg", "docker", "-c", shlex.join(cmd)]
    except KeyError:
        pass
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=ROOT)


def containers() -> list[dict]:
    """Running prism-openmc containers: id, name, NUMA node, command after the entrypoint's --."""
    try:
        ids = _docker("ps", "-q", "--no-trunc", "--filter", "ancestor=prism-openmc", timeout=20).stdout.split()
        if not ids:
            return []
        docs = json.loads(_docker("inspect", *ids, timeout=20).stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    out = []
    for d in docs:
        if d.get("Name", "").lstrip("/") == JUPYTER_CONTAINER \
                or d.get("Name", "").lstrip("/").startswith(MONITORING_PREFIX):
            continue
        cmd = d.get("Config", {}).get("Cmd") or []
        inner = cmd[cmd.index("--") + 1:] if "--" in cmd else cmd
        out.append(dict(id=d["Id"], name=d.get("Name", "").lstrip("/"),
                        node=d.get("HostConfig", {}).get("CpusetMems", ""), cmd=" ".join(inner)))
    return out


def _attach_containers(js: list[dict]) -> None:
    """Give each docker-client job (from /proc) its container id/name, matched on node + command."""
    cs = containers()
    for j in js:
        c = next((c for c in cs if c["cmd"] == j["cmd"] and c["node"] == j["node"]), None) \
            or next((c for c in cs if c["cmd"] == j["cmd"]), None)
        if c:
            cs.remove(c)
            j.update(cid=c["id"], cname=c["name"])


def stop_container(cid: str) -> tuple[bool, str]:
    c = next((c for c in containers() if c["id"] == cid), None)
    if c is None:
        return False, "That container is no longer running (or is not a prism-openmc job)."
    m = re.fullmatch(r"jobq-(\d+)", c["name"])
    if m:   # a queue job: cancel it there so the scheduler records it
        r = _jobq("cancel", m.group(1), "--kill")
        return r.returncode == 0, (r.stdout + r.stderr).strip() or f"#{m.group(1)} cancelled"
    r = _docker("stop", "-t", "30", cid)
    ok = r.returncode == 0
    return ok, (f"Stopped {c['name']} ({c['cmd'][:160]}). Cycle state is saved per cycle; "
                f"rerun the same command to resume." if ok else r.stderr.strip())


def cancel_job(jid: str) -> tuple[bool, str]:
    if not jid.isdigit():
        return False, "bad job id"
    st = next((j["state"] for j in (load_queue() or {}).get("jobs", []) if str(j["id"]) == jid), None)
    if st is None:
        return False, f"no job #{jid}"
    r = _jobq("cancel", jid, *(["--kill"] if st == "running" else []))
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def queue_action(action: str, jid: str) -> tuple[bool, str]:
    """Restart (requeue, resuming from saved cycle state) or remove a stopped/failed/done job;
    `remove` with id "cancelled" clears every cancelled job."""
    if action == "remove" and jid == "cancelled":
        r = _jobq("remove", "--cancelled")
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    if action not in ("restart", "remove") or not jid.isdigit():
        return False, "bad request"
    st = next((j["state"] for j in (load_queue() or {}).get("jobs", []) if str(j["id"]) == jid), None)
    if st is None:
        return False, f"no job #{jid}"
    if st not in ("cancelled", "failed", "done"):
        return False, f"#{jid} is {st}"
    r = _jobq(action, jid)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def loadouts() -> list[str]:
    return sorted(p.name for p in (ROOT / "core_loadouts").glob("*.json"))


def _field(form: dict, key: str) -> str:
    return (form.get(key) or [""])[0].strip()


def add_job(form: dict) -> tuple[bool, str]:
    """Queue a fuel_cycle.cycle_runner job from the /add form (fields validated, no free text)."""
    try:
        lo = _field(form, "loadout")
        if lo not in loadouts():
            raise ValueError(f"unknown loadout {lo!r}")
        argv = ["python", "-m", "fuel_cycle.cycle_runner", f"core_loadouts/{lo}"]
        prof = _field(form, "profile")
        if prof not in PROFILES:
            raise ValueError("bad profile")
        argv += ["--profile", prof]
        cyc = int(_field(form, "cycles") or 20)
        if not 1 <= cyc <= 200:
            raise ValueError("cycles must be 1-200")
        argv += ["--cycles", str(cyc)]
        sp = _field(form, "search_profile")
        if sp:
            if sp not in PROFILES:
                raise ValueError("bad search profile")
            argv += ["--search-profile", sp]
        if _field(form, "pins"):
            argv.append("--pins")
        z = _field(form, "axial_zones")
        if z:
            if not 1 <= int(z) <= 20:
                raise ValueError("axial zones must be 1-20")
            argv += ["--axial-zones", str(int(z))]
        sh = _field(form, "shuffle")
        if sh:
            if sh not in SHUFFLES:
                raise ValueError("bad shuffle")
            argv += ["--shuffle", sh]
        rods = _field(form, "rods")
        if rods in ("on", "off"):
            argv.append("--rods" if rods == "on" else "--no-rods")
        for key, flag, lo_, hi in (("k_target", "--k-target", 0.9, 1.2), ("k_max", "--k-max", 0.9, 1.3),
                                   ("rod_k_target", "--rod-k-target", 0.9, 1.1),
                                   ("max_step_days", "--max-step-days", 1, 400)):
            v = _field(form, key)
            if v:
                f = float(v)
                if not lo_ <= f <= hi:
                    raise ValueError(f"{key} must be in [{lo_}, {hi}]")
                argv += [flag, repr(f)]
        if _field(form, "no_stop"):
            argv.append("--no-stop")

        q = []
        node = _field(form, "node") or "any"
        if node not in ("any", "0", "1"):
            raise ValueError("bad node")
        q += ["--node", node]
        tgt = _field(form, "target") or "local"
        if tgt not in ("local", "cloud"):
            raise ValueError("bad target")
        q += ["--target", tgt]
        after = _field(form, "after")
        if after:
            if not re.fullmatch(r"\d+(,\d+)*", after):
                raise ValueError("after: job ids like 3 or 3,4")
            q += ["--after", after]
        name = _field(form, "name")
        if name:
            if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,120}", name):
                raise ValueError("name: letters, digits, _ . + - only")
            q += ["--name", name]
        if _field(form, "hold"):
            q.append("--hold")
        if _field(form, "top"):
            q.append("--top")
    except ValueError as exc:
        return False, f"Not queued: {exc}"
    r = _jobq("add", *q, "--", *argv)
    return r.returncode == 0, ((r.stdout + r.stderr).strip() + "\n" + shlex.join(argv)).strip()


def _token_input() -> str:
    return f'<input type="hidden" name="token" value="{CONTROL_TOKEN}">'


def post_button(action: str, fields: dict, label: str, confirm: str, cls: str = "danger") -> str:
    if CONTROL_TOKEN is None:
        return ""
    hidden = "".join(f'<input type="hidden" name="{k}" value="{esc(v)}">' for k, v in fields.items())
    return (f'<form class="inline" method="post" action="{action}" '
            f'onsubmit="return confirm({esc(json.dumps(confirm))})">{_token_input()}{hidden}'
            f'<button class="{cls}" type="submit">{esc(label)}</button></form>')


def add_page(msg: str = "") -> str:
    """Form to queue a cycle-runner job (no auto-refresh, so typing isn't lost)."""
    missions = {Path(m["loadout"]).name for m in json.loads((ROOT / "missions.json").read_text())["missions"]}
    los = loadouts()
    ordered = [l for l in los if l in missions] + [l for l in los if l not in missions]
    opt = lambda vals, sel="": "".join(f'<option value="{esc(v)}"{" selected" if v == sel else ""}>'
                                       f'{esc(v or "(loadout default)")}</option>' for v in vals)
    rows = [
        ("Loadout", f'<select name="loadout">{opt(ordered)}</select>',
         "mission loadouts first; its fuel_cycle block sets feed, reload mode, k targets, shuffle, rods"),
        ("Profile", f'<select name="profile">{opt(PROFILES, "cycle")}</select>', "depletion transport statistics"),
        ("Cycles", '<input type="number" name="cycles" value="5" min="1" max="200">',
         "maximum cycles (stops early at equilibrium unless ticked below)"),
        ("Search profile", f'<select name="search_profile">{opt([""] + list(PROFILES))}</select>',
         "reload / rod search solves (default quick)"),
        ("Pin level", '<input type="checkbox" name="pins" value="1">', "--pins"),
        ("Axial zones", '<input type="number" name="axial_zones" min="1" max="20" placeholder="loadout">', "--axial-zones"),
        ("Shuffle", f'<select name="shuffle">{opt([""] + list(SHUFFLES))}</select>', "--shuffle"),
        ("Rod programme", f'<select name="rods">{opt(["", "on", "off"])}</select>',
         "move the control bank each step to hold k (needs a loadout with pinned absorbers, *_rods.json)"),
        ("k target", '<input type="text" name="k_target" placeholder="loadout">', "reload BOEC k (rods out)"),
        ("k max", '<input type="text" name="k_max" placeholder="loadout">', "T7.4 halt"),
        ("Rod k target", '<input type="text" name="rod_k_target" placeholder="1.0">', "k the bank holds"),
        ("Max step days", '<input type="text" name="max_step_days" placeholder="60">', ""),
        ("Run all cycles", '<input type="checkbox" name="no_stop" value="1">', "--no-stop"),
        ("Node", f'<select name="node">{opt(["any", "0", "1"], "any")}</select>', "NUMA node"),
        ("Target", f'<select name="target">{opt(["local", "cloud"], "local")}</select>', "cloud = GCE spot VM"),
        ("After jobs", '<input type="text" name="after" placeholder="e.g. 14,15">', "start when these finish"),
        ("Name", '<input type="text" name="name" placeholder="default: the run directory">', "log is logs/&lt;name&gt;.log"),
        ("Hold", '<input type="checkbox" name="hold" value="1">', "queue without starting (jobq.py release ID)"),
        ("Top of queue", '<input type="checkbox" name="top" value="1">', ""),
    ]
    body = "".join(f'<label>{a}</label><div>{b}</div><div class="sub">{c}</div>' for a, b, c in rows)
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>Queue a cycle run</title>'
            f"<style>{CSS}</style></head><body><div class='viz-root'>"
            "<h1>Queue a cycle run</h1><div class='sub'><a href='/'>← status</a> · "
            "python -m fuel_cycle.cycle_runner via jobq.py add</div>"
            + (f"<div class='flash err'>{esc(msg)}</div>" if msg else "")
            + f"<h2>Job</h2><form method='post' action='/add'>{_token_input()}<div class='form'>{body}</div>"
            "<p><button class='primary' type='submit'>Add to queue</button></p></form></div></body></html>")


def esc(x) -> str:
    return html.escape(str(x))


def dur(s: float | None) -> str:
    if s is None:
        return "–"
    s = int(s)
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400 * 2:
        return f"{s / 3600:.1f} h"
    return f"{s / 86400:.1f} d"


def ago(t: float) -> str:
    return dur(time.time() - t) + " ago"


def chip(status: str, text: str | None = None, title: str = "") -> str:
    icon = {"pass": "✓", "fail": "✕", "pending": "…", "na": "–", "running": "▶",
            "stopped": "■", "equilibrium": "✓", "complete": "✓"}.get(status, "")
    return (f'<span class="chip s-{status}" title="{esc(title)}">{icon} {esc(text or status)}</span>')


def line_chart(series: list[tuple[str, str, list[tuple[float, float]]]], title: str,
               ref: tuple[float, str] | None = None, fmt: str = "{:.3f}",
               w: int = 360, h: int = 190) -> str:
    """Small line chart. series: (label, css colour var, [(x, y)]); ref: (y, label) dashed line."""
    pts = [p for _, _, s in series for p in s]
    if not pts:
        return ""
    ys = [y for _, y in pts] + ([ref[0]] if ref else [])
    xs = [x for x, _ in pts]
    y0, y1 = min(ys), max(ys)
    pad = (y1 - y0) * 0.12 or abs(y0) * 0.01 or 0.01
    y0, y1 = y0 - pad, y1 + pad
    x0, x1 = min(xs), max(max(xs), min(xs) + 1)
    L, R, T, B = 46, 70, 10, 24
    X = lambda x: L + (x - x0) / (x1 - x0) * (w - L - R)
    Y = lambda y: T + (y1 - y) / (y1 - y0) * (h - T - B)
    g = [f'<svg width="{w}" height="{h}" role="img" aria-label="{esc(title)}">']
    for i in range(5):
        yv = y0 + (y1 - y0) * i / 4
        g.append(f'<line x1="{L}" x2="{w - R}" y1="{Y(yv):.1f}" y2="{Y(yv):.1f}" stroke="var(--grid)" stroke-width="1"/>')
        g.append(f'<text x="{L - 6}" y="{Y(yv) + 4:.1f}" text-anchor="end">{fmt.format(yv)}</text>')
    g.append(f'<line x1="{L}" x2="{w - R}" y1="{h - B}" y2="{h - B}" stroke="var(--axis)"/>')
    step = max(1, math.ceil((x1 - x0) / 8))
    for xv in range(int(x0), int(x1) + 1, step):
        g.append(f'<text x="{X(xv):.1f}" y="{h - 8}" text-anchor="middle">{xv}</text>')
    if ref:
        g.append(f'<line x1="{L}" x2="{w - R}" y1="{Y(ref[0]):.1f}" y2="{Y(ref[0]):.1f}" '
                 f'stroke="var(--text-secondary)" stroke-dasharray="4 3" stroke-width="1"/>')
        g.append(f'<text x="{w - R + 4}" y="{Y(ref[0]) + 4:.1f}">{esc(ref[1])}</text>')
    for label, col, s in series:
        if not s:
            continue
        path = " ".join(f"{'M' if i == 0 else 'L'}{X(x):.1f},{Y(y):.1f}" for i, (x, y) in enumerate(s))
        g.append(f'<path d="{path}" fill="none" stroke="var({col})" stroke-width="2" stroke-linejoin="round"/>')
        for x, y in s:
            g.append(f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="4" fill="var({col})" '
                     f'stroke="var(--surface-1)" stroke-width="2"><title>{esc(label)} · cycle {x:g}: '
                     f'{fmt.format(y)}</title></circle>')
        lx, ly = s[-1]
        if len(series) > 1 or not ref:
            g.append(f'<text class="dl" x="{X(lx) + 7:.1f}" y="{Y(ly) + 4:.1f}">{esc(label)}</text>')
    g.append("</svg>")
    legend = ""
    if len(series) > 1:
        legend = '<div class="legend">' + "".join(
            f'<span><i style="background:var({c})"></i>{esc(l)}</span>' for l, c, _ in series) + "</div>"
    return f'<div><div class="sub">{esc(title)}</div>{legend}{"".join(g)}</div>'


def run_block(r: dict, targets: dict, open_: bool) -> str:
    rec = r["records"]
    d = r["detail"]
    variant = []
    variant.append("pins" if d.get("pin_level") else "smeared")
    variant.append(f"{d.get('axial_zones', 1)} zone" + ("s" if d.get("axial_zones", 1) > 1 else ""))
    prof = r["cfg"].get("profile") or next((p for p in PROFILES if r["name"].endswith("__" + p)), "standard")
    variant.append(f"{prof} profile")
    if r["cfg"].get("shuffle", "in_place") != "in_place":
        variant.append(f"{r['cfg']['shuffle']} shuffle")
    if r.get("rod"):
        variant.append(f"rod programme (k = {r['rod']['k_target']})")
    goal = r["target_cycles"]
    prog = f"{len(rec)}" + (f"/{goal}" if goal else "") + " cycles"
    pct = 100 * len(rec) / goal if goal else 0
    last = rec[-1] if rec else None
    tl = tests(r, targets)

    head = [f'<span class="rn mono">{esc(r["name"])}</span>', chip(r["status"]),
            f'<span class="sub">{esc(" · ".join(variant))}</span>',
            f'<span class="sub">{esc(prog)}</span>']
    if r["status"] == "running":
        head.append(f'<span class="sub">now: cycle {r["current"]} {esc(r["phase"])}'
                    f' · {dur(r["cycle_s"])}/cycle · ETA {dur(r["eta_s"])}</span>')
    else:
        head.append(f'<span class="sub">last write {ago(r["last_mtime"])}</span>')
    head.append("<span>" + "".join(chip(s, t, det) for t, s, det in tl) + "</span>")

    body = []
    if goal:
        body.append(f'<div class="bar" title="{len(rec)} of {goal} cycles"><span style="width:{pct:.0f}%"></span></div>')
    if last:
        kv = [("BOEC k", f"{last['boec_keff']:.5f} ± {last['boec_keff_unc']:.5f}"),
              ("EOEC k", f"{last['eoec_keff']:.5f} ± {last['eoec_keff_unc']:.5f}"),
              ("CR", f"{last['conversion_ratio']:.3f}" if last.get("conversion_ratio") is not None else "–"),
              ("in-core TRU", f"{last['tru_mass_kg']:.0f} kg"),
              ("reload scale", f"{last.get('reload_scale', 1):.4f}"),
              ("external TRU", f"{last.get('external_tru_kg', 0):.0f} kg"),
              ("enriched U", f"{last.get('enriched_u_kg', 0):.0f} kg")]
        if last.get("rod_insertion"):
            ins = last["rod_insertion"]
            kv.append(("bank insertion BOC → last step", f"{ins[0]:.2f} → {ins[-1]:.2f}"))
        body.append('<div class="sub" style="margin-top:6px">Last cycle (' + str(last["cycle"]) + "): " +
                    " · ".join(f"{k} <b>{esc(v)}</b>" for k, v in kv) + "</div>")
        k_s = [("BOEC", "--series-1", [(x["cycle"], x["boec_keff"]) for x in rec]),
               ("EOEC", "--series-2", [(x["cycle"], x["eoec_keff"]) for x in rec])]
        kref = r["rod"]["k_target"] if r.get("rod") else r["k_target"]
        charts = [line_chart(k_s, "k-eff by cycle", ref=(kref, f"target {kref}"), fmt="{:.3f}")]
        ins = [(x["cycle"], x["rod_insertion"][0]) for x in rec if x.get("rod_insertion")]
        if ins:
            charts.append(line_chart(
                [("BOC", "--series-1", ins),
                 ("EOC", "--series-2", [(x["cycle"], x["rod_insertion"][-1]) for x in rec if x.get("rod_insertion")])],
                "Control bank insertion (fraction of height)", fmt="{:.2f}"))
        cr = [(x["cycle"], x["conversion_ratio"]) for x in rec if x.get("conversion_ratio") is not None]
        if cr:
            charts.append(line_chart([("CR", "--series-1", cr)], "Conversion ratio by cycle",
                                     ref=(targets["cr"], f"Triplett {targets['cr']}") if targets.get("cr") else None))
        if r["burnup"]:
            bu = r["burnup"]
            b_s = [("average", "--series-1", [(b["cycle"], b["avg_mwd_kg"]) for b in bu]),
                   ("peak", "--series-2", [(b["cycle"], b["peak_mwd_kg"]) for b in bu])]
            charts.append(line_chart(b_s, "Discharge burnup (MWd/kg HM)", fmt="{:.0f}",
                                     ref=(targets["avg_burnup"], f"avg {targets['avg_burnup']}") if targets.get("avg_burnup") else None))
        body.append('<div class="charts">' + "".join(charts) + "</div>")
    else:
        body.append('<p class="empty">No completed cycle yet.</p>')
    body.append('<table class="tests" style="margin-top:8px"><tr><th>Test</th><th>Status</th><th>Detail</th></tr>' +
                "".join(f"<tr><td>{t}</td><td>{chip(s)}</td><td>{esc(det)}</td></tr>" for t, s, det in tl) + "</table>")
    if r["job"]:
        tail = log_tail(r["job"]["log"])
        body.append(f'<div class="sub" style="margin-top:8px">log <code>{esc(r["job"]["log"])}</code></div>'
                    f'<pre class="tail mono">{esc(chr(10).join(tail))}</pre>')
    return (f'<details{" open" if open_ else ""}><summary>{"".join(head)}</summary>{"".join(body)}</details>')


def finished_jobs(doc: dict | None, run_names: set[str]) -> list[dict]:
    """Done queue jobs whose output isn't already shown as a cycle run (newest first)."""
    out = []
    for j in (doc or {}).get("jobs", []):
        if j["state"] != "done":
            continue
        rd = j.get("run_dir") or (j["name"] if (RUNS / j["name"]).is_dir() else None)
        if rd and rd in run_names:
            continue                  # its run dir has a full run block already
        out.append(dict(j, out_dir=rd if rd and (RUNS / rd).is_dir() else None,
                        loadouts={Path(a).stem for a in j["argv"] if a.endswith(".json")}))
    out.sort(key=lambda j: j.get("ended_at", ""), reverse=True)
    return out


def job_block(j: dict) -> str:
    where = "cloud " + j.get("machine", "") if j.get("backend") == "cloud" else f"node {j.get('node_used')}"
    ended = datetime.fromisoformat(j["ended_at"]).timestamp()
    took = ended - datetime.fromisoformat(j["started_at"]).timestamp() if j.get("started_at") else None
    head = [f'<span class="rn mono">{esc(j["name"])}</span>', chip("pass", "done"),
            f'<span class="sub">queue job #{j["id"]} · {esc(where)} · took {dur(took)} · finished {ago(ended)}</span>']
    body = [f'<div class="sub">command <code>{esc(" ".join(j["argv"]))}</code></div>']
    if j.get("out_dir"):
        body.append(f'<div class="sub">output <code>runs/{esc(j["out_dir"])}</code></div>')
    if j.get("log"):
        body.append(f'<div class="sub" style="margin-top:6px">log <code>{esc(j["log"])}</code></div>'
                    f'<pre class="tail mono">{esc(chr(10).join(log_tail(str(ROOT / j["log"]))))}</pre>')
    return f'<details><summary>{"".join(head)}</summary>{"".join(body)}</details>'


def load_queue() -> dict | None:
    try:
        return json.loads((ROOT / "queue" / "queue.json").read_text())
    except (OSError, ValueError):
        return None


def queue_section(doc: dict | None) -> str:
    """Waiting / running jobs, plus failed or cancelled ones until they are removed (or, read-only,
    from the last 24 h), from queue/queue.json (written by jobq.py).  Finished jobs move to their
    mission / Other runs."""
    if doc is None:
        return "<h2>Job queue</h2><p class='empty'>No queue yet (python3 jobq.py add -- …).</p>"
    paused = (ROOT / "queue" / "PAUSED").exists()
    by_id = {j["id"]: j for j in doc["jobs"]}
    controls = CONTROL_TOKEN is not None
    recent = time.time() - 86400
    rows = [j for j in doc["jobs"] if j["state"] in ("queued", "held", "running")
            or (j["state"] in ("failed", "cancelled")
                and (controls or (j.get("ended_at")
                                  and datetime.fromisoformat(j["ended_at"]).timestamp() > recent)))]
    look = {"running": ("running", "running"), "queued": ("pending", "queued"), "held": ("na", "held"),
            "done": ("pass", "done"), "failed": ("fail", "failed"), "cancelled": ("stopped", "cancelled")}
    add = (" <a class='btn primary' href='/add'>Add job…</a>" if controls else "")
    n_cancelled = sum(j["state"] == "cancelled" for j in doc["jobs"])
    if controls and n_cancelled:
        add += " " + post_button("/remove", {"id": "cancelled"}, f"Remove {n_cancelled} cancelled",
                                 f"Remove all {n_cancelled} cancelled jobs from the queue? Logs and run "
                                 f"directories are kept.", cls="")
    out = ["<h2>Job queue" + (" " + chip("stopped", "paused") if paused else "") + add + "</h2>"]
    if not rows:
        return out[0] + "<p class='empty'>Queue empty.</p>"
    out.append("<table><tr><th>#</th><th>State</th><th>Node</th><th>Name</th><th>Note</th><th>Command</th><th></th></tr>")
    for j in rows:
        note = ""
        if j["state"] == "queued":
            deps = [by_id[d] for d in j.get("after", []) if d in by_id]
            if any(d["state"] in ("failed", "cancelled") for d in deps):
                note = "a dependency did not finish"
            elif any(d["state"] != "done" for d in deps):
                note = "after " + ", ".join(f"#{d['id']}" for d in deps if d["state"] != "done")
            elif paused:
                note = "paused"
            elif j.get("target", "local") == "cloud":
                note = j.get("note") or "waiting for a cloud VM slot"
            else:
                note = "waiting for a free node"
        elif j["state"] == "running":
            note = f"up {dur(time.time() - datetime.fromisoformat(j['started_at']).timestamp())}"
            if j.get("instance"):
                note += f" · {j['instance']} ({j.get('machine', '')}, spot)"
        elif j["state"] == "failed":
            note = f"exit {j.get('exit_code')}" + (f": {j['note']}" if j.get("note") else "")
        st, label = look.get(j["state"], ("na", j["state"]))
        node = j.get("node_used", j.get("node", "any"))
        act = ""
        if j["state"] == "running":
            act = post_button("/cancel", {"id": j["id"]}, "Stop",
                              f"Stop running job #{j['id']} {j['name']}? Completed cycles are kept.")
        elif j["state"] in ("queued", "held"):
            act = post_button("/cancel", {"id": j["id"]}, "Cancel", f"Cancel queued job #{j['id']} {j['name']}?")
        elif j["state"] in ("failed", "cancelled"):
            act = (post_button("/restart", {"id": j["id"]}, "Restart",
                               f"Requeue #{j['id']} {j['name']}? A cycle run resumes from its last saved "
                               f"cycle/step; the old entry is replaced.", cls="primary")
                   + " " + post_button("/remove", {"id": j["id"]}, "Remove",
                                 f"Remove #{j['id']} {j['name']} from the queue? Its log and run "
                                 f"directory are kept."))
        out.append(f"<tr><td class='num'>{j['id']}</td><td>{chip(st, label)}</td><td>{esc(node)}</td>"
                   f"<td class='mono'>{esc(j['name'])}</td><td>{esc(note)}</td>"
                   f"<td class='mono'>{esc(' '.join(j['argv']))}</td><td>{act}</td></tr>")
    out.append("</table>")
    return "".join(out)


def build_html(refresh: int | None = None, msg: str = "", ok: bool = True) -> str:
    sysinfo = system_info()
    js = jobs()
    if CONTROL_TOKEN is not None:
        _attach_containers(js)
    by_dir = {j["run_dir"]: j for j in js if j["run_dir"]}
    missions = json.loads((ROOT / "missions.json").read_text())["missions"]
    run_dirs = sorted({p.parent for pat in ("*/cycle_state.json", "*/run_config.json")
                       for p in RUNS.glob(pat)} | {RUNS / d for d in by_dir if (RUNS / d).is_dir()})
    runs = [run_info(d, by_dir.get(d.name)) for d in run_dirs]

    out = ['<!DOCTYPE html><html><head><meta charset="utf-8">',
           f'<meta http-equiv="refresh" content="{refresh}; url=/">' if refresh else "",
           "<title>PRISM fuel-cycle status</title>", f"<style>{CSS}</style></head><body><div class='viz-root'>",
           f"<h1>PRISM fuel-cycle status</h1><div class='sub'>{esc(sysinfo['host'])} · "
           f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
           + (f" · refreshes every {refresh} s" if refresh else "")
           + (f" · <a id='jupyter' href='http://localhost:{JUPYTER_PORT}/lab' target='_blank'>JupyterLab ↗</a>"
              f"<script>document.getElementById('jupyter').hostname=location.hostname</script>"
              if JUPYTER_PORT else "")
           + (f" · <a id='grafana' href='http://localhost:{GRAFANA_PORT}/' target='_blank'>Grafana ↗</a>"
              f"<script>document.getElementById('grafana').hostname=location.hostname</script>"
              if GRAFANA_PORT else "") + "</div>"
           + (f"<div class='flash{'' if ok else ' err'}'>{esc(msg)}</div>" if msg else "")]

    # ---- system
    out.append("<h2>System</h2><div class='tiles'>")
    for n, info in sysinfo["nodes"].items():
        on = [j for j in js if j["node"] == str(n)]
        what = ", ".join(Path(j["run_dir"] or j["cmd"].split(" ")[2] if len(j["cmd"].split()) > 2 else j["cmd"]).name
                         for j in on) or "idle"
        out.append(f"<div class='tile'><div class='l'>NUMA node {n} · {info['cpus']} threads</div>"
                   f"<div class='v'>{info['busy']:.0f}%</div><div class='bar'><span style='width:{info['busy']:.0f}%'></span></div>"
                   + (f"<div class='l' style='margin-top:8px'>Memory bandwidth</div>"
                      f"<div class='v' style='font-size:18px'>{info['bw']['read'] + info['bw']['write']:.1f} GB/s</div>"
                      f"<div class='l'>read {info['bw']['read']:.1f} · write {info['bw']['write']:.1f}</div>"
                      + (f"<div class='bar'><span style='width:{min(100, 100 * (info['bw']['read'] + info['bw']['write']) / MEM_PEAK_GBS):.0f}%'></span></div>"
                         f"<div class='l'>of {MEM_PEAK_GBS:.0f} GB/s peak</div>" if MEM_PEAK_GBS else "")
                      if info.get("bw") else "")
                   + f"<div class='l' style='margin-top:6px'>{esc(what)}</div></div>")
    used = sysinfo["mem_total"] - sysinfo["mem_avail"]
    out.append(f"<div class='tile'><div class='l'>Memory</div><div class='v'>{used:.0f} / {sysinfo['mem_total']:.0f} GiB</div>"
               f"<div class='bar'><span style='width:{100 * used / sysinfo['mem_total']:.0f}%'></span></div></div>")
    dused = sysinfo["disk_total"] - sysinfo["disk_free"]
    out.append(f"<div class='tile'><div class='l'>Disk (project volume)</div><div class='v'>{sysinfo['disk_free']:.0f} GiB free</div>"
               f"<div class='bar'><span style='width:{100 * dused / sysinfo['disk_total']:.0f}%'></span></div></div>")
    if sysinfo["gpus"]:
        names = _gpu_container_names()
        out.extend(gpu_tile(g, names) for g in sysinfo["gpus"])
        hb = _read_json(ROOT / "queue" / "gpuq_heartbeat.json")   # gpuq.py
        spool = [Path(p).parent for p in glob.glob(str(RUNS / "*" / "gpu_spool" / "*" / "job.json"))]
        pend = sum(1 for j in spool if not (j / "claim").exists())
        runn = sum(1 for j in spool if (j / "claim").exists() and not (j / "result.json").exists())
        if hb:
            alive = time.time() - hb.get("time", 0) < 120
            out.append(f"<div class='tile'><div class='l'>GPU worker (gpuq.py)</div>"
                       f"<div class='v'>{runn} running · {pend} queued</div>"
                       f"<div>{chip('pass' if alive else 'fail', 'alive' if alive else 'stale')}</div>"
                       f"<div class='l' style='margin-top:6px'>heartbeat {ago(hb.get('time', 0))} · "
                       f"{esc(hb.get('image', ''))}</div></div>")
    out.append(f"<div class='tile'><div class='l'>Load average 1/5/15 min</div><div class='v'>{' / '.join(sysinfo['load'])}</div></div>")
    bk = _read_json(ROOT / "logs" / "backup_status.json")   # written by backup_nas.sh
    if bk:
        t = datetime.fromisoformat(bk["time"]).timestamp()
        stale = time.time() - t > 36 * 3600
        st = "fail" if bk["state"] != "ok" else ("pending" if stale else "pass")
        out.append(f"<div class='tile'><div class='l'>NAS backup</div><div class='v'>{ago(t)}</div>"
                   f"<div>{chip(st, bk['state'] if not stale or bk['state'] != 'ok' else 'stale')}</div>"
                   f"<div class='l' style='margin-top:6px'>{esc(bk['message'])} · {dur(bk.get('seconds'))}</div></div>")
    else:
        out.append("<div class='tile'><div class='l'>NAS backup</div><div class='v'>never</div>"
                   "<div class='l'>./backup_nas.sh · prism-backup.timer</div></div>")
    out.append("</div>")
    if not sysinfo["bw_available"]:
        out.append(f"<p class='sub'>{esc(BW_HELP)}</p>")

    out.append("<h2>Running jobs</h2>")
    if js:
        out.append("<table><tr><th>Node</th><th>Threads</th><th>Up</th><th>Command</th><th>Log</th><th></th></tr>")
        for j in js:
            stop = post_button("/stop", {"cid": j["cid"]}, "Stop",
                               f"Stop {j.get('cname')} on node {j['node']}?\n\n{j['cmd']}\n\n"
                               "Only the depletion step in progress is lost; rerun the same command to resume.") \
                if j.get("cid") else ""
            out.append(f"<tr><td>{esc(j['node'])}</td><td class='num'>{esc(j['threads'])}</td>"
                       f"<td class='num'>{dur(time.time() - j['started'])}</td><td class='mono'>{esc(j['cmd'])}</td>"
                       f"<td class='mono'>{esc(os.path.relpath(j['log'], ROOT) if j['log'] else '')}</td>"
                       f"<td>{stop}</td></tr>")
        out.append("</table>")
    else:
        out.append("<p class='empty'>No OpenMC containers running.</p>")

    # ---- job queue (jobq.py)
    qdoc = load_queue()
    out.append(queue_section(qdoc))
    fin = finished_jobs(qdoc, {r["name"] for r in runs})

    # ---- missions
    out.append("<h2>Missions</h2>")
    claimed = set()
    for m in missions:
        stem = Path(m["loadout"]).stem
        mine = [r for r in runs if r["name"].startswith((stem + "__", stem + "_rods__"))]
        claimed.update(r["name"] for r in mine)
        my_jobs = [j for j in fin if j["id"] not in claimed
                   and ((j["out_dir"] or j["name"]).startswith(stem + "__") or stem in j["loadouts"])]
        claimed.update(j["id"] for j in my_jobs)
        exists = (ROOT / m["loadout"]).exists()
        status = ("running" if any(r["status"] == "running" for r in mine)
                  else "no runs" if not (mine or my_jobs) else "")
        out.append(f"<div class='mission'><h3>{esc(m['label'])} "
                   + (chip("running") if status == "running" else "") + "</h3>"
                   f"<div class='lo mono'>{esc(m['loadout'])}" + ("" if exists else " — loadout missing") + "</div>")
        if not (mine or my_jobs):
            out.append("<p class='empty'>No cycle runs yet.</p>")
        mine.sort(key=lambda r: (r["status"] != "running", -r["last_mtime"]))
        for i, r in enumerate(mine):
            out.append(run_block(r, m["targets"], open_=(r["status"] == "running" or (i == 0 and len(mine) == 1))))
        out.extend(job_block(j) for j in my_jobs)
        out.append("</div>")

    others = [r for r in runs if r["name"] not in claimed]
    other_jobs = [j for j in fin if j["id"] not in claimed]
    if others or other_jobs:
        out.append("<h2>Other runs</h2><div class='mission'>")
        for r in others:
            out.append(run_block(r, {}, open_=r["status"] == "running"))
        out.extend(job_block(j) for j in other_jobs)
        out.append("</div>")
    out.append("<p class='sub'>Tests: T1.1 BOEC k within ±200 pcm of the reload target · T1.2 EOEC k ≥ 1 (2σ, last 3) · "
               "T1.4 CR within ±5% of Triplett (mean of last 3) · T2.1 avg discharge burnup ±5 MWd/kg · "
               "T2.2 peak ≤ 1.05× Triplett · T5.1 BOEC σ ≤ 15 pcm · T7.1 equilibrium (3 cycles) · "
               "T3.6 stuck-rod shutdown margin ≥ 1000 pcm (2σ, every cycle: bank in, worst rod out) · "
               "T7.4 no BOEC k above k_max. Burnup tests need runs/&lt;run&gt;/burnup/burnup_summary.json "
               "(python -m fuel_cycle.burnup_map).</p>")
    out.append("</div></body></html>")
    return "".join(out)


def serve(host: str, port: int, refresh: int) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, location: str | None = None):
            self.send_response(code)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            q = parse_qs(url.query)
            try:
                if url.path in ("/", "/index.html"):
                    body = build_html(refresh, msg=_field(q, "msg"), ok=_field(q, "ok") != "0")
                elif url.path == "/add" and CONTROL_TOKEN is not None:
                    body = add_page(_field(q, "msg"))
                else:
                    self.send_error(404)
                    return
                self._send(200, body.encode())
            except Exception as exc:   # noqa: BLE001 - show the error instead of a dead page
                self._send(500, f"<pre>dashboard error: {esc(repr(exc))}</pre>".encode())

        def do_POST(self):
            path = urlsplit(self.path).path
            if CONTROL_TOKEN is None or path not in ("/stop", "/cancel", "/restart", "/remove", "/add"):
                self.send_error(404)
                return
            n = int(self.headers.get("Content-Length") or 0)
            form = parse_qs(self.rfile.read(min(n, 65536)).decode(errors="replace"))
            if not secrets.compare_digest(_field(form, "token"), CONTROL_TOKEN):
                ok, msg = False, "Stale or foreign form (the dashboard restarted?): reload the page and retry."
            else:
                try:
                    if path == "/stop":
                        ok, msg = stop_container(_field(form, "cid"))
                    elif path == "/cancel":
                        ok, msg = cancel_job(_field(form, "id"))
                    elif path in ("/restart", "/remove"):
                        ok, msg = queue_action(path[1:], _field(form, "id"))
                    else:
                        ok, msg = add_job(form)
                except Exception as exc:   # noqa: BLE001
                    ok, msg = False, f"{path} failed: {exc!r}"
            print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {self.client_address[0]} POST {path}: "
                  f"{'ok' if ok else 'FAILED'}: {msg}", flush=True)
            back = "/add" if path == "/add" and not ok else "/"
            self._send(303, b"", f"{back}?msg={quote(msg)}&ok={int(ok)}")

        def log_message(self, *a):
            pass

    print(f"serving http://{host}:{port}/  (Ctrl-C to stop)")
    ThreadingHTTPServer((host, port), H).serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    ap.add_argument("--serve", action="store_true", help="serve a live page")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--refresh", type=int, default=60, help="browser auto-refresh seconds (serve mode)")
    ap.add_argument("--read-only", action="store_true",
                    help="serve mode: no Stop / Cancel / Add-job controls")
    ap.add_argument("--out", default="dashboard.html", help="snapshot path when not serving")
    ap.add_argument("--mem-peak-gbs", type=float,
                    help="per-socket DRAM peak for the bandwidth bar (e.g. 140.8 = 6 x DDR4-2933)")
    ap.add_argument("--grafana-port", type=int, default=3000,
                    help="Grafana port on this host for the header link (0 = no link)")
    ap.add_argument("--jupyter-port", type=int, default=8888,
                    help="port of the JupyterLab server linked in the header (0 = no link)")
    opts = ap.parse_args()
    global MEM_PEAK_GBS, JUPYTER_PORT, GRAFANA_PORT
    MEM_PEAK_GBS = opts.mem_peak_gbs
    JUPYTER_PORT = opts.jupyter_port
    GRAFANA_PORT = opts.grafana_port
    if opts.serve:
        global CONTROL_TOKEN
        CONTROL_TOKEN = None if opts.read_only else secrets.token_urlsafe(24)
        serve(opts.host, opts.port, opts.refresh)
    else:
        Path(opts.out).write_text(build_html())
        print(f"wrote {opts.out}")


if __name__ == "__main__":
    main()
