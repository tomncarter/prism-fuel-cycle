"""Remaining S0.5 (GPU build gate) and S0.4 (inactive batches after a rod move) runs of CAMPAIGN2_TEST_PLAN.md.
Gate: 10M-history solves on the installed (patched) GPU build against runs/bench_pin_offset's CPU results, plus a CPU/GPU pair for
pins without movable rods.  Rod move: smeared core, source from bank out, bank fully in, 500k x (2|4|8 + 6), 3 seeds each.
    python3 jobq.py add --gpu --name gate_checks -- python bench/gate_checks.py      # -> runs/bench_gate/summary.json"""
import json, shutil, sys, threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openmc
from fuel_cycle.gpu_transport import set_strict, submit
OLD, OUT = Path("runs/bench_pin_offset"), Path("runs/bench_gate"); (OUT / "gpu_spool").mkdir(parents=True, exist_ok=True); (OUT / "gpu_spool").chmod(0o777)
path = OUT / "summary.json"; out = json.loads(path.read_text()) if path.exists() else {}; lock = threading.Lock()

def record(name, **r):
    with lock:
        out[name] = r; path.write_text(json.dumps(out, indent=1)); print(name, r, flush=True)
def variant(src, name, seed, particles, inactive, active):
    wd = OUT / name; shutil.rmtree(wd, ignore_errors=True); wd.mkdir()
    for f in ("geometry", "materials", "settings"): shutil.copyfile(src / f"{f}.xml", wd / f"{f}.xml")
    t = ET.parse(wd / "settings.xml"); q = t.getroot()
    for k, v in (("particles", particles), ("batches", inactive + active), ("inactive", inactive), ("seed", seed)):
        e = q.find(k); e = ET.SubElement(q, k) if e is None else e; e.text = str(v)
    for e in q.findall("state_point"): q.remove(e)
    t.write(wd / "settings.xml"); return wd
def gpu(src, name, seed, inactive, active, source=None, source_out=None):
    if name in out and (source_out is None or source_out.exists()): return
    r = submit(variant(src, name, seed, 500_000, inactive, active).resolve(), OUT.resolve() / "gpu_spool", source=source, source_out=source_out, label="bench_gate")
    record(name, k=float(r["k"]), k_sd=float(r["k_sd"]), card=r["card"], seconds=r.get("elapsed_s"))

def no_rods_model():
    """UNF startup core with the old fixed rod universes (no movable absorber), pins, 5 zones."""
    import build_prism_core as B
    from fuel_cycle import cycle_runner as C
    from fuel_cycle.nfrc import NFRCConfig
    wd = OUT / "pins_norods_xml"
    if (wd / "settings.xml").exists(): return wd
    r = C.CycleRunner("core_loadouts/prism_unf_recycle_k103.json", str(OUT / "norods"), C.CycleRunnerConfig(cycle_length_days=365.0, pin_level=True,
                      axial_zones=5, nfrc=NFRCConfig(external_feed="lwr_sf_tru")))
    r._load_loadout(); core = r._load_or_initialize_state().in_core
    B.RUN_PROFILES["_o"] = C.RUN_PROFILES["_o"] = dict(particles=100_000, batches=125, inactive=25, timesteps=[1])
    m = r._model(core, r._build_per_assembly_mats(core, 0), "_o", None, smeared=False); m.tallies = openmc.Tallies()
    m.export_to_xml(directory=str(wd)); return wd
def cpu_norods(src):
    if "norods_cpu" in out: return
    wd = variant(src, "norods_cpu", 7001, 100_000, 25, 100); openmc.run(cwd=str(wd), output=False)
    with openmc.StatePoint(wd / "statepoint.125.h5") as sp: record("norods_cpu", k=sp.keff.n, k_sd=sp.keff.s)

if __name__ == "__main__":
    set_strict(True); nr = no_rods_model(); src = (OUT / "source_out.h5").resolve()
    with ThreadPoolExecutor(12) as ex:
        first = ex.submit(gpu, OLD / "smeared_out_gpu", "smeared_out", 7101, 20, 20, None, src)
        fs = [ex.submit(gpu, OLD / "pins_in_gpu", "pins_in", 7103, 20, 20), ex.submit(gpu, OLD / "smeared_in_gpu", "smeared_in", 7105, 20, 20),
              ex.submit(gpu, nr, "norods_gpu", 7107, 20, 20), ex.submit(cpu_norods, nr)]
        first.result()
        fs += [ex.submit(gpu, OLD / "smeared_in_gpu", f"move_i{i}_s{s}", 7200 + 20 * i + 2 * s + 1, i, 6, src) for i in (2, 4, 8) for s in range(3)]
        [f.result() for f in fs]
    old = json.loads((OLD / "summary.json").read_text())
    for g, c in (("pins_in", old["pins_in_cpu"]), ("smeared_out", old["smeared_out_cpu"]), ("smeared_in", old["smeared_in_cpu"]), ("norods_gpu", out["norods_cpu"])):
        d, s = 1e5 * (out[g]["k"] - c["k"]), 1e5 * (out[g]["k_sd"]**2 + c["k_sd"]**2)**.5
        print(f"gate {g}: GPU - CPU {d:+.0f} +- {s:.0f} pcm  {'PASS' if abs(d) <= 3 * s and s <= 35 else 'FAIL'}")
    for i in (2, 4, 8):
        v = [out[f"move_i{i}_s{s}"] for s in range(3)]; m = sum(x["k"] for x in v) / 3; s = (sum(x["k_sd"]**2 for x in v) / 9 + out["smeared_in"]["k_sd"]**2)**.5
        print(f"rod move, {i} inactive: {1e5 * (m - out['smeared_in']['k']):+.0f} +- {1e5 * s:.0f} pcm")
