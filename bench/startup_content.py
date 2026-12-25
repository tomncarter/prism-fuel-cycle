"""S0.6: startup TRU content of each campaign 2 core.  Fresh core, smeared, 5M-history GPU transports: scale the drivers' TRU until
bank-out k sits ALLOW below the highest k that keeps the 1000 pcm stuck-rod margin.  ALLOW = 750 pcm covers the pin/search offset
(about +280), the check's 2 sigma (100-230) and the search tolerance; 500 left B2, B3 and B4 short (2026-12-25).  Never above the reload content, except runs whose reloads are searched (E1, E2: `startup_base`), which may go up to 0.35 TRU/HM.
    python3 jobq.py add --gpu --name c2start_<x> -- python bench/startup_content.py prism_c2_<x> [first scale]
    ./run_openmc.sh python bench/startup_content.py summarize|apply"""
import copy, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ALLOW, TOL, SLOPE = 0.0075, 0.0015, 0.60      # SLOPE = dk / d(ln content), Triplett hm vs alloy cores
rho = lambda k: (k - 1) / k
DRIVERS = ("inner_fuel", "outer_fuel")
base = lambda d: d["fuel_cycle"].get("reload_tru_frac") or d.get("startup_base")

def evaluate(name, src, x):
    from fuel_cycle.cycle_runner import CycleRunner, _pin_material_ids
    from fuel_cycle.loading_check import _config
    out = Path(f"runs/c2_startup__{name}__x{x:.4f}"); res = out / "result.json"
    if res.exists(): return json.loads(res.read_text())
    (out / "gpu_spool").mkdir(parents=True, exist_ok=True); (out / "gpu_spool").chmod(0o777)
    d = copy.deepcopy(src); d["pin_level"], d["axial_zones"] = False, 1
    for t in DRIVERS:
        fp = d["assembly_types"][t]["fuel_params"]
        if "pu_hm_frac" in fp: fp["pu_hm_frac"] = round(base(src)[t] * x, 6)
    lo = out / "loadout.json"; lo.write_text(json.dumps(d))
    cfg = _config(str(lo), "gpu", "gpu_burnup", 365.0, False); cfg.gpu_search_profile = "gpu_burnup"; cfg.gpu_strict = True; cfg.warm_inactive = 8
    r = CycleRunner(str(lo), str(out), cfg); r._load_loadout(); st = r._load_or_initialize_state()
    k, s = r._transport_keff(st.in_core, 0, out / "bank_out", rods=r._rods(0.0))
    mats = r._build_per_assembly_mats(st.in_core, 0); _pin_material_ids(mats, r._cycle_dir(0), r._base_mats_dict.values())
    sr = r._stuck_rod_check(st, 0, mats); w = rho(k) - rho(sr["k_stuck"])
    o = dict(name=name, scale=x, k_out=k, k_out_sd=s, k_in=sr["k_all_in"], k_stuck=sr["k_stuck"], margin_pcm=sr["margin_pcm"], margin_sd_pcm=sr["margin_sd_pcm"], warm_inactive=cfg.warm_inactive,
             k_stuck_max=1 / (1 - (w - 0.01)))
    res.write_text(json.dumps(o, indent=1)); print(json.dumps(o), flush=True); return o

def search(name, x):
    src = json.load(open(f"core_loadouts/{name}.json")); pts = []
    tru = base(src); top = min(0.35 / f for f in tru.values()) if src.get("startup_base") else 1.0
    for _ in range(4):
        o = evaluate(name, src, x); gap = o["k_stuck_max"] - ALLOW - o["k_out"]; pts.append((x, gap))
        ok = abs(gap) <= TOL or (gap > 0 and x >= top - 1e-6 and o["k_out"] > 1.01) or not tru
        if ok: break
        slope = SLOPE if len(pts) < 2 else -(pts[-1][1] - pts[-2][1]) / (pts[-1][0] - pts[-2][0])
        if not 0.3 < slope < 1.2: slope = SLOPE
        x = round(min(top, max(0.6, x + gap / slope)), 4)
    Path(f"runs/c2_startup__{name}.json").write_text(json.dumps({**o, "target_gap": gap, "converged": bool(ok and gap > -TOL)}, indent=1))
    print("result", name, "scale", o["scale"], "converged", bool(ok and gap > -TOL), flush=True)

def results(): return [json.loads(p.read_text()) for p in sorted(Path("runs").glob("c2_startup__*.json"))]
def summarize():
    for r in results(): print(f"{r['name']:26s} scale {r['scale']:.4f}  k out {r['k_out']:.4f}  limit {r['k_stuck_max']:.4f}  bank in {r['k_in']:.4f}  margin {r['margin_pcm']:.0f} +- {r.get('margin_sd_pcm', float('nan')):.0f} pcm  {'ok' if r['converged'] else 'NOT CONVERGED'}")
def apply():
    for r in results():
        p = Path(f"core_loadouts/{r['name']}.json"); d = json.loads(p.read_text()); tru = base(d)
        if not tru or not r["converged"]: print("skipped", r["name"]); continue
        for t in DRIVERS: d["assembly_types"][t]["fuel_params"]["pu_hm_frac"] = round(tru[t] * r["scale"], 6)
        d["startup_content"] = {k: r[k] for k in ("scale", "k_out", "k_stuck_max", "margin_pcm")}; p.write_text(json.dumps(d, indent=4) + "\n"); print("applied", r["name"], r["scale"])

if __name__ == "__main__":
    a = sys.argv[1:]
    {"summarize": summarize, "apply": apply}[a[0]]() if a[0] in ("summarize", "apply") else search(a[0], float(a[1]) if len(a) > 1 else 1.0)
