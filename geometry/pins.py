# geometry/pins.py
"""
Pin-level (Tier-3) fuel assembly geometry: a hexagonal bundle of wire-wrapped
pins inside the duct.

    fuel slug | bond sodium | HT9 cladding | coolant (sodium + smeared wire wrap)

A bundle is fixed by its pin count, pin OD and the duct it sits in.  The pin
pitch is the largest that fits the duct interior with a wire-wrap gap (p - OD)
between neighbouring pins and between the outer pins and the duct wall:

    F_in = sqrt(3) (R - 1) p + 2 p - OD        (R = rings, flat-to-flat F_in)

so p = (F_in + OD) / (sqrt(3) (R - 1) + 2) and the wire diameter is p - OD.
For ANL's S-PRISM driver (271 pins, OD 0.744 cm) this gives p/D = 1.197.

Two ways to make a PinLattice:
  - from_cell_fractions(): a PIN_DESIGNS entry (whole-cell volume fractions,
    as in ANL-AFCI-202 and Till & Chang Table 14-3).  Radii are set so each
    pin holds exactly the design's fuel and bond; structure left over after
    the duct and cladding is the wire wrap, smeared into the coolant.  The
    heavy-metal loading is therefore identical to the smeared (Tier-2) model.
  - design_from_pin_geometry(): pin count + OD (+ cladding thickness, smear
    density), giving the cell fractions too, so the same design can run
    smeared or pin-by-pin.

Geometry only; no OpenMC objects here (see UniverseFactory._pin_bundle).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from geometry.params import AssemblyGeom

# ANL-AFCI-202 S-PRISM / ABR metal driver: 0.056 cm HT9 cladding, 75% smear
# density.  Both fall out of the anl_sprism_driver volume fractions (r_ci =
# 0.316 cm inside a 0.372 cm outer radius; slug/clad-ID area = 0.750).
DEFAULT_CLAD_CM = 0.056
DEFAULT_SMEAR_DENSITY = 0.75
MIN_WIRE_CM = 0.05   # thinner wire-wrap gaps are not credible bundles

_PIN_NAME_RE = re.compile(r"^p(?P<pins>\d+)_d(?P<od>\d*\.?\d+)$")


def rings_for(n_pins: int) -> int:
    """Rings R of a full hexagonal bundle, n = 3R(R-1) + 1 (127 -> 7, 271 -> 10)."""
    r = round((3 + math.sqrt(9 - 12 * (1 - n_pins))) / 6)
    if r < 1 or 3 * r * (r - 1) + 1 != n_pins:
        valid = [3 * k * (k - 1) + 1 for k in range(5, 13)]
        raise ValueError(f"{n_pins} pins is not a full hexagonal bundle; choose from {valid}")
    return r


def fit_pitch(n_pins: int, pin_od_cm: float, geom: AssemblyGeom | None = None) -> float:
    """Pin pitch (cm) that fills the duct interior; see module docstring."""
    g = geom or AssemblyGeom()
    rings = rings_for(n_pins)
    return (g.duct_inner_flat_to_flat_cm + pin_od_cm) / (math.sqrt(3.0) * (rings - 1) + 2.0)


def max_pin_od(n_pins: int, min_wire_cm: float = MIN_WIRE_CM, geom: AssemblyGeom | None = None) -> float:
    """Largest pin OD (cm) leaving a wire-wrap gap of min_wire_cm."""
    g = geom or AssemblyGeom()
    d = math.sqrt(3.0) * (rings_for(n_pins) - 1) + 2.0
    return (g.duct_inner_flat_to_flat_cm - min_wire_cm * d) / (d - 1.0)


def _areas(geom: AssemblyGeom) -> tuple[float, float, float]:
    """(lattice cell, duct interior, duct wall) areas in cm^2."""
    hexa = lambda f2f: math.sqrt(3.0) / 2.0 * f2f ** 2
    a_cell = hexa(geom.assembly_pitch_cm)
    a_in = hexa(geom.duct_inner_flat_to_flat_cm)
    return a_cell, a_in, hexa(geom.duct_flat_to_flat_cm) - a_in


@dataclass(frozen=True)
class PinLattice:
    """One assembly type's pin bundle (all lengths in cm)."""
    n_pins: int
    pitch_cm: float
    r_fuel_cm: float
    r_clad_in_cm: float
    r_clad_out_cm: float
    coolant_steel_frac: float   # wire wrap + leftover structure, smeared into the coolant

    @property
    def rings(self) -> int:
        return rings_for(self.n_pins)

    @property
    def pin_od_cm(self) -> float:
        return 2.0 * self.r_clad_out_cm

    @property
    def clad_cm(self) -> float:
        return self.r_clad_out_cm - self.r_clad_in_cm

    @property
    def smear_density(self) -> float:
        return (self.r_fuel_cm / self.r_clad_in_cm) ** 2

    @property
    def p_over_d(self) -> float:
        return self.pitch_cm / self.pin_od_cm

    @property
    def fuel_area_cm2(self) -> float:
        """Fuel slug cross-section of the whole bundle."""
        return self.n_pins * math.pi * self.r_fuel_cm ** 2

    def describe(self) -> str:
        return (f"{self.n_pins} pins, OD {self.pin_od_cm:.3f} cm, P/D {self.p_over_d:.3f}, "
                f"clad {self.clad_cm:.3f} cm, smear {self.smear_density:.2f}, "
                f"wire/steel in coolant {self.coolant_steel_frac:.3f}")

    @classmethod
    def from_cell_fractions(cls, design: dict, geom: AssemblyGeom | None = None) -> "PinLattice":
        """
        Bundle reproducing a design's whole-cell fractions {pins, pin_od_cm, fuel,
        bond, coolant, structure} exactly for fuel, bond and total steel.
        """
        g = geom or AssemblyGeom()
        n, od = int(design["pins"]), float(design["pin_od_cm"])
        a_cell, a_in, a_duct = _areas(g)
        pitch = fit_pitch(n, od, g)
        if pitch - od < MIN_WIRE_CM:
            raise ValueError(
                f"{n} pins of OD {od} cm do not fit a {g.duct_inner_flat_to_flat_cm:.3f} cm duct "
                f"(pitch {pitch:.4f} cm; max OD {max_pin_od(n, geom=g):.3f} cm)")
        a_fuel = design["fuel"] * a_cell / n
        a_bond = design.get("bond", 0.0) * a_cell / n
        r_f = math.sqrt(a_fuel / math.pi)
        r_ci = math.sqrt((a_fuel + a_bond) / math.pi)
        r_co = od / 2.0
        if r_co <= r_ci:
            raise ValueError(f"design fuel+bond area needs clad ID {2 * r_ci:.3f} cm > pin OD {od} cm")
        steel_left = design["structure"] * a_cell - a_duct - n * math.pi * (r_co ** 2 - r_ci ** 2)
        coolant_area = a_in - n * math.pi * r_co ** 2
        if steel_left < -1e-3 * a_cell:
            raise ValueError(
                f"design structure fraction {design['structure']} is below duct + cladding "
                f"({(a_duct + n * math.pi * (r_co ** 2 - r_ci ** 2)) / a_cell:.3f})")
        return cls(n_pins=n, pitch_cm=pitch, r_fuel_cm=r_f, r_clad_in_cm=r_ci, r_clad_out_cm=r_co,
                   coolant_steel_frac=max(steel_left, 0.0) / coolant_area)


def design_from_pin_geometry(
    pins: int,
    pin_od_cm: float,
    clad_cm: float = DEFAULT_CLAD_CM,
    smear_density: float = DEFAULT_SMEAR_DENSITY,
    geom: AssemblyGeom | None = None,
) -> dict:
    """
    Whole-cell volume fractions (PIN_DESIGNS format) of a bundle given by pin
    count and OD.  The wire wrap fills the fitted gap (diameter p - OD; helix
    lengthening neglected).
    """
    g = geom or AssemblyGeom()
    a_cell, _, a_duct = _areas(g)
    pitch = fit_pitch(pins, pin_od_cm, g)
    wire = pitch - pin_od_cm
    if wire < MIN_WIRE_CM:
        raise ValueError(
            f"{pins} pins of OD {pin_od_cm} cm leave a {wire:.3f} cm wire gap "
            f"(< {MIN_WIRE_CM}); max OD for {pins} pins is {max_pin_od(pins, geom=g):.3f} cm")
    r_co = pin_od_cm / 2.0
    r_ci = r_co - clad_cm
    if r_ci <= 0.0 or not 0.0 < smear_density <= 1.0:
        raise ValueError("cladding thicker than the pin radius, or smear density outside (0, 1]")
    a_inside = math.pi * r_ci ** 2
    fuel = pins * smear_density * a_inside / a_cell
    bond = pins * (1.0 - smear_density) * a_inside / a_cell
    structure = (a_duct + pins * (math.pi * (r_co ** 2 - r_ci ** 2) + math.pi * wire ** 2 / 4.0)) / a_cell
    return dict(pins=pins, pin_od_cm=pin_od_cm, fuel=fuel, bond=bond,
                coolant=1.0 - fuel - bond - structure, structure=structure,
                clad_cm=clad_cm, smear_density=smear_density)


def parse_pin_name(name: str) -> dict | None:
    """'p217_d0.85' -> design_from_pin_geometry(217, 0.85); None if not that form."""
    m = _PIN_NAME_RE.match(name)
    if not m:
        return None
    return design_from_pin_geometry(int(m["pins"]), float(m["od"]))
