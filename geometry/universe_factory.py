# geometry/universe_factory.py

from __future__ import annotations

import openmc
from geometry.absorbers import RodSpec
from geometry.params import AssemblyGeom
from geometry.pins import PinLattice


class UniverseFactory:
    def __init__(self, geom: AssemblyGeom, mats: dict):
        self.g = geom
        self.m = mats
        # Materials made here (pin-bundle coolant); the model builder must add them
        self.extra_materials: list[openmc.Material] = []
        self._pin_parts: dict = {}     # PinLattice -> (surfaces, coolant universe)

    def build_all(self, rods: dict[str, RodSpec] | None = None, active_height_cm: float | None = None):
        """
        Shared universes by name.  rods: {universe name: RodSpec} adds a pinned,
        translated absorber assembly per entry (geometry.absorbers.rods_from_types);
        active_height_cm is then required to place the absorber tip.
        """
        absorbers = {}
        for univ, rod in (rods or {}).items():
            if active_height_cm is None:
                raise ValueError("absorber assemblies need active_height_cm")
            absorbers[univ] = self._absorber_assy(univ, rod, active_height_cm)
        # Build shared universe objects so aliases point to the same instance
        _cr  = self._solid_assy("control_rod",   self.m["b4c"])
        _us  = self._solid_assy("ult_shutdown",  self.m["b4c_ult"])
        _gem = self._solid_assy("gem",           self.m["sodium"])
        # Fuel universes only for materials the loadout defined (e.g. no-blanket cores)
        fuel = {
            univ: self._fuel_assy(name, self.m[mat_key])
            for univ, name, mat_key in [
                ("u_inner_fuel",       "inner_fuel",       "fuel_driver_inner_homog"),
                ("u_outer_fuel",       "outer_fuel",       "fuel_driver_outer_homog"),
                ("u_internal_blanket", "internal_blanket", "fuel_blanket_internal_homog"),
                ("u_radial_blanket",   "radial_blanket",   "fuel_blanket_radial_homog"),
            ]
            if mat_key in self.m
        }
        return {
            **fuel,
            "u_reflector":        self._solid_assy("reflector", self.m["reflector"]),
            "u_shield":            self._solid_assy("shield",    self.m["shield"]),
            # control rods — two names, one universe
            "u_control":           _cr,
            "u_control_rod":       _cr,
            # ultimate shutdown rods — two names, one universe
            "u_ult_shutdown":      _us,
            "u_ultimate_shutdown": _us,
            # GEMs (sodium-flooded tube, normal operating condition)
            "u_gem":               _gem,
            "u_source":            self._solid_assy("source", self.m["sodium"]),
            # Control / shutdown position with the absorber withdrawn above the
            # core: a sodium-filled duct over the active height (rods-out state)
            "u_control_withdrawn": self._solid_assy("control_withdrawn", self.m["sodium"]),
            # Empty corner notch positions — no duct, just pool sodium
            "u_empty":             self._sodium_assy("empty"),
            **absorbers,
        }

    def build_for_material(
        self,
        position_name: str,
        interior_mat: openmc.Material | list[openmc.Material],
        pin_lattice: PinLattice | None = None,
        zone_planes: list[openmc.ZPlane] | None = None,
    ) -> openmc.Universe:
        """
        Build a fuel assembly universe for a specific position and material.
        Used by cycle_runner for per-assembly Tier-2 model construction.
        position_name should be the assembly's material_id for unique naming.

        interior_mat: one material, or one per axial zone (bottom to top), split
                      at zone_planes (the len - 1 interior zone boundaries).
        pin_lattice:  pin-by-pin bundle whose slugs are interior_mat; None keeps
                      the smeared interior.
        """
        mats = interior_mat if isinstance(interior_mat, list) else [interior_mat]
        planes = zone_planes or []
        if len(planes) != len(mats) - 1:
            raise ValueError(f"{position_name}: {len(mats)} axial zones need "
                             f"{len(mats) - 1} zone planes, got {len(planes)}")
        fills = [self._pin_bundle(m, pin_lattice) if pin_lattice else m for m in mats]
        return self._fuel_assy(position_name, fills, planes)

    def _absorber_assy(self, univ_name: str, rod: RodSpec, active_height_cm: float) -> openmc.Universe:
        """
        Outer duct (fixed) holding the moving part: inner duct around a sodium
        follower, the B4C bundle from z_tip to z_tip + L, and the pin plenum
        above.  The moving part is built with its tip at z = 0 and placed by
        the interior cell's translation.
        """
        from materials.tier1_homog import make_b4c, make_na_steel_void
        d = rod.design
        tag = univ_name.removeprefix("u_absorber_")
        length = d.absorber_length_cm or active_height_cm

        b4c = make_b4c(f"b4c_{tag}", d.b10_atom_frac, d.b4c_density_frac)
        plenum = make_na_steel_void(f"rod_plenum_{tag}", *d.plenum_fractions(self.g))
        self.extra_materials += [b4c, plenum]

        inner_out = openmc.model.HexagonalPrism(edge_length=d.inner_duct_outer_f2f(self.g) / 3 ** 0.5, orientation="x")
        inner_in = openmc.model.HexagonalPrism(edge_length=d.inner_duct_inner_f2f(self.g) / 3 ** 0.5, orientation="x")
        z_tip, z_top = openmc.ZPlane(z0=0.0), openmc.ZPlane(z0=length)
        bundle = self._pin_bundle(b4c, d.pin_lattice(self.g), gap_fill=None)

        moving = openmc.Universe(name=f"rod_{tag}")
        moving.add_cells([
            openmc.Cell(name=f"{tag}_clearance", fill=self.m["sodium"], region=+inner_out),
            openmc.Cell(name=f"{tag}_inner_duct", fill=self.m["ht9"], region=-inner_out & +inner_in),
            openmc.Cell(name=f"{tag}_follower", fill=self.m["sodium"], region=-inner_in & -z_tip),
            openmc.Cell(name=f"{tag}_absorber", fill=bundle, region=-inner_in & +z_tip & -z_top),
            openmc.Cell(name=f"{tag}_rod_plenum", fill=plenum, region=-inner_in & +z_top),
        ])

        duct_outer = openmc.model.HexagonalPrism(edge_length=self.g.duct_edge_cm, orientation="x")
        duct_inner = openmc.model.HexagonalPrism(edge_length=self.g.duct_inner_edge_cm, orientation="x")
        interior = openmc.Cell(name=f"{tag}_moving_part", fill=moving, region=-duct_inner)
        interior.translation = (0.0, 0.0, rod.tip_z(active_height_cm))
        u = openmc.Universe(name=f"assy_{tag}")
        u.add_cells([
            openmc.Cell(name=f"{tag}_background_coolant", fill=self.m["sodium"], region=+duct_outer),
            openmc.Cell(name=f"{tag}_duct", fill=self.m["ht9"], region=-duct_outer & +duct_inner),
            interior,
        ])
        return u

    def _pin_bundle(self, fuel_mat: openmc.Material, pl: PinLattice,
                    gap_fill="sodium") -> openmc.HexLattice:
        """
        Hexagonal pin lattice with fuel_mat slugs (or B4C pellets).  Its envelope is flat-top
        (orientation "x"), matching the duct; surfaces, cladding and coolant
        are shared by every bundle of the same PinLattice.
        """
        if pl not in self._pin_parts:
            surf = dict(
                fuel=openmc.ZCylinder(r=pl.r_fuel_cm),
                clad_in=openmc.ZCylinder(r=pl.r_clad_in_cm),
                clad_out=openmc.ZCylinder(r=pl.r_clad_out_cm),
            )
            coolant = self._pin_coolant(pl)
            cool_u = openmc.Universe(name=f"pin_coolant_{pl.n_pins}")
            cool_u.add_cell(openmc.Cell(fill=coolant))
            self._pin_parts[pl] = (surf, coolant, cool_u)
        surf, coolant, cool_u = self._pin_parts[pl]

        pin = openmc.Universe(name=f"pin_{fuel_mat.name}")
        cells = [openmc.Cell(name=f"{fuel_mat.name}_slug", fill=fuel_mat, region=-surf["fuel"])]
        if pl.r_clad_in_cm > pl.r_fuel_cm:   # bond sodium (fuel) or He gap as void (gap_fill=None)
            cells.append(openmc.Cell(name=f"{fuel_mat.name}_gap",
                                     fill=self.m[gap_fill] if gap_fill else None,
                                     region=+surf["fuel"] & -surf["clad_in"]))
        cells.append(openmc.Cell(name=f"{fuel_mat.name}_clad", fill=self.m["ht9"],
                                 region=+surf["clad_in"] & -surf["clad_out"]))
        cells.append(openmc.Cell(name=f"{fuel_mat.name}_coolant", fill=coolant, region=+surf["clad_out"]))
        pin.add_cells(cells)

        lat = openmc.HexLattice(name=f"bundle_{fuel_mat.name}")
        lat.orientation = "x"
        lat.center = (0.0, 0.0)
        lat.pitch = (pl.pitch_cm,)
        lat.universes = [[pin] * (6 * k) for k in range(pl.rings - 1, 0, -1)] + [[pin]]
        lat.outer = cool_u
        return lat

    def _pin_coolant(self, pl: PinLattice) -> openmc.Material:
        """Sodium with the bundle's wire wrap (and leftover structure) smeared in."""
        from materials.tier1_homog import T_COOLANT_K, make_blended_na_steel
        m = make_blended_na_steel(f"pin_coolant_{pl.n_pins}p_{pl.pin_od_cm:.3f}",
                                  pl.coolant_steel_frac, T_COOLANT_K)
        m.depletable = False
        self.extra_materials.append(m)
        return m

    def _fuel_assy(self, name: str, interior_mat, zone_planes=()) -> openmc.Universe:
        """
        Duct + interior.  interior_mat is a fill (material or pin lattice) or a
        list of fills stacked bottom to top between zone_planes.
        """
        fills = interior_mat if isinstance(interior_mat, list) else [interior_mat]
        u = openmc.Universe(name=f"assy_{name}")

        duct_outer = openmc.model.HexagonalPrism(edge_length=self.g.duct_edge_cm, orientation="x")
        duct_inner = openmc.model.HexagonalPrism(edge_length=self.g.duct_inner_edge_cm, orientation="x")

        background = openmc.Cell(
            name=f"{name}_background_coolant",
            fill=self.m["sodium"],
            region=+duct_outer
        )

        duct = openmc.Cell(
            name=f"{name}_duct",
            fill=self.m["ht9"],
            region=-duct_outer & +duct_inner
        )

        interiors = []
        for k, fill in enumerate(fills):
            region = -duct_inner
            if k > 0:
                region &= +zone_planes[k - 1]
            if k < len(fills) - 1:
                region &= -zone_planes[k]
            suffix = f"_z{k}" if len(fills) > 1 else ""
            interiors.append(openmc.Cell(name=f"{name}_interior_region{suffix}",
                                         fill=fill, region=region))

        u.add_cells([background, duct, *interiors])
        return u

    def _sodium_assy(self, name: str) -> openmc.Universe:
        """No-duct sodium universe for empty (absent) lattice positions."""
        u = openmc.Universe(name=f"assy_{name}")
        u.add_cell(openmc.Cell(name=f"{name}_coolant", fill=self.m["sodium"]))
        return u

    def _solid_assy(self, name: str, fill_mat: openmc.Material) -> openmc.Universe:
        u = openmc.Universe(name=f"assy_{name}")

        duct_outer = openmc.model.HexagonalPrism(edge_length=self.g.duct_edge_cm, orientation="x")
        duct_inner = openmc.model.HexagonalPrism(edge_length=self.g.duct_inner_edge_cm, orientation="x")

        background = openmc.Cell(
            name=f"{name}_background_coolant",
            fill=self.m["sodium"],
            region=+duct_outer
        )

        duct = openmc.Cell(
            name=f"{name}_duct",
            fill=self.m["ht9"],
            region=-duct_outer & +duct_inner
        )

        interior = openmc.Cell(
            name=f"{name}_interior_region",
            fill=fill_mat,
            region=-duct_inner
        )

        u.add_cells([background, duct, interior])
        return u
