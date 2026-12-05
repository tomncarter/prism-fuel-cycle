"""Smeared stand-ins for pin-level assemblies keep every atom."""
import math

import pytest

from fuel_cycle.smeared import Smearer, area_fractions
from geometry.params import AssemblyGeom
from materials.tier1_homog import make_materials_from_loadout, pin_lattice_for

G = AssemblyGeom()
A_INT = math.sqrt(3) / 2 * G.duct_inner_flat_to_flat_cm ** 2


@pytest.mark.parametrize("design", ["anl_abr_driver", "anl_sprism_driver", "anl_hcr_driver", "anl_blanket"])
def test_fractions_match_pin_geometry(design):
    pl = pin_lattice_for({"pin_design": design})
    f = area_fractions(pl)
    assert sum(f.values()) == pytest.approx(1.0)
    assert f["fuel"] * A_INT == pytest.approx(pl.fuel_area_cm2)
    assert all(v >= 0 for v in f.values())


def test_smeared_zone_conserves_atoms():
    types = {"inner_fuel": {"universe": "u_inner_fuel",
                            "fuel_params": {"pu_hm_frac": 0.2, "zr_frac": 0.1, "pin_design": "anl_abr_driver"}}}
    _, mats = make_materials_from_loadout(types, pin_level=True)
    fuel = next(m for k, m in mats.items() if m.depletable)
    pl = pin_lattice_for(types["inner_fuel"]["fuel_params"])
    mix = Smearer(mats).smear_zone(fuel, pl)
    assert mix.name == fuel.name and not mix.depletable
    pin = fuel.get_nuclide_atom_densities()
    sm = mix.get_nuclide_atom_densities()
    for nuc in ("U238", "Pu239", "Zr90"):         # only in the slug
        assert sm[nuc] * A_INT == pytest.approx(pin[nuc] * pl.fuel_area_cm2, rel=1e-6)
    assert sm["Na23"] > 0 and sm["Fe56"] > 0      # bond, coolant and clad are in
