# geometry/absorbers.py
"""
Control and shutdown assemblies: pinned B4C absorber bundles that move.

An absorber assembly type in a loadout:

    "control": {
      "universe": "u_control",            # documentation only; the builder uses u_absorber_<type>
      "absorber": "control_37",           # ABSORBER_DESIGNS key, or a dict (optionally {"design": key, ...overrides})
      "insertion": 0.25                   # fraction of the active height covered by B4C (0 = out, 1 = in)
    }

Geometry, outside in: the fixed outer duct (same as every assembly), a sodium
clearance, then the moving part, which is one universe filled into the outer
duct with translation (0, 0, z_tip):

    z_tip + L .. : pin plenum (cladding + wire steel, sodium, gas as void)
    z_tip .. +L  : B4C pin bundle (pellet | He gap as void | HT9 clad | Na + wire)
    .. z_tip     : sodium follower
    inner duct wall (HT9) around all three

z_tip = H/2 - insertion * H, so insertion 0 puts the absorber tip at the top of
the active core (all follower in the core) and 1 at the bottom (all B4C).  The
absorber length L defaults to the active height.

ASSUMED DESIGNS.  No PRISM / S-PRISM absorber-assembly data is in sources/.
ABSORBER_DESIGNS are engineering guesses in the range of sodium fast reactor
practice (few large B4C pins inside an inner duct, ~90% dense pellets, He
bond, ~0.06 cm cladding): a control rod with smaller pins and less B4C, and an
ultimate shutdown rod with fewer, much larger pins and more B4C.  Both use
natural boron; b10_atom_frac is the enrichment knob.  Replace with design data
when available.

Comparison (2026-12-21): Abou-Jaoude & Youinou, "Evaluation of Control Rod Designs for the
Versatile Test Reactor", INL/CON-18-45489 (2018), https://www.osti.gov/servlets/purl/1478782 (VTR,
not PRISM).  Designs: 61/37/19/7 B4C pins per assembly, B4C volume fraction 26-39 %, starting
enrichment 48 % B-10 (Rowlands 1985).  An enrichment search for 8000 pcm bank worth gave
60.5/51.4/44.7/39.1 % B-10.  They recommend 19 pins at ~44 % for both control and safety rods.  The
sizing criterion is N-1 (most reactive assembly stuck).  End-of-life worth loss after 1.5e22
(n,alpha)/cc is -1050 to -1782 pcm; B4C is not depleted here.  The pin centreline temperature at
115 W/cc is 609-2362 C (7 pins: 401 C margin to melting).  It cites GE's PRISM PSID (GEFR-00793,
1986, Vol. VI App. G) for a 61-pin absorber; that document is not in sources/.  The campaign's
control_37 at 90 % B-10 (2026-12-21) has 38 % B4C of the duct interior, the high end of that
range, and a higher enrichment than their search needed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace

from geometry.params import AssemblyGeom
from geometry.pins import PinLattice, rings_for

B10_NATURAL = 0.199


@dataclass(frozen=True)
class AbsorberDesign:
    pins: int
    pin_od_cm: float
    clad_cm: float = 0.06
    pellet_smear: float = 0.85          # pellet area / clad-ID area; the rest is He gap (void)
    wire_cm: float = 0.12               # wire wrap: pitch = OD + wire
    b10_atom_frac: float = B10_NATURAL
    b4c_density_frac: float = 0.92      # of theoretical density
    inner_duct_wall_cm: float = 0.20
    inner_duct_clearance_cm: float = 0.30   # sodium gap to the outer duct, each side
    absorber_length_cm: float | None = None  # None = active height

    # -- inner duct ---------------------------------------------------------
    def inner_duct_outer_f2f(self, g: AssemblyGeom) -> float:
        return g.duct_inner_flat_to_flat_cm - 2.0 * self.inner_duct_clearance_cm

    def inner_duct_inner_f2f(self, g: AssemblyGeom) -> float:
        return self.inner_duct_outer_f2f(g) - 2.0 * self.inner_duct_wall_cm

    # -- bundle -------------------------------------------------------------
    @property
    def pitch_cm(self) -> float:
        return self.pin_od_cm + self.wire_cm

    def pin_lattice(self, g: AssemblyGeom | None = None) -> PinLattice:
        """The B4C bundle as a PinLattice (r_fuel = pellet radius); checks it fits."""
        g = g or AssemblyGeom()
        rings = rings_for(self.pins)
        envelope = math.sqrt(3.0) * (rings - 1) * self.pitch_cm + self.pin_od_cm + 2.0 * self.wire_cm
        room = self.inner_duct_inner_f2f(g)
        if envelope > room + 1e-9:
            raise ValueError(f"{self.pins} absorber pins of OD {self.pin_od_cm} cm need "
                             f"{envelope:.3f} cm across flats; the inner duct has {room:.3f} cm")
        r_co = self.pin_od_cm / 2.0
        r_ci = r_co - self.clad_cm
        if r_ci <= 0.0 or not 0.0 < self.pellet_smear <= 1.0:
            raise ValueError("absorber cladding thicker than the pin radius, or pellet_smear outside (0, 1]")
        cell = math.sqrt(3.0) / 2.0 * self.pitch_cm ** 2
        wire_frac = (math.pi * self.wire_cm ** 2 / 4.0) / (cell - math.pi * r_co ** 2)
        return PinLattice(n_pins=self.pins, pitch_cm=self.pitch_cm,
                          r_fuel_cm=r_ci * math.sqrt(self.pellet_smear),
                          r_clad_in_cm=r_ci, r_clad_out_cm=r_co, coolant_steel_frac=wire_frac)

    def b4c_area_frac(self, g: AssemblyGeom | None = None) -> float:
        """B4C pellet area / outer-duct interior area (the smeared solid model had 1.0)."""
        g = g or AssemblyGeom()
        pl = self.pin_lattice(g)
        return pl.fuel_area_cm2 / (math.sqrt(3.0) / 2.0 * g.duct_inner_flat_to_flat_cm ** 2)

    def plenum_fractions(self, g: AssemblyGeom | None = None) -> tuple[float, float]:
        """(sodium, steel) volume fractions inside the inner duct above the B4C (gas = void)."""
        g = g or AssemblyGeom()
        pl = self.pin_lattice(g)
        a_in = math.sqrt(3.0) / 2.0 * self.inner_duct_inner_f2f(g) ** 2
        a_pins = pl.n_pins * math.pi * pl.r_clad_out_cm ** 2
        a_clad = pl.n_pins * math.pi * (pl.r_clad_out_cm ** 2 - pl.r_clad_in_cm ** 2)
        a_cool = a_in - a_pins
        steel = a_clad + pl.coolant_steel_frac * a_cool
        return (1.0 - pl.coolant_steel_frac) * a_cool / a_in, steel / a_in

    def describe(self, g: AssemblyGeom | None = None) -> str:
        pl = self.pin_lattice(g)
        return (f"{self.pins} B4C pins, OD {self.pin_od_cm} cm, P/D {pl.p_over_d:.3f}, "
                f"B-10 {self.b10_atom_frac:.3f}, {self.b4c_density_frac:.0%} TD, "
                f"B4C {self.b4c_area_frac(g):.1%} of duct interior")


# Assumed designs (see module docstring)
ABSORBER_DESIGNS = {
    # Primary control: more, smaller pins; ~38% of the duct interior is B4C
    "control_37":  AbsorberDesign(pins=37, pin_od_cm=1.85),
    # Ultimate shutdown: fewer, much larger pins; ~51% B4C
    "shutdown_19": AbsorberDesign(pins=19, pin_od_cm=2.90),
}


def resolve_absorber(spec) -> AbsorberDesign:
    """ABSORBER_DESIGNS key, or a dict of AbsorberDesign fields, optionally {"design": key, ...overrides}."""
    if isinstance(spec, str):
        if spec not in ABSORBER_DESIGNS:
            raise ValueError(f"unknown absorber design {spec!r}; choose from {sorted(ABSORBER_DESIGNS)} or a dict")
        return ABSORBER_DESIGNS[spec]
    spec = dict(spec)
    base = spec.pop("design", None)
    return replace(resolve_absorber(base), **spec) if base else AbsorberDesign(**spec)


def absorber_universe(type_name: str) -> str:
    return f"u_absorber_{type_name}"


@dataclass(frozen=True)
class RodSpec:
    design: AbsorberDesign
    insertion: float   # fraction of the active height covered by B4C

    def tip_z(self, active_height_cm: float) -> float:
        return active_height_cm / 2.0 - self.insertion * active_height_cm


def rods_from_types(asm_types: dict) -> dict[str, RodSpec]:
    """{universe name: RodSpec} for every assembly type with an "absorber" entry."""
    rods = {}
    for type_name, at in asm_types.items():
        if "absorber" not in at:
            continue
        ins = float(at.get("insertion", 0.0))
        if not 0.0 <= ins <= 1.0:
            raise ValueError(f"{type_name}: insertion {ins} outside [0, 1]")
        design = resolve_absorber(at["absorber"])
        design.pin_lattice()   # fit check at load time
        rods[absorber_universe(type_name)] = RodSpec(design, ins)
    return rods
