# fuel_cycle/smeared.py
"""
Smeared stand-ins for pin-level assemblies, for the fast transport-only searches
(reload loading, rod position, shuffle optimiser).

A pin-level assembly's fuel material holds only the slug (U/TRU-Zr plus its
fission products); the bond sodium, HT9 cladding and wire-wrapped coolant are
separate shared materials.  smear_zone() mixes the four by their area
fractions of the duct interior, so the smeared interior carries exactly the
same atoms per unit height as the pin bundle and the same assembly can be
dropped into the Tier-1 (smeared) geometry under the same name.  Only the
heterogeneity (self-shielding inside the pin) is lost; the cycle runner
measures that bias every cycle and corrects the search target for it
(CycleRunner._search_bias).
"""
from __future__ import annotations

import math

import openmc

from geometry.params import AssemblyGeom
from geometry.pins import PinLattice
from materials.tier1_homog import T_COOLANT_K, T_INTERIOR_K, make_blended_na_steel


def area_fractions(pl: PinLattice, geom: AssemblyGeom | None = None) -> dict:
    """Volume fractions of the duct interior: fuel slug, bond gap, cladding, coolant (incl. wire)."""
    g = geom or AssemblyGeom()
    a_int = math.sqrt(3.0) / 2.0 * g.duct_inner_flat_to_flat_cm ** 2
    circ = lambda r: pl.n_pins * math.pi * r ** 2
    f = dict(fuel=circ(pl.r_fuel_cm) / a_int,
             gap=(circ(pl.r_clad_in_cm) - circ(pl.r_fuel_cm)) / a_int,
             clad=(circ(pl.r_clad_out_cm) - circ(pl.r_clad_in_cm)) / a_int)
    f["coolant"] = 1.0 - sum(f.values())
    if f["coolant"] <= 0.0:
        raise ValueError(f"pins overfill the duct: {f}")
    return f


class Smearer:
    """Builds smeared copies of pin-level zone materials; shared parts made once per lattice."""

    def __init__(self, base_mats: dict, geom: AssemblyGeom | None = None):
        self.m = base_mats
        self.g = geom or AssemblyGeom()
        self._coolant: dict = {}

    def _coolant_for(self, pl: PinLattice) -> openmc.Material:
        if pl not in self._coolant:
            self._coolant[pl] = make_blended_na_steel(f"_smear_cool_{pl.n_pins}", pl.coolant_steel_frac,
                                                      T_COOLANT_K)
        return self._coolant[pl]

    def smear_zone(self, fuel: openmc.Material, pl: PinLattice) -> openmc.Material:
        """Homogenised interior with the same name as `fuel`; not depletable."""
        f = area_fractions(pl, self.g)
        parts = [(fuel, f["fuel"]), (self.m["ht9"], f["clad"]), (self._coolant_for(pl), f["coolant"])]
        if f["gap"] > 1e-9:
            parts.append((self.m["sodium"], f["gap"]))
        mix = openmc.Material.mix_materials([p for p, _ in parts], [v for _, v in parts], "vo",
                                            name=fuel.name)
        mix.temperature = T_INTERIOR_K
        mix.depletable = False
        return mix

    def smear(self, per_asm: dict, lattice_of: dict) -> dict:
        """{assembly: [zone mats]} -> same with every zone smeared; lattice_of: assembly -> PinLattice."""
        return {a: [self.smear_zone(z, lattice_of[a]) for z in zones] for a, zones in per_asm.items()}
