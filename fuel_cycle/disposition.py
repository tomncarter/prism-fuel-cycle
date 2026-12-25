# fuel_cycle/disposition.py
"""
T4.5: discharged plutonium is no longer weapon-grade, i.e. Pu-240/Pu-239 > 0.10 by weight.

The 0.10 line is the definition of weapon-grade plutonium in the US-Russia Plutonium Management and
Disposition Agreement (2000, amended 2010, Article I.1).  TerraPower quotes it as a requirement, with
11 % for Natrium fuel (P. Hejzlar, 2021, slide 35).  The agreement's own disposal criteria are others:
burnup (BN-800: at least 4.5 % of heavy atoms per assembly, 6 % per batch) and at least 1 Sv/h at 1 m
after 30 years.  Burnup is reported here for comparison; dose is not calculated.

Judged on every discharged driver.  Blankets breed nearly pure Pu-239, so they are reported apart, with
the mix of the whole batch (what reprocessing the batch together would give).

    ./run_openmc.sh python -m fuel_cycle.disposition runs/<run>    # also works on runs from before the test
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

FILE = "disposition.json"
LIMIT = 0.10
FIMA_ASSEMBLY, FIMA_BATCH = 0.045, 0.06      # PMDA 2010 annex, BN-800 at rated operation (reported only)


def ratio(hm_g: dict) -> float | None:
    """Pu-240/Pu-239 by weight; None without Pu-239."""
    return hm_g.get("Pu240", 0.0) / hm_g["Pu239"] if hm_g.get("Pu239", 0.0) > 0.0 else None


def _group(rows: list[dict]) -> dict | None:
    rows = [r for r in rows if r["ratio"] is not None]
    if not rows:
        return None
    tot = {n: sum(r[k] for r in rows) for n, k in (("Pu239", "pu239_g"), ("Pu240", "pu240_g"))}
    low = min(rows, key=lambda r: r["ratio"])
    return {"assemblies": len(rows), "lowest": low["ratio"], "lowest_assembly": low["assembly"],
            "batch": ratio(tot), "below_limit": sum(1 for r in rows if r["ratio"] <= LIMIT),
            "lowest_fima": min(r["fima"] for r in rows), "mean_fima": sum(r["fima"] for r in rows) / len(rows)}


def report(cycle: int, discharged: list[tuple[str, dict, float]]) -> dict:
    """discharged: (assembly, {nuclide: grams of heavy metal}, fraction of heavy atoms fissioned)."""
    rows = [{"assembly": a, "ratio": ratio(hm), "pu239_g": hm.get("Pu239", 0.0), "pu240_g": hm.get("Pu240", 0.0),
             "fima": f} for a, hm, f in discharged]
    drivers = _group([r for r in rows if "blanket" not in r["assembly"]])
    return {"cycle": cycle, "limit": LIMIT, "drivers": drivers,
            "blankets": _group([r for r in rows if "blanket" in r["assembly"]]), "all": _group(rows),
            "pass": bool(drivers and drivers["below_limit"] == 0),
            "meets_bn800_burnup": bool(drivers and drivers["lowest_fima"] >= FIMA_ASSEMBLY
                                       and drivers["mean_fima"] >= FIMA_BATCH),
            "assemblies": rows}


def _old_cycle(cdir: Path) -> dict | None:
    """The report of a finished cycle from before the test, from its saved inventories."""
    from fuel_cycle.decay_heat import assembly_atoms, chain_nuclides, default_chain
    from fuel_cycle.nfrc import HEAVY_METAL_ELEMENTS, atomic_mass, nuclide_element
    shuffle = cdir / "shuffle.json"
    if not shuffle.exists():
        return None
    gone = json.loads(shuffle.read_text())["discharged"]
    names, atoms = assembly_atoms(cdir, [d["assembly"] for d in gone], default_chain())
    hm = [(i, n) for i, n in enumerate(chain_nuclides(default_chain())) if nuclide_element(n) in HEAVY_METAL_ELEMENTS]
    fima = {d["assembly"]: d["fima"] for d in gone}
    return report(int(cdir.name[-3:]), [(a, {n: atoms[i, j] * atomic_mass(n) / 6.02214076e23 for i, n in hm}, fima[a])
                                        for j, a in enumerate(names)])


def main(run: str) -> None:
    print("cycle  drivers: lowest / batch Pu240:Pu239   blankets: lowest / batch   everything together   "
          "driver burnup, % of heavy atoms: lowest / mean   T4.5")
    cell = lambda g: f"{g['lowest']:.3f} / {g['batch']:.3f}" if g else "-"
    for cdir in sorted(Path(run).glob("cycle_*")):
        p = cdir / FILE
        d = json.loads(p.read_text()) if p.exists() else _old_cycle(cdir)
        if d and d["drivers"]:
            g = d["drivers"]
            print(f"{d['cycle']:5d}  {cell(g):>34s}   {cell(d['blankets']):>24s}   {d['all']['batch']:19.3f}   "
                  f"{100 * g['lowest_fima']:39.1f} / {100 * g['mean_fima']:.1f}   {'pass' if d['pass'] else 'FAIL'}")


if __name__ == "__main__":
    main(sys.argv[1])
