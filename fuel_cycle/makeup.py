# fuel_cycle/makeup.py
"""
Makeup report of each reload (campaign 2, S1.5 and T7.5): how much fissile material came from outside.

cycle_runner writes cycle_NNN/makeup.json at every refuelling:
  sources        kg of TRU and fissile in the fresh fuel, by source (recovered, external Pu, HALEU,
                 recovered U, makeup U)
  stock          recovered TRU before, added, used and left
  closure        the fresh fuel's own composition against the sum of its sources, and the TRU stock
                 change against what was added and used; both must close to 0.1 %

    ./run_openmc.sh python -m fuel_cycle.makeup runs/<run>     # table, totals and T7.5
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from fuel_cycle.nfrc import TRU_ELEMENTS, atomic_mass, nuclide_element

FILE = "makeup.json"
FISSILE = ("U235", "Pu239", "Pu241")
EXTERNAL = ("external_tru", "enriched_u")     # makeup U (depleted) isn't fissile makeup
ZERO_KG = 0.5                                 # below this an external feed counts as zero
CLOSURE = 1e-3


def _kg(comp: dict) -> dict:
    return {"hm_kg": sum(comp.values()) / 1e3,
            "tru_kg": sum(g for n, g in comp.items() if nuclide_element(n) in TRU_ELEMENTS) / 1e3,
            "fissile_kg": sum(comp.get(n, 0.0) for n in FISSILE) / 1e3}


def _off(a: float, b: float) -> float:
    return abs(a - b) / max(abs(a), abs(b), 1e-9) if max(abs(a), abs(b)) > 1e-6 else 0.0


def report(cycle: int, sources: dict, fresh: list[tuple[dict, float]], stock_before_g: float,
           added_g: float, stock_after_g: float, cooling_tru_g: float) -> dict:
    """
    sources: name -> {nuclide: grams} drawn for this reload; fresh: (HM atom fractions, moles) of each
    fresh assembly; stock_*: recovered TRU before the released fuel was added, added, and left.
    """
    made: dict = {}
    for vec, mol in fresh:
        for n, f in vec.items():
            made[n] = made.get(n, 0.0) + f * mol * atomic_mass(n)
    src = {k: _kg(v) for k, v in sources.items()}
    fab = _kg(made)
    used = sources.get("recovered_tru", {})
    stock_err = abs(stock_before_g + added_g - sum(used.values()) - stock_after_g) / max(
        stock_before_g + added_g, 1.0)
    closure = {k: _off(fab[k], sum(s[k] for s in src.values())) for k in fab}
    closure["stock"] = stock_err
    return {"cycle": cycle, "reload": cycle + 1, "sources": src, "fabricated": fab,
            "external_fissile_kg": sum(src[k]["fissile_kg"] for k in EXTERNAL if k in src),
            "external_tru_kg": src.get("external_tru", {}).get("tru_kg", 0.0),
            "stock_tru_kg": {"before": stock_before_g / 1e3, "recovered": added_g / 1e3,
                             "used": sum(used.values()) / 1e3, "after": stock_after_g / 1e3},
            "cooling_tru_kg": cooling_tru_g / 1e3,
            "closure": closure, "closes": all(v <= CLOSURE for v in closure.values())}


def load(run: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(Path(run).glob(f"cycle_*/{FILE}"))]


def judge(docs: list[dict], needed: int = 3) -> dict:
    """T7.5: external fissile is zero in `needed` consecutive reloads and stays zero to the last one."""
    ext = [d["external_fissile_kg"] for d in docs]
    n = 0
    for x in reversed(ext):
        if x > ZERO_KG:
            break
        n += 1
    return {"total_external_fissile_kg": sum(ext), "zero_reloads": n,
            "zero_from_reload": docs[len(ext) - n]["reload"] if n else None,
            "status": "pass" if n >= needed else "pending", "closes": all(d["closes"] for d in docs)}


def main(run: str) -> None:
    docs = load(Path(run))
    if not docs:
        sys.exit(f"{run}: no {FILE} yet")
    print("reload  external fissile  external TRU  recovered TRU used  stock left  cooling TRU  closes   (kg)")
    for d in docs:
        s = d["stock_tru_kg"]
        print(f"{d['reload']:6d}  {d['external_fissile_kg']:16.1f}  {d['external_tru_kg']:12.1f}  {s['used']:18.1f}"
              f"  {s['after']:10.1f}  {d['cooling_tru_kg']:11.1f}  {'yes' if d['closes'] else 'NO'}")
    j = judge(docs)
    print(f"total external fissile {j['total_external_fissile_kg']:.1f} kg; T7.5 {j['status']}: "
          + (f"zero since reload {j['zero_from_reload']} ({j['zero_reloads']} in a row)" if j["zero_reloads"]
             else "last reload still needed external fissile"))


if __name__ == "__main__":
    main(sys.argv[1])
