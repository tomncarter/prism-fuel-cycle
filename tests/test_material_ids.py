"""Fixed depletable-material ids, so a resumed cycle matches depletion_results.h5."""
import openmc

from fuel_cycle.cycle_runner import MATERIAL_ID_BASE, _pin_material_ids


def _mats(names):
    out = {}
    for n in names:
        m = openmc.Material(name=n)
        m.add_nuclide("U238", 1.0)
        out.setdefault(n.rsplit("_z", 1)[0], []).append(m)
    return out


NAMES = ["inner_fuel_q+1_r-1_c000_z1", "inner_fuel_q+1_r-1_c000_z0", "outer_fuel_q+5_r-2_c001_z0"]


def test_ids_independent_of_creation_history(tmp_path):
    a = _mats(NAMES)
    _pin_material_ids(a, str(tmp_path))
    for _ in range(50):                      # a later process / cycle made other materials first
        openmc.Material()
    b = _mats(list(reversed(NAMES)))
    _pin_material_ids(b, str(tmp_path))
    ids = lambda d: {m.name: m.id for zs in d.values() for m in zs}
    assert ids(a) == ids(b)
    assert min(ids(a).values()) == MATERIAL_ID_BASE


def test_reuses_ids_of_existing_cycle_xml(tmp_path):
    old = _mats(NAMES)
    for i, m in enumerate(m for zs in old.values() for m in zs):
        m.id = 500 + i
    openmc.Materials([m for zs in old.values() for m in zs]).export_to_xml(tmp_path / "materials.xml")
    new = _mats(NAMES)
    other = openmc.Material(name="sodium")
    other.id = 501                           # structural material holding a fuel id in this process
    _pin_material_ids(new, str(tmp_path), others=[other])
    assert {m.name: m.id for zs in new.values() for m in zs} == \
           {m.name: m.id for zs in old.values() for m in zs}
    assert other.id not in {500, 501, 502}
