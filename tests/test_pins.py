"""Pin-level bundles and axial depletion zones."""
import math

import numpy as np
import openmc
import pytest

from geometry.params import AssemblyGeom, Prism3D
from geometry.pins import (
    PinLattice, design_from_pin_geometry, fit_pitch, max_pin_od, parse_pin_name, rings_for,
)
from geometry.universe_factory import UniverseFactory
from materials.tier1_homog import (
    FUEL_ONLY, PIN_DESIGNS, make_materials_from_loadout, make_smeared_driver,
    pin_lattice_for, resolve_recipe,
)

G = AssemblyGeom()


def test_rings():
    assert [rings_for(n) for n in (127, 169, 217, 271, 331)] == [7, 8, 9, 10, 11]
    with pytest.raises(ValueError):
        rings_for(270)


@pytest.mark.parametrize("name", ["anl_sprism_driver", "anl_abr_driver", "anl_hcr_driver"])
def test_anl_designs_give_published_pins(name):
    """ANL-AFCI-202 fractions imply 0.056 cm HT9 cladding and 75% smear density."""
    pl = PinLattice.from_cell_fractions(PIN_DESIGNS[name])
    assert pl.clad_cm == pytest.approx(0.056, abs=2e-3)
    assert pl.smear_density == pytest.approx(0.75, abs=5e-3)
    assert 1.05 < pl.p_over_d < 1.25


def test_parametric_design_matches_sprism():
    d = design_from_pin_geometry(271, 0.744)
    ref = PIN_DESIGNS["anl_sprism_driver"]
    for k in ("fuel", "bond", "coolant", "structure"):
        assert d[k] == pytest.approx(ref[k], abs=3e-3)
    assert sum(d[k] for k in ("fuel", "bond", "coolant", "structure")) == pytest.approx(1.0)
    # and the round trip keeps the geometry
    pl = PinLattice.from_cell_fractions(d)
    assert pl.pin_od_cm == pytest.approx(0.744)
    assert pl.clad_cm == pytest.approx(0.056)


def test_pin_options_resolve():
    assert parse_pin_name("p217_d0.85")["pins"] == 217
    assert parse_pin_name("anl_blanket") is None
    a = resolve_recipe({"pin_design": "p217_d0.85"})
    b = resolve_recipe({"pin_design": {"pins": 217, "pin_od_cm": 0.85}})
    assert a == b
    assert pin_lattice_for({"pin_design": "p331_d0.70"}).n_pins == 331
    with pytest.raises(ValueError, match="max OD"):
        design_from_pin_geometry(271, 0.90)
    with pytest.raises(ValueError, match="no pins"):
        pin_lattice_for({"pin_design": "legacy"})
    assert max_pin_od(271) > 0.744 > fit_pitch(271, 0.744) - 0.2


def test_pin_level_hm_matches_smeared():
    """Slug material x bundle fuel area == smeared interior x interior area."""
    fp = {"pin_design": "anl_sprism_driver"}
    smeared = make_smeared_driver("s", 0.2, u_vector="depleted", recipe=resolve_recipe(fp))
    slug = make_smeared_driver("f", 0.2, u_vector="depleted", recipe=FUEL_ONLY)
    a_in = math.sqrt(3) / 2 * G.duct_inner_flat_to_flat_cm ** 2
    smeared.volume = a_in
    slug.volume = pin_lattice_for(fp).fuel_area_cm2
    assert slug.get_mass("U238") == pytest.approx(smeared.get_mass("U238"), rel=1e-9)
    assert "Na" not in slug.get_elements()


def _sample(univ, n, half_f2f, z, rng):
    """Material names at n random points inside the duct interior at height z."""
    out = []
    while len(out) < n:
        x, y = rng.uniform(-half_f2f * 1.16, half_f2f * 1.16, 2)
        # inside the flat-top hexagon (flats at y = +-half_f2f)
        if abs(y) > half_f2f or abs(y) + math.sqrt(3) * abs(x) > 2 * half_f2f:
            continue
        cell = univ.find((x, y, z))[-1]
        out.append(cell.fill.name)
    return out


def test_bundle_fills_duct_and_zones_stack():
    asm_types = {"inner_fuel": {"universe": "u_inner_fuel",
                                "fuel_params": {"pu_hm_frac": 0.2, "pin_design": "anl_sprism_driver"}}}
    _, mats = make_materials_from_loadout(asm_types, pin_level=True)
    pl = pin_lattice_for(asm_types["inner_fuel"]["fuel_params"])
    axial = Prism3D(axial_zones=5)
    planes = [openmc.ZPlane(z0=z) for z in axial.zone_edges_cm()[1:-1]]
    zone_mats = [make_smeared_driver(f"a_z{k}", 0.2, recipe=FUEL_ONLY) for k in range(5)]
    uf = UniverseFactory(G, mats)
    u = uf.build_for_material("a", zone_mats, pin_lattice=pl, zone_planes=planes)
    assert len(uf.extra_materials) == 1

    rng = np.random.default_rng(1)
    half = G.duct_inner_flat_to_flat_cm / 2
    a_in = math.sqrt(3) / 2 * G.duct_inner_flat_to_flat_cm ** 2
    names = _sample(u, 20000, half, 0.0, rng)
    fuel_frac = sum(n == "a_z2" for n in names) / len(names)
    expect = pl.fuel_area_cm2 / a_in
    assert fuel_frac == pytest.approx(expect, abs=0.008)   # a "y" bundle clips corner pins: -0.02
    assert {"a_z2", "sodium", "ht9"} <= set(names)

    edges = axial.zone_edges_cm()
    for k in range(5):
        zc = 0.5 * (edges[k] + edges[k + 1])
        assert u.find((0.0, 0.0, zc))[-1].fill.name == f"a_z{k}"   # centre pin, slug
