"""Campaign 2 loadouts, prism_c2_*.json (CAMPAIGN2_TEST_PLAN.md).   ./run_openmc.sh python bench/make_campaign2_loadouts.py

Decided 2026-12-25: standard pins (B1 anl_abr_driver, the rest anl_sprism_driver), 37 x 2.10 cm control rods at 90 % B-10, and B1's TRU
0.35 wt% below Triplett.  pu_hm_frac is the STARTUP content, equal to the reload content here until bench/startup_content.py
`apply` lowers it; reload_tru_frac is the reload content.  Re-running this resets the startup content (run `apply` again).
B4 also counts as E3 (weapons-Pu to EG24): same fuel, layout, content and cycle length (user, 2026-12-25).
E4 starts in the HALEU layout without internal blankets (user, 2026-12-25).  Its reloads mix TRU and HALEU, so they keep a k search:
all recovered TRU, HALEU to k_target (about the startup core's bank-out k), at most 19.75 % U-235."""
import copy, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openmc.data as od
from materials.tier1_homog import PU_VECTORS, _normalize, resolve_u_vector

# name: (source loadout, driver pin, Pu/TRU vector, wt% of alloy inner, outer, what it is)
RUNS = {
    "b1_unf_burner":  ("prism_unf_recycle_triplett_alloy", "anl_abr_driver", "triplett_unf", 18.55, 22.35, "Triplett UNF burner, TRU 0.35 wt% below Table II"),
    "b2_breakeven":   ("prism_breakeven_triplett_alloy", "anl_sprism_driver", "triplett_breakeven", 21.1, 21.1, "Triplett breakeven"),
    "b3_breeder":     ("prism_breeder_triplett_alloy", "anl_sprism_driver", "triplett_breeder", 20.9, 20.9, "Triplett breeder"),
    "b4_weapons_pu":  ("prism_weapons_pu_triplett_alloy", "anl_sprism_driver", "weapons_grade", 18.3, 18.3, "Triplett weapons-Pu consumption; also counts as E3, weapons-Pu to EG24"),
    "e1_unf_eg24":    ("prism_breakeven_triplett_alloy", "anl_sprism_driver", "lwr_sf_tru", 21.1, 21.1, "LWR UNF TRU to EG24, breakeven layout"),
    "e2_rgpu_eg24":   ("prism_breakeven_triplett_alloy", "anl_sprism_driver", "reactor_grade", 21.1, 21.1, "Reactor-grade Pu to EG24, breakeven layout"),
}
ROD = {"pins": 37, "pin_od_cm": 2.10, "b10_atom_frac": 0.9}
ROD_NOTE = "37 x 2.10 cm B4C pins, 90 % B-10 (assumed design, chosen 2026-12-25; bench/rod_pins.py). Moved by the rod programme."
COMMON = dict(end_on_k=True, gpu_search_profile="gpu_search_500k", warm_inactive=8, gpu_trim_searches=True, gpu_deplete_warm_inactive=3, gpu_first_active=65,
              search_backend="gpu", depletion_backend="gpu", reaction_rate_mode="flux", gpu_trim_eps=1e-4, gpu_strict=True, fixed_reload=True)
SEARCHED = {"e1_unf_eg24", "e2_rgpu_eg24"}      # reload content searched for bank-out k = 1.04, recovered TRU first (user, 2026-12-25)
RECYCLE = dict(cooling_heat_kw=5.0, turnaround_days=45, plant_t_per_year=100, min_cycle_days=260)
mean_a = lambda v: sum(x * od.atomic_mass(n) for n, x in _normalize(v).items())

def save(d):
    d["pin_level"], d["axial_zones"] = True, 5
    d["assembly_types"]["control"].update(absorber=dict(ROD), comment=ROD_NOTE)
    for k in ("k_target", "k_max", "first_cycle_days"): d["fuel_cycle"].pop(k, None)
    d["fuel_cycle"].update(COMMON); d.pop("loading_search", None)
    Path(f"core_loadouts/{d['name']}.json").write_text(json.dumps(d, indent=4) + "\n")
    print(d["name"], d["pin_design"], d["fuel_cycle"].get("reload_tru_frac"))

def main():
    for name, (src, pin, vec, wi, wo, what) in RUNS.items():
        d = copy.deepcopy(json.load(open(f"core_loadouts/{src}.json"))); d["name"] = f"prism_c2_{name}"; d["pin_design"] = pin
        d["description"] = f"Campaign 2: {what}. " + (
            f"Reloads searched for bank-out k = 1.04, recovered TRU first; feed {vec}." if name in SEARCHED else
            f"Reload TRU {wi}/{wo} wt% of alloy (inner/outer), {vec}.") + f" Copy of {src}."
        frac = {}
        for t, w in (("inner_fuel", wi), ("outer_fuel", wo)):
            fp = d["assembly_types"][t]["fuel_params"]; assert "pin_design" not in fp
            f = w / 100 / (1 - fp["zr_frac"])
            tru, u = f / mean_a(PU_VECTORS[vec]), (1 - f) / mean_a(resolve_u_vector(fp.get("u_vector", "u238")))
            fp["pu_hm_frac"] = frac[t] = round(tru / (tru + u), 6); fp["pu_vector"] = vec
        d["fuel_cycle"].update(RECYCLE, external_feed=vec, reload_tru_frac=frac)
        if name in SEARCHED:                       # startup_base: what bench/startup_content.py scales
            d["fuel_cycle"].pop("reload_tru_frac"); d["startup_base"] = frac
        save(d)
        if name in SEARCHED:
            d["fuel_cycle"].update(fixed_reload=False, k_target=1.04, k_max=1.05)
            Path(f"core_loadouts/{d['name']}.json").write_text(json.dumps(d, indent=4) + "\n")
    d = json.load(open("core_loadouts/prism_haleu165_rods.json")); d["name"] = "prism_c2_b5_haleu_once"
    d["description"] = "Campaign 2: HALEU once-through at a fixed 16.5 % U-235, guidepost for Kemmerer Unit 1. Copy of prism_haleu165_rods."
    d["fuel_cycle"]["driver_cycles"] = 3; save(d)
    d = json.load(open("core_loadouts/prism_haleu165_rods.json")); d["name"] = "prism_c2_e4_haleu_eg24"
    d["description"] = ("Campaign 2: HALEU (16.5 % U-235 startup) to EG24 without internal blankets. Reloads: recovered TRU, topped up "
                        "with HALEU to k_target. Copy of prism_haleu165_rods.")
    d["fuel_cycle"].update(RECYCLE, driver_cycles=3, reload_mode="haleu_to_tru"); save(d)
    d["fuel_cycle"].update(fixed_reload=False, k_target=1.05, k_max=1.06)
    Path(f"core_loadouts/{d['name']}.json").write_text(json.dumps(d, indent=4) + "\n")

if __name__ == "__main__": main()
