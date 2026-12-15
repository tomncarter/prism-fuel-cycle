#!/usr/bin/env python3
"""
CPU vs GPU transport benchmark: the same BOC models on every machine, one results table.

Host Python, stdlib only (like jobq.py) - NOT through run_openmc.sh; it calls run_openmc.sh,
docker and ssh itself.

    python3 gpu_bench.py prep [CASE ...] [--tallies cell|none] [--particles N] [--batches B] [--inactive I]
    python3 gpu_bench.py run CASE[__tallies] TARGET [--force]
    python3 gpu_bench.py summary [--ref cpu1]
    python3 gpu_bench.py targets | cases

Cases (BOC models; Tier-2/3 ones are the XML a cycle run wrote for cycle 0):
    t1      Tier-1 prism_breakeven_k103 (smeared zones), exported fresh
    t2      prism_breakeven_k103__cycles__cycle             (one material per assembly)
    t2rods  prism_breakeven_k103_rods__...__rods__cycle     (translated pinned absorbers)
    t2dep   prism_breakeven_k103__cycles__cycle, cycle 12   (depleted core: ~535 nuclides per material)
    t3pins  prism_unf_recycle_k103__cycles__pins__z5__burnup (pins, 5 axial zones)

prep writes bench/cases/<case>__<tallies>/{v015,v013}: v015 is what our OpenMC 0.15.3 reads
(CPU targets); v013 is converted for ExaSMR's 0.13 GPU fork (source <constraints> -> <space
type="fission">, <event_based>).  Both get the same particles/batches/seed and the same tallies:
"cell" keeps only cell/energy/material track-length tallies, because the fork returns surface
tallies and cell x mesh tallies as all zeros without an error (2026-12-14) and aborts on
collision/analog estimators; "none" measures transport alone.

Results: bench/results/<case>/<target>/ (statepoint, tallies.out), <target>.log, <target>.json.
summary compares k, leakage and speed with the reference target and checks every tally's total
against it (flags all-zero tallies and >4-sigma totals).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BENCH = ROOT / "bench"
CASES_DIR = BENCH / "cases"
RESULTS = BENCH / "results"

CASES = {
    "t1": {"export": "core_loadouts/prism_breakeven_k103.json",
           "about": "Tier-1 breakeven, smeared zones"},
    "t2": {"run": "runs/prism_breakeven_k103__cycles__cycle/cycle_000",
           "about": "Tier-2 breakeven, per-assembly materials"},
    "t2rods": {"run": "runs/prism_breakeven_k103_rods__cycles__sh-low_leakage__rods__cycle/cycle_000",
               "about": "Tier-2 breakeven with translated pinned absorbers"},
    "t2dep": {"run": "runs/prism_breakeven_k103__cycles__cycle/cycle_012",
              "about": "Tier-2 breakeven at cycle 12: depleted core, 201 materials x ~535 nuclides"},
    "t3pins": {"run": "runs/prism_unf_recycle_k103__cycles__pins__z5__burnup/cycle_000",
               "about": "Tier-3 UNF recycle, pin level, 5 axial zones"},
}

XS = "/xs/endfb-viii.0-hdf5/cross_sections.xml"
# kind cpu: ./run_openmc.sh on a NUMA node of this host (OpenMC 0.15.3, v015 XML).
# kind gpu: the GPU fork image, on `host` over ssh (None = this host), v013 XML.
TARGETS = {
    "cpu0": {"kind": "cpu", "node": 0},
    "cpu1": {"kind": "cpu", "node": 1},
    "3090": {"kind": "gpu", "host": "gpu3090", "image": "prism-openmc-gpu:nvidia",
             "docker": ["--gpus", "all"], "xs_dir": "/opt/data/openmc/xs", "workdir": "gpu_bench"},
    # B60s in compute2, one per NUMA node (by PCI path: renderD numbers can move after a BIOS change);
    # the host side is pinned to the card's node.  Needs Resizable BAR (32 GiB BAR2).
    "b60-0": {"kind": "gpu", "host": None, "image": "prism-openmc-gpu:intel", "node": 0, "pci": "0000:79:00.0",
              "docker": ["--device", "/dev/dri/by-path/pci-0000:79:00.0-render",
                         "--cpuset-cpus", "0-23,48-71", "--cpuset-mems", "0"],
              "xs_dir": "/opt/data/openmc/xs"},
    "b60-1": {"kind": "gpu", "host": None, "image": "prism-openmc-gpu:intel", "node": 1, "pci": "0000:a8:00.0",
              "docker": ["--device", "/dev/dri/by-path/pci-0000:a8:00.0-render",
                         "--cpuset-cpus", "24-47,72-95", "--cpuset-mems", "1"],
              "xs_dir": "/opt/data/openmc/xs"},
}


# ---------------------------------------------------------------- prep

def _source_dir(case: str) -> Path:
    spec = CASES[case]
    if "run" in spec:
        d = ROOT / spec["run"]
        if not (d / "geometry.xml").exists():
            raise SystemExit(f"{case}: {d} has no geometry.xml")
        return d
    d = BENCH / "src" / case
    # make bench/ ourselves: a directory the container creates first is root's
    for sub in (CASES_DIR, RESULTS, d.parent):
        sub.mkdir(parents=True, exist_ok=True)
    if not (d / "geometry.xml").exists():
        print(f"  exporting {spec['export']} -> {d.relative_to(ROOT)}")
        code = ("import build_prism_core as b; "
                f"b.build_model({spec['export']!r}, profile='quick').export_to_xml(directory={str(d.relative_to(ROOT))!r})")
        subprocess.run(["./run_openmc.sh", "python", "-c", code], cwd=ROOT, check=True,
                       env=dict(os.environ, NUMA_NODE="1", THREADS="2"), stdout=subprocess.DEVNULL)
    return d


def _filter_tallies(tallies: ET.Element, mode: str, present: set[str] | None = None) -> list[str]:
    """Drop tallies the GPU fork can't score (mode cell) or all of them (none); return kept names.

    present: nuclides in materials.xml.  The 0.13 fork stops with "Could not find the nuclide ... in
    any material" where 0.15 just scores zero, so absent nuclides are dropped from <nuclides> (a tally
    left with none is dropped); the totals are unchanged.
    """
    if present is not None:
        for t in list(tallies.findall("tally")):
            nel = t.find("nuclides")
            if nel is None:
                continue
            names = (nel.text or "").split()
            keep = [n for n in names if n == "total" or n in present]
            if not keep:
                tallies.remove(t)
            elif keep != names:
                nel.text = " ".join(keep)
    ftype = {f.get("id"): f.get("type") for f in tallies.findall("filter")}
    kept = []
    for t in list(tallies.findall("tally")):
        types = [ftype.get(i) for i in (t.findtext("filters") or "").split()]
        est = (t.findtext("estimator") or "tracklength").strip()
        ok = (mode == "cell" and est == "tracklength"
              and not any(x in ("surface", "mesh", "meshsurface") for x in types))
        if ok:
            kept.append(t.get("name") or t.get("id"))
        else:
            tallies.remove(t)
    return kept


def _set(parent: ET.Element, tag: str, value) -> None:
    el = parent.find(tag)
    if el is None:
        el = ET.SubElement(parent, tag)
    el.text = str(value)


def _settings(src: Path, particles: int, batches: int, inactive: int, v013: bool) -> ET.ElementTree:
    tree = ET.parse(src)
    s = tree.getroot()
    _set(s, "particles", particles)
    _set(s, "batches", batches)
    _set(s, "inactive", inactive)
    _set(s, "seed", 1)
    sp = s.find("state_point")
    if sp is not None:
        s.remove(sp)
    ET.SubElement(ET.SubElement(s, "state_point"), "batches").text = str(batches)
    if v013:
        for src_el in s.findall("source"):
            cons = src_el.find("constraints")
            if cons is not None:
                other = [c.tag for c in cons if c.tag != "fissionable"]
                if other:
                    raise SystemExit(f"source constraints {other} have no OpenMC 0.13 equivalent")
                if (cons.findtext("fissionable") or "").strip().lower() == "true":
                    space = src_el.find("space")
                    if space is None or space.get("type") != "box":
                        raise SystemExit("fissionable constraint without a box source")
                    space.set("type", "fission")
                src_el.remove(cons)
        _set(s, "event_based", "true")
    return tree


def prep(cases: list[str], tallies: str, particles: int, batches: int, inactive: int) -> None:
    for case in cases:
        src = _source_dir(case)
        name = f"{case}__{tallies}"
        out = CASES_DIR / name
        for ver in ("v015", "v013"):
            d = out / ver
            d.mkdir(parents=True, exist_ok=True)
            for f in ("geometry.xml", "materials.xml"):
                (d / f).write_bytes((src / f).read_bytes())
            tt = ET.parse(src / "tallies.xml") if (src / "tallies.xml").exists() \
                else ET.ElementTree(ET.Element("tallies"))
            present = {n.get("name") for n in ET.parse(src / "materials.xml").getroot().iter("nuclide")}
            kept = _filter_tallies(tt.getroot(), tallies, present)
            tt.write(d / "tallies.xml", xml_declaration=True, encoding="utf-8")
            _settings(src / "settings.xml", particles, batches, inactive, ver == "v013").write(
                d / "settings.xml", xml_declaration=True, encoding="utf-8")
        meta = dict(case=case, tallies=tallies, kept_tallies=kept, source=str(src.relative_to(ROOT)),
                    particles=particles, batches=batches, inactive=inactive,
                    about=CASES[case]["about"], prepared=datetime.now().isoformat(timespec="seconds"))
        (out / "meta.json").write_text(json.dumps(meta, indent=1))
        print(f"  {name}: {len(kept)} tallies kept, {particles} x {batches} ({inactive} inactive)")


# ---------------------------------------------------------------- run

PARSE = {
    "k": r"Combined k-effective\s+=\s+([\d.]+)\s+\+/-\s+([\d.]+)",
    "leakage": r"Leakage Fraction\s+=\s+([\d.]+)\s+\+/-\s+([\d.]+)",
    "rate_inactive": r"Calculation Rate \(inactive\)\s+=\s+([\d.eE+]+)",
    "rate_active": r"Calculation Rate \(active\)\s+=\s+([\d.eE+]+)",
    "elapsed_s": r"Total time elapsed\s+=\s+([\d.eE+-]+)",
    "version": r"Version \|\s+(\S+)",
}


def parse_log(text: str) -> dict:
    out = {}
    for key, rx in PARSE.items():
        m = re.search(rx, text)
        if not m:
            continue
        if key in ("k", "leakage"):
            out[key], out[key + "_sd"] = float(m.group(1)), float(m.group(2))
        elif key == "version":
            out[key] = m.group(1)
        else:
            out[key] = float(m.group(1))
    return out


def _node_busy(node: int) -> list[str]:
    sys.path.insert(0, str(ROOT))
    from status_dashboard import jobs
    return [j["cmd"] for j in jobs() if j["node"] == str(node)]


def _hw(target: dict) -> str:
    try:
        if target["kind"] == "cpu":
            model = subprocess.run("lscpu | sed -n 's/^Model name: *//p' | head -1", shell=True,
                                   capture_output=True, text=True).stdout.strip()
            return f"{model}, NUMA node {target['node']}"
        if target.get("pci"):
            return f"Intel Arc Pro B60 ({target['pci']}), image {target['image']}"
        cmd = ["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"]
        if target.get("host"):
            cmd = ["ssh", target["host"], shlex.join(cmd)]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception as e:  # informational only
        return f"? ({e})"


def run(name: str, tname: str, force: bool) -> None:
    if "__" not in name:
        name += "__cell"
    cdir = CASES_DIR / name
    if not cdir.exists():
        raise SystemExit(f"{name}: not prepared (gpu_bench.py prep {name.split('__')[0]} --tallies {name.split('__')[1]})")
    target = TARGETS[tname]
    meta = json.loads((cdir / "meta.json").read_text())
    rdir = RESULTS / name
    rdir.mkdir(parents=True, exist_ok=True)
    log = rdir / f"{tname}.log"
    started = datetime.now()

    if target["kind"] == "cpu":
        busy = _node_busy(target["node"])
        if busy and not force:
            raise SystemExit(f"NUMA node {target['node']} is busy ({busy[0][:80]}...); --force to run anyway")
        rel = (rdir / tname).relative_to(ROOT)
        script = (f"rm -rf {rel} && mkdir -p {rel} && cp {(cdir / 'v015').relative_to(ROOT)}/*.xml {rel}/ "
                  f"&& cd {rel} && openmc")
        with open(log, "w") as fh:
            rc = subprocess.run(["./run_openmc.sh", "bash", "-c", script], cwd=ROOT, stdout=fh,
                                stderr=subprocess.STDOUT, env=dict(os.environ, NUMA_NODE=str(target["node"]))).returncode
    else:
        host = target.get("host")
        wd = f"{target.get('workdir', 'gpu_bench')}/bench/{name}" if host else str(rdir)
        # $(id ...) and $PWD are expanded by the shell that runs this, as the run's own user
        docker = ("docker run --rm " + shlex.join(target["docker"]) + ' -u "$(id -u):$(id -g)" -v "$PWD:/work" '
                  "-w /work " + shlex.join(["-v", f"{target['xs_dir']}:/xs:ro",
                                            "-e", f"OPENMC_CROSS_SECTIONS={XS}", target["image"], "openmc"]))
        if host:
            subprocess.run(["ssh", host, f"mkdir -p {wd}/case"], check=True)
            subprocess.run(["rsync", "-a", "--delete", f"{cdir / 'v013'}/", f"{host}:{wd}/case/"], check=True)
            remote = f"cd {wd} && rm -rf {tname} && mkdir {tname} && cp case/*.xml {tname}/ && cd {tname} && {docker}"
            with open(log, "w") as fh:
                rc = subprocess.run(["ssh", host, remote], stdout=fh, stderr=subprocess.STDOUT).returncode
            subprocess.run(["rsync", "-a", "--include=statepoint.*.h5", "--include=tallies.out", "--exclude=*",
                            f"{host}:{wd}/{tname}/", f"{rdir / tname}/"], check=False)
        else:
            out = rdir / tname
            subprocess.run(f"rm -rf {shlex.quote(str(out))}", shell=True, check=False)
            out.mkdir(parents=True)
            for f in (cdir / "v013").glob("*.xml"):
                (out / f.name).write_bytes(f.read_bytes())
            # --device can't take the by-path name (its colons split host:container:mode): resolve it
            dargs = [os.path.realpath(a) if a.startswith("/dev/dri/by-path/") else a for a in target["docker"]]
            docker = docker.replace(shlex.join(target["docker"]), shlex.join(dargs))
            # a readable name for the dashboard's GPU tile
            docker = docker.replace("docker run --rm ", f"docker run --rm --name gpubench-{name.replace('__', '-')}-{tname} ", 1)
            # docker group may be missing from this process (e.g. under systemd): go through sg
            cmd = docker if "docker" in subprocess.run(["id", "-nG"], capture_output=True, text=True).stdout.split() \
                else "sg docker -c " + shlex.quote(docker)
            with open(log, "w") as fh:
                rc = subprocess.run(cmd, shell=True, cwd=out, stdout=fh, stderr=subprocess.STDOUT).returncode

    res = parse_log(log.read_text(errors="replace"))
    res.update(case=name, target=tname, exit=rc, hardware=_hw(target), particles=meta["particles"],
               batches=meta["batches"], inactive=meta["inactive"], started=started.isoformat(timespec="seconds"),
               wall_s=round((datetime.now() - started).total_seconds(), 1))
    (rdir / f"{tname}.json").write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))
    if rc != 0:
        raise SystemExit(f"{tname}: openmc exited {rc}; see {log.relative_to(ROOT)}")


# ---------------------------------------------------------------- summary

def _tally_totals(sp: str) -> dict:
    """{tally name or id: (mean total per realization, sd)} from a statepoint (runs in a container: h5py)."""
    import h5py
    import numpy as np
    out = {}
    with h5py.File(sp, "r") as f:
        T = f["tallies"]
        for k in T:
            if not k.startswith("tally "):
                continue
            t = T[k]
            n = int(t["n_realizations"][()]) if "n_realizations" in t else int(t.attrs["n_realizations"])
            r = t["results"][()]
            if n == 0:
                continue
            # bin means and their sds; the total's sd adds bin variances (ignores covariance)
            bins = r[..., 0] / n
            bsd = np.sqrt(np.maximum(r[..., 1] / n - bins ** 2, 0) / max(n - 1, 1))
            out[k] = dict(total=float(bins.sum()), sd=float(np.sqrt((bsd ** 2).sum())),
                          zero=bool((r[..., 0] == 0).all()), bins=int(bins.size))
    return out


def _statepoint(d: Path) -> Path | None:
    sps = sorted(d.glob("statepoint.*.h5"), key=lambda p: int(p.stem.split(".")[1]))
    return sps[-1] if sps else None


def summary(ref: str) -> None:
    rows = []
    for rdir in sorted(p for p in RESULTS.glob("*") if p.is_dir()):
        res = {p.stem: json.loads(p.read_text()) for p in rdir.glob("*.json")}
        if not res:
            continue
        base = res.get(ref)
        tallies = {}
        sps = {t: _statepoint(rdir / t) for t in res}
        sps = {t: p for t, p in sps.items() if p}
        if sps:
            args = " ".join(str(p.relative_to(ROOT)) for p in sps.values())
            p = subprocess.run(["./run_openmc.sh", "python", "gpu_bench.py", "_totals", *[str(p.relative_to(ROOT)) for p in sps.values()]],
                               cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, NUMA_NODE="1", THREADS="1"))
            m = re.search(r"^TOTALS (.*)$", p.stdout, re.M)
            if m:
                tallies = dict(zip(sps, json.loads(m.group(1))))
        print(f"\n== {rdir.name}" + (f"  (reference {ref})" if base else f"  (no {ref} result)"))
        print(f"  {'target':8s} {'version':10s} {'k':>18s} {'dk pcm':>8s} {'z':>5s} {'leakage':>9s} "
              f"{'inactive/s':>11s} {'active/s':>10s} {'x ref':>6s} {'elapsed':>8s}  tallies")
        for t, r in sorted(res.items(), key=lambda kv: (kv[0] != ref, kv[0])):
            if "k" not in r:
                print(f"  {t:8s} FAILED (exit {r.get('exit')}), see {t}.log")
                continue
            dk = z = sp = ""
            if base and t != ref and "k" in base:
                d = (r["k"] - base["k"]) * 1e5
                dk, z = f"{d:+.0f}", f"{d / 1e5 / ((r['k_sd'] ** 2 + base['k_sd'] ** 2) ** 0.5):+.1f}"
                if base.get("rate_active") and r.get("rate_active"):
                    sp = f"{r['rate_active'] / base['rate_active']:.2f}"
            note = ""
            if t in tallies:
                tt = tallies[t]
                zero = [k for k, v in tt.items() if v["zero"]]
                bad = []
                if base and ref in tallies and t != ref:
                    for k, v in tt.items():
                        b = tallies[ref].get(k)
                        if b and not v["zero"] and b["total"]:
                            zz = (v["total"] - b["total"]) / max((v["sd"] ** 2 + b["sd"] ** 2) ** 0.5, 1e-300)
                            if abs(zz) > 4:   # eigenvalue batch correlation makes sds optimistic
                                bad.append(f"{k} {v['total'] / b['total'] - 1:+.2%} ({zz:+.1f}σ)")
                note = (f"{len(tt)} ok" if not zero and not bad else "") + \
                       (f" ALL-ZERO: {', '.join(zero)}" if zero else "") + (f" OFF: {'; '.join(bad)}" if bad else "")
            print(f"  {t:8s} {r.get('version', '?'):10s} {r['k']:.5f} ± {r['k_sd']:.5f} {dk:>8s} {z:>5s} "
                  f"{r.get('leakage', 0):9.5f} {r.get('rate_inactive', 0):11.0f} {r.get('rate_active', 0):10.0f} "
                  f"{sp:>6s} {r.get('elapsed_s', 0):7.0f}s  {note.strip()}")
            rows.append(r)
    (BENCH / "summary.json").write_text(json.dumps(rows, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prep")
    p.add_argument("cases", nargs="*", default=list(CASES))
    p.add_argument("--tallies", choices=("cell", "none"), default="cell")
    p.add_argument("--particles", type=int, default=1_000_000)
    p.add_argument("--batches", type=int, default=30)
    p.add_argument("--inactive", type=int, default=20)
    p = sub.add_parser("run")
    p.add_argument("case")
    p.add_argument("target", choices=TARGETS)
    p.add_argument("--force", action="store_true", help="run on a CPU node even if a job is using it")
    p = sub.add_parser("summary")
    p.add_argument("--ref", default="cpu1")
    sub.add_parser("targets")
    sub.add_parser("cases")
    p = sub.add_parser("_totals")  # internal: runs inside the prism-openmc container (h5py)
    p.add_argument("statepoints", nargs="+")
    a = ap.parse_args()
    if a.cmd == "prep":
        unknown = set(a.cases) - set(CASES)
        if unknown:
            raise SystemExit(f"unknown case(s) {sorted(unknown)}; choose from {list(CASES)}")
        prep(a.cases, a.tallies, a.particles, a.batches, a.inactive)
    elif a.cmd == "run":
        run(a.case, a.target, a.force)
    elif a.cmd == "summary":
        summary(a.ref)
    elif a.cmd == "targets":
        for k, v in TARGETS.items():
            print(f"{k:8s} {v}")
    elif a.cmd == "cases":
        for k, v in CASES.items():
            print(f"{k:8s} {v['about']}")
    elif a.cmd == "_totals":
        print("TOTALS " + json.dumps([_tally_totals(s) for s in a.statepoints]))


if __name__ == "__main__":
    main()
