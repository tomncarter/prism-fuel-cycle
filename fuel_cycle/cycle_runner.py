# fuel_cycle/cycle_runner.py
"""
Cycle-managed fuel cycle loop for PRISM.

Orchestrates:
  - Per-cycle OpenMC model construction (one material per assembly)
  - Transport + depletion execution
  - BOC/EOC composition extraction from depletion_results.h5
  - Batch management (discharge, cooling, NFRC, fresh reload)
  - Recovered U/TRU stocks and external makeup (reactor-grade Pu by default)
  - CycleState persistence between cycles
  - Equilibrium detection

Assembly naming: each assembly gets a unique material name, the lattice slot it
occupies plus its load cycle (e.g. "inner_fuel_q+1_r-2_c004").  Slots are
reused; names are not, so a fresh assembly never inherits the composition of
the one it replaced.  With axial depletion zones ("axial_zones" > 1) each
assembly holds one material per zone, "<assembly>_z0" (bottom) .. "_z<n-1>";
assemblies never move axially, so zone k carries over to zone k.

Geometry detail ("pin_level", "axial_zones": loadout keys or CLI flags) is
fixed for a run directory and recorded in model_detail.json.

Directory layout produced:
  {run_dir}/
    cycle_state.json         ← mutable state ledger (updated each cycle)
    cycle_000/
      materials.xml
      geometry.xml
      settings.xml
      tallies.xml
      openmc_simulation_n{i}.h5
      depletion_results.h5
    cycle_001/
      ...
"""
from __future__ import annotations

import itertools
import json
import math
import os
import re
import shutil
import socket
import sys
import time
import warnings
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

import openmc
import openmc.deplete

from core_maps.loader import load_axial, load_core, load_pin_level, AssemblyPosition
from build_prism_core import build_model_per_assembly, RUN_PROFILES, CHAIN_FILE, POWER_MWth
from geometry.absorbers import RodSpec, absorber_universe, rods_from_types
from geometry.params import AssemblyGeom
from materials.tier1_homog import make_materials_from_loadout, pin_lattice_for, PU_VECTORS, U_VECTORS
from fuel_cycle.state import CycleState, InCoreEntry, CycleRecord, assembly_id
from fuel_cycle.nfrc import (
    NFRCConfig, HEAVY_METAL_ELEMENTS, TRU_ELEMENTS,
    nuclide_element, electrorefine, decay, fabricate, compute_tru_metrics, atomic_mass,
)
from fuel_cycle import cycle_end, disposition, makeup
from fuel_cycle.batch_manager import BatchConfig, BatchManager
from fuel_cycle.nuclide_trim import DROPPED_FILE, latest_dropped, trim_materials
from fuel_cycle.seeds import SeedLog
from fuel_cycle.smeared import Smearer
from fuel_cycle.shuffle import (STRATEGIES, apply_plan, candidate_plans, plan_shuffle, symmetric_stagger,
                                symmetry_groups)
from fuel_cycle.search import DRIVER_UNIVERSES, secant_search


# Assembly universes that carry depletable heavy metal -> zone-default material key
BLANKET_UNIVERSES = {
    "u_internal_blanket": "fuel_blanket_internal_homog",
    "u_radial_blanket":   "fuel_blanket_radial_homog",
}

FISSILE_NUCLIDES = ("U235", "Pu239", "Pu241")
# Depletable fuel material: <type>_q<q>_r<r>_c<cycle loaded>[_z<axial zone>]
MATERIAL_RE = re.compile(r"^(?P<type>.+)_q[+-]?\d+_r[+-]?\d+_c\d+(?:_z(?P<zone>\d+))?$")
AVOGADRO = 6.02214076e23

# How fresh drivers are fabricated at each reload (CycleRunnerConfig.reload_mode)
#   tru                 TRU/HM = startup fraction x scale; recovered TRU first, external
#                       feed for the shortfall (Pu and UNF-TRU missions)
#   haleu_once_through  no reprocessing: discharged fuel goes to storage; fresh drivers are
#                       HALEU + DU with HALEU fraction = startup fraction x scale
#   haleu_to_tru        HALEU startup moving to U/TRU recycle (EG24): every reload takes the
#                       recovered TRU, HALEU tops up the U matrix.  One knob x:
#                       x <= 1 uses x of the available TRU and no HALEU;
#                       x >= 1 uses all of it plus HALEU fraction (x - 1) x startup fraction
RELOAD_MODES = ("tru", "haleu_once_through", "haleu_to_tru")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def warm_settings(prof: dict, source: Optional[Path], warm_inactive: int) -> dict:
    """
    Settings overrides for a search transport at run profile `prof`.  With `source` (a
    fission-source file from the same core), start from it with warm_inactive inactive
    batches, keeping the profile's number of active batches.
    """
    out = {"particles": prof["particles"], "batches": prof["batches"], "inactive": prof["inactive"]}
    if source is not None:
        inactive = min(warm_inactive, prof["inactive"])
        out.update(inactive=inactive, batches=prof["batches"] - prof["inactive"] + inactive,
                   source=openmc.FileSource(str(source)))
    return out


@dataclass
class CycleRunnerConfig:
    """All tunable parameters for a cycle runner session."""
    # Depletion
    chain_file: str = CHAIN_FILE
    power_MWth: float = POWER_MWth
    cycle_length_days: Optional[float] = None
    # irradiation days per cycle; None = the loadout's "cycle_length_days"
    # (Triplett 2012: 23 months breakeven/breeder, 12 months UNF recycle), else 365
    first_cycle_days: Optional[float] = None
    # cycle 0 only (a shorter startup cycle: the all-fresh startup core carries less excess than
    # the bank-out BOC k a full cycle needs, fuel_cycle.loading_check); None = cycle_length_days
    first_steps_days: tuple = (5.0, 25.0) # short leading steps let Xe-135 / Sm-149 saturate
    max_step_days: float = 60.0           # remaining days split into steps no longer than this

    # OpenMC transport statistics: a build_prism_core.RUN_PROFILES name
    profile: str = "standard"

    # Geometry detail; None = the loadout's "pin_level" / "axial_zones" (default off / 1)
    pin_level: Optional[bool] = None
    axial_zones: Optional[int] = None

    # Batch management (blanket zones only apply when the loadout has blankets)
    batch: BatchConfig = field(default_factory=BatchConfig.prism_breeder)

    # NFRC (external feed defaults to reactor-grade Pu)
    nfrc: NFRCConfig = field(default_factory=NFRCConfig)

    # Reload fabrication (RELOAD_MODES); enriched_u_feed is a U_VECTORS key
    reload_mode: str = "tru"
    enriched_u_feed: str = "haleu"
    max_tru_frac: float = 0.35             # TRU/HM ceiling of a fresh driver

    # Loading pattern at each refuelling (fuel_cycle.shuffle.STRATEGIES); drivers only
    shuffle: str = "in_place"
    # flatten: screen candidate patterns (in_place, low_leakage, sorted and scattered flatten) by
    # one search-model transport each, keep the lowest peak driver power among those within
    # shuffle_screen_k_tol_pcm of the most reactive (fuel_cycle/shuffle.py, 2026-12-19)
    shuffle_screen: bool = True
    shuffle_screen_profile: str = "shuffle_screen"
    shuffle_screen_k_tol_pcm: float = 300.0

    # Reload fissile search: each reload's driver TRU fraction is set so the
    # next cycle's BOEC k-eff hits k_target (T1.1); above k_max the run halts (T7.4)
    search_reload: bool = True
    # Fixed-content reloads (campaign 2): every fresh driver at its zone's startup content, no search.  One
    # search-model transport still records the next core's bank-out BOC k; k_target and k_max are not applied.
    fixed_reload: bool = False
    # Fixed-content reloads at another content than the startup core's: {driver type: TRU/HM atom fraction}.
    # The loadout's fuel_params are then the startup content only (a startup core weak enough to shut down).
    reload_tru_frac: Optional[dict] = None
    k_target: float = 1.005
    k_max: float = 1.010
    search_profile: str = "quick"
    search_tol_pcm: float = 100.0
    search_max_iter: int = 8
    # Pin-level runs: "smeared" searches on a homogenised copy of the same core (fast; the
    # pin/smeared k bias is measured each cycle and taken off the target), "same" on the pin model
    search_model: str = "smeared"

    # Rod programme: before every depletion step the control bank (rod_bank: assembly
    # types with an "absorber") is moved to hold k = rod_k_target, searched on the search
    # model at search_profile.  The reload search then targets k_target with the bank out,
    # so k_target is the excess reactivity the bank holds down.  Off: rods stay at the
    # loadout's "insertion" for the whole cycle.
    rod_program: bool = False
    rod_bank: tuple = ("control",)
    rod_k_target: float = 1.0
    rod_tol_pcm: float = 100.0
    rod_slope: float = 0.05               # first-guess dk per unit withdrawal (bank worth)
    rod_max_iter: int = 6
    # Pin/search offset: re-measured at every depletion step (pin model's k at the step start minus the rod
    # search's k at the same position, _step_bias), and before the first search of a run (_measure_start_bias).
    # Off: one value per cycle, the mean of the last 3 cycles' BOC pairs, 0 in cycle 0 (campaign 1).
    step_bias: bool = True

    # End a cycle when the bank-out k, minus 2 sigma, falls to 1 + eoc_margin_pcm (fuel_cycle/cycle_end.py);
    # cycle_length_days is then the longest a cycle may be.  Needs the rod programme.
    end_on_k: bool = False
    # Stop the run (state saved, jobq restart continues) after a cycle, other than cycle 0, shorter than this
    min_cycle_days: Optional[float] = None

    # Reprocess discharged fuel once its decay heat is below cooling_heat_kw per assembly, plus the plant's
    # time for the batch and the turnaround (fuel_cycle/decay_heat.py).  None: a fixed count of cycles.
    cooling_heat_kw: Optional[float] = None
    turnaround_days: float = 45.0
    plant_t_per_year: float = 100.0

    # Stuck-rod shutdown margin (T3.6): at every BOC, k with the whole rod_bank fully
    # inserted except the highest-worth rod, which stays fully withdrawn (one representative
    # per 120-degree symmetry group of the bank's slots; the USS stays at its loadout
    # insertion).  Passes if the shutdown margin -rho(k) - 2 sigma >= stuck_rod_margin_pcm.
    # 1000 pcm (1 %) is an assumed criterion: commercial safety reports use ~1 %, ANL's ABTR
    # reports its own margins; there is no PRISM value in sources/.  Search model + bias.
    # T1.2(b): bank-out k at each EOC (fuel_cycle/eoc_margin.py), reported, never halts the run.
    # gpu_burnup statistics (~30 pcm per transport): the margin judged is only 200 pcm
    eoc_margin_check: bool = True
    eoc_margin_pcm: float = 200.0
    eoc_margin_gpu_profile: str = "gpu_burnup"
    stuck_rod_check: bool = True
    stuck_rod_margin_pcm: float = 1000.0
    # B4C is not depleted, so the check sees fresh absorbers.  The margin is also reported (not
    # judged) with this end-of-life worth loss taken off: assumed 1500 pcm, from the INL VTR study
    # (INL/CON-18-45489: -1050 to -1782 pcm after 1.5e22 (n,alpha)/cc; 19-pin design -1510).  The
    # whole loss comes off the stuck-rod margin (conservative: the stuck rod's own share is out).
    stuck_rod_eol_allowance_pcm: float = 1500.0

    # Warm-started searches: each search transport writes its final fission source, and the
    # next one on the same core (same assemblies in the same slots: rod searches within a
    # cycle, reload-search trials after the first) starts from it with warm_inactive inactive
    # batches instead of the profile's, keeping the profile's active batches.
    search_warm_start: bool = True
    warm_inactive: int = 5

    # Where search transports run: "cpu" (this container, search_profile) or "gpu" (the host's
    # GPU worker gpuq.py on the Intel B60s, gpu_search_profile, OpenMC 0.13 fork).  A GPU
    # transport that can't run (no worker, failure, timeout) falls back to the CPU.
    search_backend: str = "cpu"
    gpu_search_profile: str = "gpu_search"
    gpu_timeout_s: float = 4 * 3600
    gpu_cards: int = 1                  # GPUs per transport (searches and depletion solves)

    # Depletion reaction rates: "direct" (tallied per nuclide/reaction, OpenMC default) or "flux"
    # (multigroup flux per material in flux_groups, collapsed with the pointwise XS on the CPU;
    # flux_direct_nuclides are still tallied directly).  Flux mode is the route to running
    # depletion transports on the GPU fork, which can't afford per-nuclide tallies.
    reaction_rate_mode: str = "direct"
    flux_groups: str = "ECCO-1968"
    flux_direct_nuclides: tuple = ()
    flux_direct_reactions: tuple = ("fission", "(n,gamma)", "(n,2n)")

    # Where depletion transports run: "cpu" (openmc.lib in this container, cfg.profile) or
    # "gpu" (fuel_cycle.gpu_deplete.GPUCoupledOperator: hybrid flux mode, solves on the GPU
    # worker at gpu_deplete_profile, warm-started from the previous solve, CPU fallback).
    depletion_backend: str = "cpu"
    gpu_deplete_profile: str = "gpu_burnup"
    # CPU power_axial companion of each GPU beginning-of-step solve (None: off)
    gpu_axial_profile: Optional[str] = "gpu_axial"
    # Nuclide trimming of GPU depletion transports (fuel_cycle/nuclide_trim.py; None: off; 1e-4
    # benchmarked: 2.3x, +16 +- 13 pcm).  Run dir gets __trim<eps>.
    gpu_trim_eps: Optional[float] = None
    # leave the same nuclides out of the GPU search transports (nuclide_trim.trim_materials)
    gpu_trim_searches: bool = False
    # GPU depletion batches (campaign 2, bench/batch_convergence.py); None = the campaign 1 behaviour:
    # warm_inactive for depletion too, and the profile's active batches in a cycle's first (cold) solve.
    gpu_deplete_warm_inactive: Optional[int] = None
    # gpu_first_active also adds a search-model solve of the same size at the BOC rod position
    # (_bos_reference), so the pin/smeared bias isn't limited by the search's statistics.
    gpu_first_active: Optional[int] = None
    # Every transport gets its own random seed, recorded in seeds.jsonl (fuel_cycle/seeds.py).
    # Base seed; None = from the run directory's name.
    seed: Optional[int] = None
    # Never fall back to the CPU for a transport (gpu_transport.set_strict): wait for a worker,
    # resubmit failed jobs, else stop the run (resume with jobq.py restart).  Physics unchanged,
    # so the run dir name is too.
    gpu_strict: bool = False

    # Convergence (T7.1 / T7.3)
    equilibrium_window: int = 3            # cycles to check for stability
    keff_tolerance_pcm: float = 100.0
    cr_tolerance: float = 0.01
    tru_mass_tolerance: float = 0.01       # relative, in-core TRU at BOC
    reload_scale_tolerance: float = 0.02   # relative

    @property
    def timesteps(self) -> list[float]:
        """Depletion steps (days) covering one standard cycle."""
        return self._steps(self.cycle_length_days)

    def days_for(self, cycle: int) -> float:
        """Irradiation days of `cycle` (first_cycle_days for cycle 0 when set)."""
        if cycle == 0 and self.first_cycle_days:
            return float(self.first_cycle_days)
        return self.cycle_length_days

    def timesteps_for(self, cycle: int) -> list[float]:
        """Depletion steps (days) of `cycle`."""
        return self._steps(self.days_for(cycle))

    def _steps(self, length: float) -> list[float]:
        lead = [d for d in self.first_steps_days]
        rest = length - sum(lead)
        if rest <= 0.0:
            return [length]
        n = math.ceil(rest / self.max_step_days)
        return lead + [rest / n] * n

    @property
    def power_W(self) -> float:
        return self.power_MWth * 1e6


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clone_material(src: openmc.Material, name: str, volume: float) -> openmc.Material:
    """Copy of src under a new name and id, with the per-assembly volume set."""
    m = openmc.Material(name=name)
    for nuc in src.nuclides:
        m.add_nuclide(nuc.name, nuc.percent, nuc.percent_type)
    m.set_density(src.density_units, src.density)
    m.temperature = src.temperature
    m.volume = volume
    m.depletable = True
    return m


def _fresh_material(
    name: str, ref: openmc.Material, hm_vec: dict, volume: float
) -> openmc.Material:
    """
    Fresh assembly with the zone reference's Zr/Na/steel atom densities and the
    same total HM atom density, filled with the fabricated HM vector.  Keeping
    HM atoms fixed makes the fabrication mass ledger exact.
    """
    dens = ref.get_nuclide_atom_densities()   # atom/b-cm
    hm_total = sum(d for n, d in dens.items() if _is_hm(n))
    m = openmc.Material(name=name)
    for nuc, d in dens.items():
        if not _is_hm(nuc):
            m.add_nuclide(nuc, d)
    for nuc, frac in hm_vec.items():
        if frac > 0.0:
            m.add_nuclide(nuc, frac * hm_total)
    m.set_density("sum")
    m.temperature = ref.temperature
    m.volume = volume
    m.depletable = True
    return m


def _norm(vec: dict) -> dict:
    s = sum(vec.values())
    return {n: f / s for n, f in vec.items()}


def _is_hm(nuc: str) -> bool:
    return nuclide_element(nuc) in HEAVY_METAL_ELEMENTS


def _hm_grams(mat: openmc.Material) -> dict:
    """{nuclide: grams} of heavy metal in a material with its volume set."""
    return {n: mat.get_mass(n) for n in mat.get_nuclides() if _is_hm(n)}


def _hm_vec(mat: openmc.Material) -> dict:
    """HM atom fractions of a material."""
    dens = {n: d for n, d in mat.get_nuclide_atom_densities().items() if _is_hm(n)}
    total = sum(dens.values())
    return {n: d / total for n, d in dens.items()}


def _hm_mol(mat: openmc.Material) -> float:
    """Moles of heavy metal in a material with its volume set."""
    dens = mat.get_nuclide_atom_densities()
    return sum(d for n, d in dens.items() if _is_hm(n)) * 1e24 * mat.volume / AVOGADRO


def _sum_comps(comps) -> dict:
    total: dict = {}
    for comp in comps:
        for n, g in comp.items():
            total[n] = total.get(n, 0.0) + g
    return total


def _tru_g(comp: dict) -> float:
    return sum(g for n, g in comp.items() if nuclide_element(n) in TRU_ELEMENTS)


def _fissile_g(comp: dict) -> float:
    return sum(comp.get(n, 0.0) for n in FISSILE_NUCLIDES)


def _read_keff(results: openmc.deplete.Results) -> tuple[float, float, float, float]:
    """Return (boec_keff, boec_unc, eoec_keff, eoec_unc) from depletion results."""
    _, eigenvalues = results.get_keff(time_units="d")
    boec_k, boec_u = float(eigenvalues[0, 0]),  float(eigenvalues[0, 1])
    eoec_k, eoec_u = float(eigenvalues[-1, 0]), float(eigenvalues[-1, 1])
    return boec_k, boec_u, eoec_k, eoec_u


def _compute_cr(cycle_dir: str, timesteps: list[float]) -> Optional[float]:
    """
    Cycle conversion ratio from the cr_fissile_production / cr_fissile_destruction
    tallies, time-weighted over the beginning-of-step transport solves
    (openmc_simulation_n{i}.h5, i = 0 .. n_steps-1).

    Returns None if any statepoint or tally is missing.
    """
    prod = dest = 0.0
    for i, dt in enumerate(timesteps):
        sp_path = os.path.join(cycle_dir, f"openmc_simulation_n{i}.h5")
        if not os.path.exists(sp_path):
            return None
        try:
            with openmc.StatePoint(sp_path) as sp:
                prod += dt * float(sp.get_tally(name="cr_fissile_production").mean.sum())
                dest += dt * float(sp.get_tally(name="cr_fissile_destruction").mean.sum())
        except (KeyError, LookupError):
            return None
    return prod / dest if dest > 0.0 else None


class _FreshRestartCECM(openmc.deplete.CECMIntegrator):
    """
    CECM that starts a continued run with a new transport solve instead of reusing
    the saved reaction rates: the rod programme moves the bank between steps, so the
    saved rates (old position) are stale.  The solve overwrites the restart point's
    entry in depletion_results.h5 (k-eff at the new rod position).
    """

    def _get_bos_data_from_restart(self, source_rate, bos_conc):
        return self._get_bos_data_from_operator(0, source_rate, bos_conc)


MATERIAL_ID_BASE = 1_000_000


def _pin_material_ids(per_asm_mats: dict, cycle_dir: str, others=()) -> None:
    """
    Give the depletable materials ids that survive a restart.  OpenMC matches a
    continued depletion to its results by material id, and auto ids depend on how
    many materials the process made before (a resumed process makes fewer, so ids
    shift: the KeyError of jobq #11).  Reuse the ids in this cycle's materials.xml
    when it names every material (runs started before this fix), else number the
    names in sorted order from MATERIAL_ID_BASE.  Any of `others` (the structural
    materials in the same model) holding one of those ids is renumbered.
    """
    mats = [m for zones in per_asm_mats.values() for m in zones]
    saved = {}
    xml = os.path.join(cycle_dir, "materials.xml")
    if os.path.exists(xml):
        import xml.etree.ElementTree as ET
        saved = {e.get("name"): int(e.get("id")) for e in ET.parse(xml).getroot().iter("material")}
    use_saved = all(m.name in saved for m in mats)
    order = {n: i for i, n in enumerate(sorted(m.name for m in mats))}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", openmc.IDWarning)
        for m in mats:
            m.id = saved[m.name] if use_saved else MATERIAL_ID_BASE + order[m.name]
        taken = {m.id for m in mats}
        for m in others:
            if m.id in taken:
                m.id = None   # next free id


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

class CycleRunner:
    """
    Manages a multi-cycle PRISM fuel cycle simulation.

    Usage:
        runner = CycleRunner(
            loadout_path="core_loadouts/prism_breakeven.json",
            run_dir="runs/prism_breakeven__cycles",
        )
        runner.run(n_cycles=20)
    """

    STATE_FILE = "cycle_state.json"

    def __init__(
        self,
        loadout_path: str,
        run_dir: str,
        config: Optional[CycleRunnerConfig] = None,
    ):
        self.loadout_path = loadout_path
        self.run_dir = Path(run_dir)
        self.cfg = config or CycleRunnerConfig()
        self.batch_mgr = BatchManager(self.cfg.batch)
        if self.cfg.gpu_strict:
            from fuel_cycle.gpu_transport import set_strict
            set_strict(True)

        # Loaded lazily in run()
        self._positions: list[AssemblyPosition] = []
        self._asm_types: dict = {}
        self._base_mats_dict: dict = {}
        self._asm_vol: dict = {}         # assembly type -> fuel volume per assembly (cm3)
        self._pin_lattices: Optional[dict] = None   # assembly type -> PinLattice (pin-level)
        self._warm_key: Optional[tuple] = None   # core of run_dir/search_source.h5 (warm starts)
        self._dropped: Optional[tuple] = None    # ((file, mtime), {material name: nuclides}) for _trim_search
        self._last_search_warm = False
        self._last_search_backend = "cpu"
        self._ref_mats: dict = {}        # assembly type -> zone-default material (volume set)
        self._eoc_cache: dict = {}       # cycle -> {material name: EOC openmc.Material}
        self._driver_types: frozenset = frozenset()
        self._blanket_types: frozenset = frozenset()
        self._timing: dict = {}          # this cycle's wall-clock record -> cycle_NNN/timing.json
        self._seeds: Optional[SeedLog] = None
        self._search_kind = "search"     # what _search_keff is searching for ("rod", "reload")
        self._start_bias: Optional[tuple] = None   # (offset, sigma) measured before any pair exists
        self._stuck_slot: Optional[tuple] = None   # (q, r) of a bank rod held out (_stuck_rod_check)

    # ------------------------------------------------------------------ public

    def run(self, n_cycles: int, stop_at_equilibrium: bool = True) -> CycleState:
        """
        Run up to n_cycles irradiation cycles, saving state after each.

        If stop_at_equilibrium is True, stops early when the batch manager
        reports that the equilibrium criteria are satisfied.

        Returns the final CycleState.
        """
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._load_loadout()
        self._check_model_detail()
        self._check_rod_program()
        self._check_campaign2()

        state = self._load_or_initialize_state()
        self._write_run_config(state, n_cycles)

        for _ in range(n_cycles):
            cycle = state.current_cycle
            print(f"\n{'='*60}")
            print(f"  Cycle {cycle:03d}  ({'up to ' if self.cfg.end_on_k else ''}{self.cfg.days_for(cycle):.0f} d  "
                  f"@ {self.cfg.power_MWth} MWth)")
            print(f"{'='*60}")

            record = self._run_one_cycle(state, cycle)
            state.cycle_records.append(record)
            state.current_cycle += 1
            state.to_json(self._state_path)

            print(f"  BOC k-eff = {record.boec_keff:.5f} ± {record.boec_keff_unc:.5f}")
            print(f"  EOC k-eff = {record.eoec_keff:.5f} ± {record.eoec_keff_unc:.5f}")
            print(f"  TRU in-core (BOC) = {record.tru_mass_kg:.1f} kg   "
                  f"MA/TRU = {record.ma_tru_frac:.4f}")
            print(f"  Fissile BOC -> EOC = {record.fissile_boc_kg:.1f} -> "
                  f"{record.fissile_eoc_kg:.1f} kg")
            if record.conversion_ratio is not None:
                print(f"  CR = {record.conversion_ratio:.3f}")
            if record.predicted_boec_keff is not None:
                print(f"  Reload scale {record.reload_scale:.4f} -> next BOEC k "
                      f"{record.predicted_boec_keff:.5f} (search)")
            print(f"  Reload: {record.fresh_tru_kg:.1f} kg TRU "
                  f"({record.external_tru_kg:.1f} kg external), "
                  f"TRU stock left {record.tru_stock_kg:.1f} kg")

            floor = self.cfg.min_cycle_days
            if floor and cycle > 0 and record.cycle_days < floor - 1e-6:
                raise RuntimeError(
                    f"held: cycle {cycle} lasted {record.cycle_days:.0f} d, below min_cycle_days = {floor:.0f}. "
                    f"State is saved; restarting the run accepts this and goes on with cycle {cycle + 1}")

            if stop_at_equilibrium and self.batch_mgr.is_at_equilibrium(
                state,
                window=self.cfg.equilibrium_window,
                keff_tolerance_pcm=self.cfg.keff_tolerance_pcm,
                cr_tolerance=self.cfg.cr_tolerance,
                tru_mass_tolerance=self.cfg.tru_mass_tolerance,
                reload_scale_tolerance=self.cfg.reload_scale_tolerance,
            ):
                print(f"\n  Equilibrium reached after cycle {cycle}.")
                break

        return state

    # --------------------------------------------------------------- private

    @contextmanager
    def _timed(self, phase: str):
        """Add the wall time of the block to this cycle's timing record under `phase`."""
        t0 = time.time()
        try:
            yield
        finally:
            d = self._timing.setdefault("phases", {}).setdefault(phase, {"seconds": 0.0, "count": 0})
            d["seconds"] = round(d["seconds"] + time.time() - t0, 1)
            d["count"] += 1

    def _start_timing(self, cycle: int, cycle_dir: str) -> None:
        cfg = self.cfg
        self._timing = {
            "cycle": cycle, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "t0": time.time(), "host": socket.gethostname(),
            "numa_node": os.environ.get("NUMA_NODE"), "omp_threads": os.environ.get("OMP_NUM_THREADS"),
            "profile": cfg.profile, "depletion_backend": cfg.depletion_backend,
            "gpu_deplete_profile": cfg.gpu_deplete_profile if cfg.depletion_backend == "gpu" else None,
            "search_backend": cfg.search_backend,
            "search_profile": cfg.gpu_search_profile if cfg.search_backend == "gpu" else cfg.search_profile,
            "pin_level": bool(self._pin_lattices), "axial_zones": self._n_zones,
            "rod_program": bool(cfg.rod_program), "n_steps": len(cfg.timesteps_for(cycle)),
            "cycle_days": cfg.days_for(cycle),
            "resumed": os.path.exists(os.path.join(cycle_dir, "depletion_results.h5")),
            "phases": {}, "steps": [], "searches": [],
        }

    def _write_timing(self, cycle_dir: str) -> None:
        t = dict(self._timing)
        t["wall_s"] = round(time.time() - t.pop("t0"), 1)
        t["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(os.path.join(cycle_dir, "timing.json"), "w") as f:
            json.dump(t, f, indent=1)

    def _write_run_config(self, state: CycleState, n_cycles: int) -> None:
        """Record this launch's settings (read by status_dashboard.py)."""
        import sys
        from datetime import datetime, timezone
        cfg = self.cfg
        doc = {
            "loadout": self.loadout_path,
            "argv": sys.argv[1:],
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "start_cycle": state.current_cycle,
            "target_cycles": state.current_cycle + n_cycles,
            "cycle_length_days": cfg.cycle_length_days,
            "timesteps_days": cfg.timesteps,
            "first_cycle_days": cfg.first_cycle_days,
            "eoc_margin_check": bool(cfg.eoc_margin_check),
            "eoc_margin_pcm": cfg.eoc_margin_pcm,
            "stuck_rod_check": bool(cfg.stuck_rod_check),
            "stuck_rod_margin_pcm": cfg.stuck_rod_margin_pcm,
            "stuck_rod_eol_allowance_pcm": cfg.stuck_rod_eol_allowance_pcm,
            "first_cycle_timesteps_days": cfg.timesteps_for(0) if cfg.first_cycle_days else None,
            "profile": cfg.profile,
            "search_profile": cfg.search_profile,
            "search_warm_start": cfg.search_warm_start,
            "warm_inactive": cfg.warm_inactive,
            "search_backend": cfg.search_backend,
            "gpu_search_profile": cfg.gpu_search_profile,
            "gpu_cards": cfg.gpu_cards,
            "reaction_rate_mode": cfg.reaction_rate_mode,
            "flux_groups": cfg.flux_groups if cfg.reaction_rate_mode == "flux" else None,
            "flux_direct_nuclides": list(cfg.flux_direct_nuclides),
            "flux_direct_reactions": list(cfg.flux_direct_reactions) if cfg.flux_direct_nuclides else [],
            "depletion_backend": cfg.depletion_backend,
            "gpu_deplete_profile": cfg.gpu_deplete_profile if cfg.depletion_backend == "gpu" else None,
            "gpu_axial_profile": cfg.gpu_axial_profile if cfg.depletion_backend == "gpu" else None,
            "gpu_trim_eps": cfg.gpu_trim_eps if cfg.depletion_backend == "gpu" else None,
            "gpu_trim_searches": cfg.gpu_trim_searches,
            "gpu_deplete_warm_inactive": cfg.gpu_deplete_warm_inactive,
            "gpu_first_active": cfg.gpu_first_active,
            "seed_base": self.seeds.base,          # None: run from before seeds.jsonl, OpenMC default seed
            "gpu_strict": cfg.gpu_strict,
            "search_model": "smeared" if self._smeared_search else "same",
            "k_target": cfg.k_target,
            "k_max": cfg.k_max,
            "reload_mode": cfg.reload_mode,
            "fixed_reload": bool(cfg.fixed_reload),
            "reload_tru_frac": cfg.reload_tru_frac,
            "step_bias": bool(cfg.step_bias and self._smeared_search),
            "end_on_k": bool(cfg.end_on_k),
            "min_cycle_days": cfg.min_cycle_days,
            "cooling": ({"heat_kw": cfg.cooling_heat_kw, "turnaround_days": cfg.turnaround_days,
                         "plant_t_per_year": cfg.plant_t_per_year} if cfg.cooling_heat_kw else None),
            "driver_cycles": {t: cfg.batch.for_type(t).max_cycles_in_core for t in sorted(self._driver_types)},
            "shuffle": cfg.shuffle,
            "shuffle_screen": cfg.shuffle_screen if cfg.shuffle == "flatten" else None,
            "shuffle_screen_profile": cfg.shuffle_screen_profile if cfg.shuffle == "flatten" else None,
            "shuffle_screen_k_tol_pcm": cfg.shuffle_screen_k_tol_pcm if cfg.shuffle == "flatten" else None,
            "rod_program": ({"bank": list(cfg.rod_bank), "k_target": cfg.rod_k_target}
                            if cfg.rod_program else None),
            "external_feed": cfg.nfrc.external_feed,
            "pin_level": bool(cfg.pin_level),
            "axial_zones": self._n_zones,
        }
        (self.run_dir / "run_config.json").write_text(json.dumps(doc, indent=2))

    def _load_loadout(self) -> None:
        self._positions, self._asm_types = load_core(self.loadout_path)
        if self.cfg.cycle_length_days is None:
            with open(self.loadout_path) as f:
                self.cfg.cycle_length_days = float(json.load(f).get("cycle_length_days", 365.0))
        if self.cfg.pin_level is None:
            self.cfg.pin_level = load_pin_level(self.loadout_path)
        self._axial = load_axial(self.loadout_path)
        if self.cfg.axial_zones is None:
            self.cfg.axial_zones = self._axial.axial_zones
        self._axial = replace(self._axial, axial_zones=self.cfg.axial_zones)
        _, self._base_mats_dict = make_materials_from_loadout(
            self._asm_types, pin_level=self.cfg.pin_level)
        ag = AssemblyGeom()
        f2f = ag.duct_inner_flat_to_flat_cm
        interior_vol = (math.sqrt(3) / 2.0) * f2f ** 2 * self._axial.active_height_cm
        self._pin_lattices = {} if self.cfg.pin_level else None

        drivers, blankets = set(), set()
        for type_name, at in self._asm_types.items():
            universe = at.get("universe", "")
            mat_key = DRIVER_UNIVERSES.get(universe) or BLANKET_UNIVERSES.get(universe)
            if mat_key is None:
                continue
            (drivers if universe in DRIVER_UNIVERSES else blankets).add(type_name)
            if self.cfg.pin_level:
                pl = pin_lattice_for(at.get("fuel_params"))
                self._pin_lattices[type_name] = pl
                self._asm_vol[type_name] = pl.fuel_area_cm2 * self._axial.active_height_cm
                print(f"  {type_name}: {pl.describe()}")
            else:
                self._asm_vol[type_name] = interior_vol
            ref = self._base_mats_dict[mat_key]
            self._ref_mats[type_name] = _clone_material(
                ref, f"_ref_{type_name}", self._asm_vol[type_name]
            )
        self._driver_types = frozenset(drivers)
        self._slot_qr = {p.material_id: (p.q, p.r) for p in self._positions
                         if p.type in drivers | blankets}
        self._blanket_types = frozenset(blankets)

    @property
    def _n_zones(self) -> int:
        return self._axial.axial_zones

    def _zone_names(self, mid: str) -> list[str]:
        """Material names of an assembly, bottom zone first."""
        n = self._n_zones
        return [mid] if n == 1 else [f"{mid}_z{k}" for k in range(n)]

    def _zone_vol(self, asm_type: str) -> float:
        return self._asm_vol[asm_type] / self._n_zones

    def _asm_hm_g(self, mats: dict, mid: str) -> dict:
        """{nuclide: grams} of heavy metal in an assembly, summed over its zones."""
        return _sum_comps(_hm_grams(mats[n]) for n in self._zone_names(mid))

    def _check_model_detail(self) -> None:
        """A run directory keeps one geometry; refuse to resume it with another."""
        detail = {"pin_level": bool(self.cfg.pin_level), "axial_zones": self._n_zones}
        path = self.run_dir / "model_detail.json"
        if path.exists():
            saved = json.loads(path.read_text())
        elif (self.run_dir / self.STATE_FILE).exists():
            saved = {"pin_level": False, "axial_zones": 1}   # runs made before the option
        else:
            path.write_text(json.dumps(detail, indent=2))
            return
        if saved != detail:
            raise RuntimeError(f"{self.run_dir} was run with {saved}; this run asks for "
                               f"{detail}.  Use another --run-dir.")

    @property
    def _fuel_types(self) -> frozenset:
        return self._driver_types | self._blanket_types

    @property
    def _state_path(self) -> str:
        return str(self.run_dir / self.STATE_FILE)

    def _cycle_dir(self, cycle: int) -> str:
        d = self.run_dir / f"cycle_{cycle:03d}"
        d.mkdir(exist_ok=True)
        return str(d)

    def _load_or_initialize_state(self) -> CycleState:
        if os.path.exists(self._state_path):
            state = CycleState.from_json(self._state_path)
            print(f"  Resuming from cycle {state.current_cycle} "
                  f"(loaded {self._state_path})")
        else:
            state = CycleState.initialize(
                self._positions,
                loadout_name=Path(self.loadout_path).stem,
                fuel_types=self._fuel_types,
            )
            # ages dealt per 3-fold symmetry group, so whole groups discharge together
            symmetric_stagger(state.in_core, self._slot_qr,
                              lambda t: self.cfg.batch.for_type(t).max_cycles_in_core,
                              family=lambda t: "driver" if t in self._driver_types else "other")
            print(f"  Initialising fresh cycle state for '{state.loadout_name}' "
                  f"({len(state.in_core)} assemblies)")
        return state

    def _export(self, cycle_dir: str, results, index: int) -> dict:
        """{material name: openmc.Material} at depletion step `index`."""
        # Re-reading materials.xml reuses ids already taken in this process;
        # the copies are only read from, so the duplicate-id warnings are noise.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", openmc.IDWarning)
            mats = results.export_to_materials(
                index, path=os.path.join(cycle_dir, "materials.xml")
            )
        out = {}
        for m in mats:
            if m.depletable:
                match = MATERIAL_RE.match(m.name)
                if match is None or match["type"] not in self._asm_vol:
                    raise RuntimeError(f"{cycle_dir}: unexpected depletable material {m.name!r}")
                m.volume = self._zone_vol(match["type"])
                out[m.name] = m
        return out

    def _eoc(self, cycle: int) -> dict:
        """EOC materials of a completed cycle, cached."""
        if cycle not in self._eoc_cache:
            cdir = self._cycle_dir(cycle)
            dep_file = os.path.join(cdir, "depletion_results.h5")
            if not os.path.exists(dep_file):
                raise FileNotFoundError(
                    f"Missing depletion results for cycle {cycle}: {dep_file}"
                )
            self._eoc_cache = {cycle: self._export(cdir, openmc.deplete.Results(dep_file), -1)}
        return self._eoc_cache[cycle]

    def _build_per_assembly_mats(self, in_core: dict, cycle: int) -> dict:
        """
        {material_id: [openmc.Material per axial zone]} for every assembly in
        core this cycle:
          - cycle-0 assemblies: copy of the zone-default material
          - assemblies fabricated for this cycle: built from fresh_hm_vec
          - everything else: EOC composition from the previous cycle,
            fission products included
        """
        per_asm: dict = {}
        for mid, entry in in_core.items():
            ref = self._ref_mats[entry.assembly_type]
            vol = self._zone_vol(entry.assembly_type)
            zones = []
            for name in self._zone_names(mid):
                if entry.cycle_loaded == cycle and entry.fresh_hm_vec:
                    zones.append(_fresh_material(name, ref, entry.fresh_hm_vec, vol))
                elif cycle == 0:
                    zones.append(_clone_material(ref, name, vol))
                else:
                    zones.append(_clone_material(self._eoc(cycle - 1)[name], name, vol))
            per_asm[mid] = zones
        return per_asm

    def _positions_for(self, in_core: dict) -> list[AssemblyPosition]:
        """Lattice positions with each fuel slot renamed to the assembly occupying it."""
        slot_to_asm = {e.position_id: mid for mid, e in in_core.items()}
        out = []
        for p in self._positions:
            if p.type in self._fuel_types:
                if p.material_id not in slot_to_asm:
                    raise RuntimeError(f"Fuel slot {p.material_id} is empty")
                p = replace(p, material_id=slot_to_asm[p.material_id])
            elif self._stuck_slot is not None and (p.q, p.r) == self._stuck_slot:
                p = replace(p, universe=absorber_universe(f"{p.type}_stuck"))   # its own rod spec
            out.append(p)
        return out

    def _rate_kwargs(self) -> dict:
        """CoupledOperator arguments for cfg.reaction_rate_mode."""
        cfg = self.cfg
        if cfg.reaction_rate_mode == "direct":
            return {}
        from openmc.mgxs import GROUP_STRUCTURES
        opts = {"energies": list(GROUP_STRUCTURES[cfg.flux_groups])}
        if cfg.flux_direct_nuclides:
            # FluxCollapseHelper tallies `reactions` for `nuclides`; nuclides alone tallies nothing
            opts["nuclides"] = list(cfg.flux_direct_nuclides)
            opts["reactions"] = list(cfg.flux_direct_reactions)
        return {"reaction_rate_mode": "flux", "reaction_rate_opts": opts}

    def _operator(self, model: openmc.Model, cycle_dir: str, prev_results):
        """The depletion operator for cfg.depletion_backend.  Call before chdir(cycle_dir)."""
        cfg = self.cfg
        if cfg.depletion_backend != "gpu":
            from fuel_cycle.seeds import SeededCoupledOperator
            return lambda: SeededCoupledOperator(self._draw_seed, model, cfg.chain_file, prev_results=prev_results,
                                                          **self._rate_kwargs())
        from openmc.mgxs import GROUP_STRUCTURES
        from fuel_cycle.gpu_deplete import GPUCoupledOperator
        work = Path(cycle_dir).resolve() / "gpu_deplete"
        work.mkdir(parents=True, exist_ok=True)
        os.chmod(work, 0o777)
        prof = RUN_PROFILES[cfg.gpu_deplete_profile]
        kw = dict(gpu_settings={k: prof[k] for k in ("particles", "batches", "inactive")},
                  spool=self.run_dir.resolve() / "gpu_spool", workdir=work, source_path=work / "source.h5",
                  warm_inactive=(cfg.warm_inactive if cfg.gpu_deplete_warm_inactive is None
                                 else cfg.gpu_deplete_warm_inactive),
                  first_active=cfg.gpu_first_active, energies=GROUP_STRUCTURES[cfg.flux_groups],
                  direct_nuclides=cfg.flux_direct_nuclides, direct_reactions=cfg.flux_direct_reactions,
                  timeout_s=cfg.gpu_timeout_s, label=self.run_dir.name, cards=cfg.gpu_cards,
                  trim_eps=cfg.gpu_trim_eps,
                  trim_dump=work / DROPPED_FILE if cfg.gpu_trim_searches else None,
                  axial_settings=({k: RUN_PROFILES[cfg.gpu_axial_profile][k]
                                   for k in ("particles", "batches", "inactive")}
                                  if cfg.gpu_axial_profile else None))
        return lambda: GPUCoupledOperator(model, cfg.chain_file, prev_results=prev_results,
                                          draw_seed=self._draw_seed, **kw)

    def _deplete(self, model: openmc.Model, cycle_dir: str, cycle: int) -> str:
        """Run (or resume) this cycle's depletion; return the results path."""
        timesteps = self.cfg.timesteps_for(cycle)
        dep_h5 = os.path.join(cycle_dir, "depletion_results.h5")
        prev_results = None
        remaining = timesteps
        if os.path.exists(dep_h5):
            prev_results = openmc.deplete.Results(dep_h5)
            done = len(prev_results) - 1   # len includes the initial state
            if done >= len(timesteps):
                print(f"  Depletion already complete ({done} steps); reusing results")
                return dep_h5
            remaining = timesteps[done:]
            print(f"  Resuming depletion at step {done}/{len(timesteps)}")

        make_operator = self._operator(model, cycle_dir, prev_results)
        orig_dir = os.getcwd()
        os.chdir(cycle_dir)
        t_dep = time.time()
        try:
            operator = make_operator()
            t_init = time.time() - t_dep
            integrator = openmc.deplete.CECMIntegrator(
                operator,
                timesteps=remaining,
                power=self.cfg.power_W,
                timestep_units="d",
            )
            integrator.integrate()
        finally:
            os.chdir(orig_dir)
        self._depletion_detail(operator, t_init, time.time() - t_dep)
        return dep_h5

    def _depletion_detail(self, operator, t_init: float, total_s: float) -> dict:
        """
        Where a depletion run's wall time went, from the GPU operator's sub-phase timers
        (GPUCoupledOperator.timing_summary): operator_init (building the operator), its phases
        (export, gpu_prepare/queue/container/transport/convert, inject, rate_collapse,
        bos_write, axial_*), and cram_and_other = the rest (CRAM, results I/O, integrator).
        Added up per cycle in timing.json["depletion_detail"]; returns {"depletion_detail": ...}
        for the step record (empty for the CPU operator).
        """
        if operator is None or not hasattr(operator, "timing_summary"):
            return {}
        summ = operator.timing_summary()
        det = {"operator_init": round(t_init, 1), **summ["phases"]}
        det["cram_and_other"] = round(max(total_s - sum(det.values()), 0.0), 1)
        agg = self._timing.setdefault("depletion_detail", {})
        for k, v in det.items():
            agg[k] = round(agg.get(k, 0.0) + v, 1)
        self._timing.setdefault("depletion_solves", []).extend(summ["solves"])
        return {"depletion_detail": det}

    def _model(self, in_core: dict, mats: dict, profile: str, rods: dict,
               smeared: bool = False, warm_source: Optional[Path] = None,
               seed_kind: Optional[str] = None) -> openmc.Model:
        """The core with `mats` ({assembly: [zone materials]}) and absorbers at `rods`.
        warm_source: a fission-source file to start from (warm_settings).  seed_kind: draw a
        new random seed recorded under this name (None for depletion, whose operator draws one per solve)."""
        model = build_model_per_assembly(
            positions=self._positions_for(in_core),
            per_asm_fuel_mats=mats,
            base_mats_dict=self._base_mats_dict,
            settings_override=warm_settings(RUN_PROFILES[profile], warm_source, self.cfg.warm_inactive),
            axial=self._axial,
            pin_lattices=None if smeared else self._pin_lattices,
            rods=rods,
        )
        if seed_kind is not None:
            model.settings.seed = self._draw_seed(seed_kind)
        return model

    @property
    def seeds(self) -> SeedLog:
        if self._seeds is None:
            self._seeds = SeedLog(self.run_dir, self.cfg.seed)
        return self._seeds

    def _draw_seed(self, kind: str) -> Optional[int]:
        return self.seeds.draw(kind, (self._timing or {}).get("cycle"))

    # ------------------------------------------------------------ search transport

    @staticmethod
    def _core_key(in_core: dict) -> tuple:
        """Identity of a core for warm starts: which assembly sits in which slot."""
        return tuple(sorted((e.position_id, mid) for mid, e in in_core.items()))

    def _search_keff(self, in_core: dict, mats: dict, rods: dict, workdir: Path) -> tuple[float, float, bool]:
        """
        One search transport on the search model: k, 1σ, and whether it was warm-started.
        Starts from the last search's fission source when that was the same core
        (search_warm_start), and keeps this run's final source for the next one.  Runs on
        the GPU worker with search_backend "gpu", falling back to this container.
        """
        t0 = time.time()
        try:
            return self._search_keff_inner(in_core, mats, rods, workdir)
        finally:
            if self._timing:
                self._timing["searches"].append({
                    "kind": self._search_kind, "backend": self._last_search_backend,
                    "warm": bool(self._last_search_warm), "seconds": round(time.time() - t0, 1)})

    def _search_keff_inner(self, in_core: dict, mats: dict, rods: dict,
                           workdir: Path) -> tuple[float, float, bool]:
        cfg = self.cfg
        workdir.mkdir(parents=True, exist_ok=True)
        key = self._core_key(in_core)
        warm = self.run_dir / "search_source.h5"
        use = cfg.search_warm_start and self._warm_key == key and warm.exists()
        source = warm.resolve() if use else None

        if cfg.search_backend == "gpu":
            from fuel_cycle.gpu_transport import GPUUnavailable, submit
            model = self._model(in_core, self._trim_search(mats), cfg.gpu_search_profile, rods,
                                smeared=self._smeared_search, warm_source=source, seed_kind=self._search_kind)
            xml = workdir / "xml"
            model.export_to_xml(directory=str(xml))
            new_src = workdir / "source_gpu.h5"
            try:
                res = submit(xml, self.run_dir / "gpu_spool", source=source,
                             source_out=new_src if cfg.search_warm_start else None,
                             timeout_s=cfg.gpu_timeout_s, label=f"{self.run_dir.name}",
                             cards=cfg.gpu_cards)
                self._keep_warm(new_src if res["source"] else None, key)
                self._last_search_warm, self._last_search_backend = use, f"gpu:{res['card']}"
                return float(res["k"]), float(res["k_sd"]), use
            except GPUUnavailable as e:
                print(f"  WARNING: GPU search transport unavailable ({e}); running it on the CPU")

        model = self._model(in_core, mats, cfg.search_profile, rods, smeared=self._smeared_search,
                            warm_source=source, seed_kind=self._search_kind)
        if cfg.search_warm_start:
            model.settings.sourcepoint = {"batches": [model.settings.batches], "separate": True,
                                          "write": True, "overwrite": True}
        with openmc.StatePoint(model.run(cwd=str(workdir))) as sp:
            k = sp.keff
        src = workdir / "source.h5"
        if not src.exists():
            src = workdir / f"source.{model.settings.batches}.h5"
        self._keep_warm(src if cfg.search_warm_start and src.exists() else None, key)
        self._last_search_warm, self._last_search_backend = use, "cpu"
        return k.n, k.s, use

    def _trim_search(self, mats: dict) -> dict:
        """gpu_trim_searches: the search materials without the nuclides the depletion operator's
        last solve dropped; unchanged when off or before the first trimmed solve."""
        if not self.cfg.gpu_trim_searches:
            return mats
        path = latest_dropped(self.run_dir)
        if path is None:
            return mats
        key = (path, path.stat().st_mtime_ns)
        if self._dropped is None or self._dropped[0] != key:
            self._dropped = (key, json.loads(path.read_text()))
        shared = [self._base_mats_dict[k] for k in ("ht9", "sodium")]
        return trim_materials(mats, self._dropped[1], {n for m in shared for n in m.get_nuclides()})

    def _keep_warm(self, src: Optional[Path], key: tuple) -> None:
        """Make src the warm-start source for core `key` (None: no warm source)."""
        if src is None:
            self._warm_key = None
            return
        shutil.copyfile(src, self.run_dir / "search_source.h5")
        self._warm_key = key

    # ------------------------------------------------------------ rod programme

    @property
    def _bank_types(self) -> list[str]:
        """Assembly types moved by the rod programme (those of rod_bank with an absorber)."""
        return [t for t in self.cfg.rod_bank if "absorber" in self._asm_types.get(t, {})]

    def _rods(self, bank_insertion: Optional[float] = None) -> dict:
        """Absorbers at the loadout's insertions, the bank at bank_insertion if given."""
        rods = rods_from_types(self._asm_types)
        if bank_insertion is not None:
            for t in self._bank_types:
                u = absorber_universe(t)
                rods[u] = replace(rods[u], insertion=bank_insertion)
        return rods

    def _check_rod_program(self) -> None:
        if not self.cfg.rod_program:
            return
        if not self._bank_types:
            raise ValueError(
                f"rod programme: none of the bank types {list(self.cfg.rod_bank)} is an "
                f"assembly type with an \"absorber\" in {self.loadout_path} (pinned, movable "
                f"absorbers, geometry/absorbers.py); the u_control / u_control_withdrawn "
                f"universes cannot move")
        print(f"  rod programme: bank {self._bank_types} holds k = {self.cfg.rod_k_target} "
              f"(reload search targets {self.cfg.k_target} with the bank out)")

    def _check_campaign2(self) -> None:
        """Settings that can't work together."""
        cfg = self.cfg
        if cfg.end_on_k and not cfg.rod_program:
            raise ValueError("end_on_k needs the rod programme (it extrapolates bank-out k)")
        if cfg.cooling_heat_kw and cfg.reload_mode == "haleu_once_through":
            raise ValueError("cooling_heat_kw: nothing is reprocessed in reload mode haleu_once_through")
        if cfg.reload_tru_frac is not None:
            if not cfg.fixed_reload or cfg.reload_mode != "tru":
                raise ValueError("reload_tru_frac needs fixed_reload and reload mode tru")
            if set(cfg.reload_tru_frac) != set(self._driver_types):
                raise ValueError(f"reload_tru_frac must name every driver type {sorted(self._driver_types)}")
            if not all(0.0 < f <= cfg.max_tru_frac for f in cfg.reload_tru_frac.values()):
                raise ValueError(f"reload_tru_frac {cfg.reload_tru_frac} outside (0, {cfg.max_tru_frac}]")

    def _search_mats(self, in_core: dict, mats: dict) -> dict:
        """`mats` as the search model needs them: smeared for pin-level runs, else unchanged."""
        if not self._smeared_search:
            return mats
        return Smearer(self._base_mats_dict).smear(
            mats, {a: self._pin_lattices[in_core[a].assembly_type] for a in mats})

    def _precise_keff(self, in_core: dict, mats: dict, rods: dict, workdir: Path, kind: str) -> tuple:
        """(k, sigma) of the search model at the EOC check's statistics (eoc_margin_gpu_profile)."""
        cfg = self.cfg
        saved = cfg.gpu_search_profile, self._search_kind
        cfg.gpu_search_profile, self._search_kind = cfg.eoc_margin_gpu_profile, kind
        try:
            k, s, _ = self._search_keff(in_core, mats, rods, workdir)
        finally:
            cfg.gpu_search_profile, self._search_kind = saved
        shutil.rmtree(workdir, ignore_errors=True)
        return k, s

    def _measure_start_bias(self, state: CycleState, mats: dict, cycle_dir: str) -> None:
        """
        The pin/search offset before any depletion step has given one (a run's first cycle): one
        transport of each model with the bank at the first rod search's starting point.  Kept in
        cycle_NNN/start_bias.json, so a resumed run uses the same value.
        """
        if not (self._smeared_search and self.cfg.step_bias and self._bank_types) or self._bias_pairs(state):
            return
        path = Path(cycle_dir) / "start_bias.json"
        if path.exists():
            d = json.loads(path.read_text())
        else:
            x = self._last_bank_insertion(state)
            self._warm_key = None                      # neither model starts from the other's source
            self.cfg.search_model = "same"
            try:
                kp, sp = self._precise_keff(state.in_core, mats, self._rods(x), Path(cycle_dir) / "bias_pin", "bias_pin")
            finally:
                self.cfg.search_model = "smeared"
            self._warm_key = None
            ks, ss = self._precise_keff(state.in_core, self._search_mats(state.in_core, mats), self._rods(x),
                                        Path(cycle_dir) / "bias_search", "bias_search")
            d = {"insertion": x, "k_pin": kp, "k_pin_sd": sp, "k_search": ks, "k_search_sd": ss,
                 "bias": kp - ks, "bias_sd": math.hypot(sp, ss)}
            path.write_text(json.dumps(d, indent=1))
        self._start_bias = (d["bias"], d["bias_sd"])
        print(f"  pin/search offset before the first step: {d['bias'] * 1e5:+.0f} ± {d['bias_sd'] * 1e5:.0f} pcm")

    def _step_bias(self, state: CycleState, log: list) -> tuple[float, float]:
        """
        (offset, sigma) to use at the next step: this cycle's last 3 steps' pin k minus search k at the same
        bank position, weighted by their statistics.  Before the first step, _search_bias.
        """
        if not self._smeared_search:
            return 0.0, 0.0
        pairs = [(e["k"] - e.get("k_reference", e["k_search"]),
                  max(math.hypot(e["k_unc"], e.get("k_reference_unc", e["k_search_unc"])), 1e-6))
                 for e in log[-3:]] if self.cfg.step_bias else []
        if not pairs:
            measured = self._start_bias if not self._bias_pairs(state) else None
            return self._search_bias(state), measured[1] if measured else 5e-4
        w = [1.0 / s ** 2 for _, s in pairs]
        return sum(wi * d for wi, (d, _) in zip(w, pairs)) / sum(w), sum(w) ** -0.5

    def _plan_step(self, state: CycleState, cycle: int, mats: dict, log: list, bias: float, bias_sd: float,
                   workdir: Path) -> dict:
        """
        Length of the next depletion step, whether it is the cycle's last, and the bank-out k behind that
        choice (end_on_k).  Without end_on_k: the standard schedule.
        """
        cfg = self.cfg
        i = len(log)
        design = cfg.days_for(cycle)
        if not cfg.end_on_k:
            steps = cfg.timesteps_for(cycle)
            return {"days": steps[i], "final": i == len(steps) - 1}
        now = sum(e["days"] for e in log)
        left = design - now
        if i < len(cfg.first_steps_days) and left > cfg.first_steps_days[i]:
            return {"days": float(cfg.first_steps_days[i]), "final": False}
        dt = left / math.ceil(left / cfg.max_step_days - 1e-9)
        points = [(e["bank_out"]["day"], e["bank_out"]["k"], e["bank_out"]["k_sd"]) for e in log if "bank_out" in e]
        dep_sd = log[-1]["k_unc"] if log else 0.0
        limit = 1.0 + cfg.eoc_margin_pcm / 1e5

        def predict() -> dict:
            s = points[-1][2] if points else 0.0
            return cycle_end.predict_end([(t, k + bias, sd) for t, k, sd in points], now, design, limit,
                                         math.sqrt(dep_sd ** 2 + 2.0 * s ** 2 + bias_sd ** 2))

        out: dict = {}
        pred = predict()
        if cycle_end.point_wanted(points, now, pred["t_end"], dt):
            k, s = self._precise_keff(state.in_core, self._search_mats(state.in_core, mats), self._rods(0.0),
                                      workdir, "bank_out")
            points.append((now, k, s))
            out["bank_out"] = {"day": now, "k": k, "k_sd": s, "k_corrected": k + bias}
            pred = predict()
            print(f"  bank out at day {now:.0f}: k = {k + bias:.5f} ± {s:.5f}; cycle ends at day "
                  f"{pred['t_end']:.0f} ({pred['reason']})")
        days, final = cycle_end.next_step(now, pred["t_end"], dt)
        return {"days": days, "final": final, "end_prediction": pred, **out}

    def _rod_search(self, in_core: dict, mats: dict, cycle: int, workdir: Path,
                    x0: float, bias: float) -> dict:
        """
        Bank insertion that holds k = rod_k_target for the core in `mats`, searched
        on the search model (smeared copy for pin-level runs, target corrected by the
        pin/smeared bias).  The search variable is withdrawal w = 1 - insertion, so k
        rises with w.  A bank that cannot reach the target stops at its end:
        status "withdrawn" (subcritical with the bank out) or "inserted" (still
        supercritical fully in); "noise" = no accepted point, closest one used.
        """
        cfg = self.cfg
        mats = self._search_mats(in_core, mats)
        target = cfg.rod_k_target - bias
        n_iter = n_warm = 0
        backends: list[str] = []

        def evaluate(w: float) -> tuple[float, float]:
            nonlocal n_iter, n_warm
            wd = workdir / f"iter_{n_iter:02d}"
            n_iter += 1
            wd.mkdir(parents=True, exist_ok=True)
            k, s, warm = self._search_keff(in_core, mats, self._rods(1.0 - w), wd)
            n_warm += warm
            backends.append(self._last_search_backend)
            print(f"  rod search: insertion {1.0 - w:.3f} -> k = {k:.5f} ± {s:.5f}"
                  + (" (warm start)" if warm else "") + f" [{self._last_search_backend}]")
            return k, s

        res = secant_search(evaluate, target, x0=1.0 - x0, tol_pcm=cfg.rod_tol_pcm,
                            max_iter=cfg.rod_max_iter, bounds=(0.0, 1.0), slope=cfg.rod_slope)
        shutil.rmtree(workdir, ignore_errors=True)
        status = "converged"
        if not res.converged:
            out = [p for p in res.history if p.x >= 1.0 and p.k < target]
            inn = [p for p in res.history if p.x <= 0.0 and p.k > target]
            if out:
                res, status = out[-1], "withdrawn"
            elif inn:
                res, status = inn[-1], "inserted"
                print(f"  WARNING: bank fully inserted and k = {res.k:.5f} > {target:.5f}")
            else:
                status = "noise"
        return {"insertion": round(1.0 - res.x, 5), "k_search": res.k, "k_search_unc": res.k_unc,
                "search_target": target, "status": status, "evaluations": n_iter,
                "warm_starts": n_warm, "backends": backends}

    def _deplete_with_rods(self, state: CycleState, cycle: int,
                           per_asm_mats: dict) -> tuple[str, list]:
        """
        Deplete one step at a time, moving the bank before each step to hold
        k = rod_k_target.  Each step continues depletion_results.h5 with a fresh
        transport solve at the new position (_FreshRestartCECM); only the last step
        runs the end-of-cycle solve.  The per-step positions go to rod_program.json,
        which a resumed run truncates to the steps already in the results.
        Returns (results path, rod log).
        """
        cfg = self.cfg
        cycle_dir = self._cycle_dir(cycle)
        dep_h5 = os.path.join(cycle_dir, "depletion_results.h5")
        log_path = Path(cycle_dir) / "rod_program.json"
        done, prev, complete = 0, None, False
        if os.path.exists(dep_h5):
            prev = openmc.deplete.Results(dep_h5)
            done = len(prev) - 1
        saved = json.loads(log_path.read_text()) if log_path.exists() else {"steps": []}
        log = saved["steps"][:done]
        if done:
            kk = prev.get_keff()[1]
            pend = saved.get("pending")
            if pend and len(log) == done - 1 == pend["step"]:   # stopped between the results and the log
                log.append({**pend, "k": float(kk[done - 1][0]), "k_unc": float(kk[done - 1][1])})
            # only a cycle's last step runs the end-of-cycle solve; the others leave k = 0 there
            complete = kk[-1][0] > 0.0 if cfg.end_on_k else done >= len(cfg.timesteps_for(cycle))
            if cfg.end_on_k and len(log) != done:
                raise RuntimeError(f"{log_path} has {len(log)} steps, the results {done}: can't resume this cycle")
        if complete:
            print(f"  Depletion already complete ({done} steps); reusing results")
            return dep_h5, log
        if done:
            print(f"  Resuming rod-programme depletion at step {done}")
        last = log[-1]["insertion"] if log else self._last_bank_insertion(state)
        bias = self._search_bias(state)

        for i in itertools.count(done):
            mats = per_asm_mats if prev is None else self._regroup(
                self._export(cycle_dir, prev, -1), state.in_core)
            t_step = time.time()
            if cfg.step_bias:
                bias, bias_sd = self._step_bias(state, log)
            else:
                bias_sd = 5e-4
            with self._timed("end_prediction"):
                plan = self._plan_step(state, cycle, mats, log, bias, bias_sd, Path(cycle_dir) / "bank_out")
            days, final = plan["days"], plan["final"]
            self._search_kind = "rod"
            with self._timed("rod_search"):
                pos = self._rod_search(state.in_core, mats, cycle,
                                       Path(cycle_dir) / "rod_search", last, bias)
            last = pos["insertion"]
            if i == 0 and self._reference_wanted:
                with self._timed("bos_reference"):
                    pos.update(self._bos_reference(state.in_core, mats, last, Path(cycle_dir) / "bos_reference"))
            entry = {"step": i, **plan, "bias": bias, **pos}
            head = {"rod_k_target": cfg.rod_k_target, "bank": self._bank_types}
            log_path.write_text(json.dumps({**head, "steps": log, "pending": entry}, indent=1))
            t_dep = time.time()
            print(f"  step {i} ({days:.1f} d{', the last' if final else ''}): bank at {last:.3f} ({pos['status']}), "
                  f"offset {bias * 1e5:+.0f} pcm")
            model = self._model(state.in_core, per_asm_mats, cfg.profile, self._rods(last))
            make_operator = self._operator(model, cycle_dir, prev)
            orig_dir = os.getcwd()
            os.chdir(cycle_dir)
            operator = None
            try:
                with self._timed("depletion"):
                    operator = make_operator()
                    t_init = time.time() - t_dep
                    _FreshRestartCECM(operator, timesteps=[days], power=cfg.power_W,
                                      timestep_units="d").integrate(final_step=final)
            finally:
                os.chdir(orig_dir)
            dep_s = time.time() - t_dep
            self._timing["steps"].append({"step": i, "days": days,
                                          "rod_search_s": round(t_dep - t_step, 1),   # step 0: with bos_reference
                                          "depletion_s": round(dep_s, 1),
                                          "rod_evaluations": pos.get("evaluations"),
                                          **self._depletion_detail(operator, t_init, dep_s)})
            prev = openmc.deplete.Results(dep_h5)
            k = prev.get_keff()[1][i]   # this step's BOS solve, at the new bank position
            log.append({**entry, "k": float(k[0]), "k_unc": float(k[1])})
            log_path.write_text(json.dumps({**head, "steps": log}, indent=1))
            if final:
                break
        return dep_h5, log

    def _regroup(self, by_name: dict, in_core: dict) -> dict:
        """{material name: Material} -> {assembly: [zone materials]}."""
        return {mid: [by_name[n] for n in self._zone_names(mid)] for mid in in_core}

    def _last_bank_insertion(self, state: CycleState) -> float:
        """Start a cycle's first rod search from the last cycle's BOC position."""
        for r in reversed(state.cycle_records):
            if r.rod_insertion:
                return r.rod_insertion[0]
        return 0.5

    def _run_one_cycle(self, state: CycleState, cycle: int) -> CycleRecord:
        """Build model, run depletion, update state, return CycleRecord."""
        cycle_dir = self._cycle_dir(cycle)
        self._start_timing(cycle, cycle_dir)

        # ---- Build per-assembly materials and model -------------------------
        with self._timed("build"):
            per_asm_mats = self._build_per_assembly_mats(state.in_core, cycle)
            _pin_material_ids(per_asm_mats, cycle_dir, self._base_mats_dict.values())
            model = self._model(state.in_core, per_asm_mats, self.cfg.profile,
                                rods_from_types(self._asm_types))
            model.export_to_xml(directory=cycle_dir)
        with open(os.path.join(cycle_dir, "positions.json"), "w") as f:   # where each assembly sits
            json.dump({mid: dict(slot=e.position_id, q=e.q, r=e.r)
                       for mid, e in sorted(state.in_core.items())}, f, indent=1)

        if cycle == 0:
            boc_hm = _sum_comps(_hm_grams(m) for zones in per_asm_mats.values() for m in zones)
            state.add_to_ledger("initial_tru", _tru_g(boc_hm))
            state.add_to_ledger("initial_u", sum(boc_hm.values()) - _tru_g(boc_hm))

        with self._timed("start_bias"):
            self._measure_start_bias(state, per_asm_mats, cycle_dir)

        # ---- Stuck-rod shutdown margin at BOC (T3.6) --------------------------
        with self._timed("stuck_rod"):
            stuck = self._stuck_rod_check(state, cycle, per_asm_mats)

        # ---- Run depletion and extract results ------------------------------
        rod_log = []
        if self.cfg.rod_program:
            dep_h5, rod_log = self._deplete_with_rods(state, cycle, per_asm_mats)
        else:
            with self._timed("depletion"):
                dep_h5 = self._deplete(model, cycle_dir, cycle)
        steps = [e["days"] for e in rod_log] or self.cfg.timesteps_for(cycle)
        days = sum(steps)
        self._timing.update(cycle_days=days, n_steps=len(steps))
        t_eoc = time.time()
        results = openmc.deplete.Results(dep_h5)
        boec_k, boec_u, eoec_k, eoec_u = _read_keff(results)

        boc_mats = self._export(cycle_dir, results, 0)
        eoc_mats = self._export(cycle_dir, results, -1)
        self._eoc_cache = {cycle: eoc_mats}
        in_core_ids = list(state.in_core)
        boc_hm = _sum_comps(self._asm_hm_g(boc_mats, mid) for mid in in_core_ids)
        eoc_hm = _sum_comps(self._asm_hm_g(eoc_mats, mid) for mid in in_core_ids)
        tru_g, ma_frac = compute_tru_metrics(boc_hm)
        cr = _compute_cr(cycle_dir, steps)
        self._update_burn(state, boc_mats, eoc_mats)

        # ---- Bank-out k at EOC (T1.2b), before the core is unloaded ------------
        if rod_log and self.cfg.eoc_margin_check:
            with self._timed("eoc_margin"):
                self._eoc_margin_check(cycle, state.in_core, eoc_mats, eoec_k, eoec_u,
                                       rod_log[-1]["insertion"], Path(cycle_dir))

        # ---- Discharge and cooling ------------------------------------------
        slot_before = {mid: (e.position_id, e.fima) for mid, e in state.in_core.items()}
        state.elapsed_days += days
        ready_for_nfrc, newly_discharged = self.batch_mgr.step(state, cycle)
        for entry in newly_discharged:
            entry.hm_g = self._asm_hm_g(eoc_mats, entry.material_id)
            entry.discharge_day = state.elapsed_days
        if newly_discharged:                                   # T4.5: Pu-240/Pu-239 of what left the core
            doc = disposition.report(cycle, [(e.material_id, e.hm_g, slot_before[e.material_id][1])
                                             for e in newly_discharged])
            (Path(cycle_dir) / disposition.FILE).write_text(json.dumps(doc, indent=1))
        if self.cfg.cooling_heat_kw and newly_discharged:
            with self._timed("decay_heat"):
                self._schedule_release(state, newly_discharged, cycle_dir)

        # ---- NFRC: decay, electrorefine, add to U/TRU stocks ----------------
        nfrc = self.cfg.nfrc
        discharged_tru_g = recovered_tru_g = 0.0
        stock_before_g = sum(state.tru_stock_g.values())
        for entry in ready_for_nfrc:
            if entry.discharge_day is not None:
                wait = state.elapsed_days - entry.discharge_day
            else:                                              # discharged before 2026-12-24
                wait = self.cfg.batch.for_type(entry.assembly_type).cooling_cycles * self.cfg.cycle_length_days
            hm = decay(entry.hm_g, wait / 365.25)
            if self.cfg.reload_mode == "haleu_once_through":   # no reprocessing
                discharged_tru_g += _tru_g(hm)
                state.add_to_ledger("stored", sum(hm.values()))
                state.add_to_ledger("decay_loss", sum(entry.hm_g.values()) - sum(hm.values()))
                continue
            tru, u, waste = electrorefine(hm, nfrc.tru_recovery, nfrc.u_recovery)
            for stock, product in ((state.tru_stock_g, tru), (state.u_stock_g, u)):
                for n, g in product.items():
                    stock[n] = stock.get(n, 0.0) + g
            discharged_tru_g += _tru_g(hm)
            recovered_tru_g += sum(tru.values())
            state.add_to_ledger("nfrc_in", sum(entry.hm_g.values()))
            state.add_to_ledger("decay_loss", sum(entry.hm_g.values()) - sum(hm.values()))
            state.add_to_ledger("waste", sum(waste.values()))

        # ---- Shuffle the assemblies that stay ---------------------------------
        self._shuffle(state, cycle, [dict(assembly=e.material_id, slot=slot_before[e.material_id][0],
                                          at=list(self._slot_qr[slot_before[e.material_id][0]]),
                                          fima=slot_before[e.material_id][1])
                                     for e in newly_discharged])

        self._timing.setdefault("phases", {})["eoc_and_refuel"] = {
            "seconds": round(time.time() - t_eoc, 1), "count": 1}

        # ---- Fabricate fresh assemblies for the vacated slots ---------------
        self._search_kind = "reload"
        with self._timed("reload_search"):
            scale, predicted = self._search_reload(state, cycle)
        with self._timed("fabrication"):
            fresh_entries, fab_totals = self._reload(state, cycle, scale)
            self.batch_mgr.load_fresh(state, fresh_entries)
            self._makeup_report(state, cycle, fresh_entries, fab_totals, stock_before_g, recovered_tru_g)
        if self.cfg.depletion_backend == "gpu":
            # the last step's axial companion overlapped EOC, refuelling and the reload search
            from fuel_cycle.gpu_deplete import collect_detached_axial
            with self._timed("axial_tail"):
                collect_detached_axial()
        self._write_timing(cycle_dir)

        return CycleRecord(
            cycle=cycle,
            cycle_days=days,
            boec_keff=boec_k,
            boec_keff_unc=boec_u,
            eoec_keff=eoec_k,
            eoec_keff_unc=eoec_u,
            conversion_ratio=cr,
            tru_mass_kg=tru_g / 1000.0,
            ma_tru_frac=ma_frac,
            discharged_tru_kg=discharged_tru_g / 1000.0,
            fresh_tru_kg=fab_totals["tru"] / 1000.0,
            fissile_boc_kg=_fissile_g(boc_hm) / 1000.0,
            fissile_eoc_kg=_fissile_g(eoc_hm) / 1000.0,
            external_tru_kg=fab_totals["external"] / 1000.0,
            makeup_u_kg=fab_totals["makeup_u"] / 1000.0,
            enriched_u_kg=fab_totals["enriched_u"] / 1000.0,
            reload_enriched_u_frac=fab_totals["enriched_u_frac"],
            tru_stock_kg=sum(state.tru_stock_g.values()) / 1000.0,
            reload_scale=scale,
            reload_tru_frac=fab_totals["tru_frac"],
            predicted_boec_keff=predicted,
            search_model="smeared" if self._smeared_search else "same",
            rod_insertion=[e["insertion"] for e in rod_log],
            boec_search_keff=(rod_log[0].get("k_reference", rod_log[0]["k_search"])
                              if rod_log and rod_log[0]["step"] == 0 else None),
            stuck_rod_k=stuck["k_stuck"] if stuck else None,
            stuck_rod_k_unc=stuck["k_stuck_sd"] if stuck else None,
            stuck_rod_margin_pcm=stuck["margin_pcm"] if stuck else None,
            stuck_rod_margin_eol_pcm=stuck.get("margin_eol_pcm") if stuck else None,
            stuck_rod_slot=stuck["worst_slot"] if stuck else None,
            bank_in_k=stuck["k_all_in"] if stuck else None,
        )

    def _schedule_release(self, state: CycleState, discharged: list, cycle_dir: str) -> None:
        """Day this batch comes back from reprocessing (fuel_cycle/decay_heat.py) -> cooling.json."""
        from fuel_cycle.decay_heat import cooling_days, schedule_batch
        cfg = self.cfg
        cool = cooling_days(cycle_dir, [e.material_id for e in discharged], cfg.cooling_heat_kw, cfg.chain_file)
        doc = schedule_batch(cool, sum(sum(e.hm_g.values()) for e in discharged) / 1000.0, state.elapsed_days,
                             state.plant_free_day, cfg.turnaround_days, cfg.plant_t_per_year)
        state.plant_free_day = doc["plant_finish_day"]
        for e in discharged:
            e.release_day = doc["release_day"]
        (Path(cycle_dir) / "cooling.json").write_text(json.dumps(
            {**doc, "limit_kw": cfg.cooling_heat_kw, "days_to_limit": cool}, indent=1))
        print(f"  discharged batch: below {cfg.cooling_heat_kw:g} kW after {doc['hottest_cool_days']:.0f} d, "
              f"back from reprocessing after {doc['delay_days']:.0f} d")

    def _makeup_report(self, state: CycleState, cycle: int, fresh: list, totals: dict, before_g: float,
                       recovered_g: float) -> None:
        """makeup.json: external fissile in this reload, by source (fuel_cycle/makeup.py)."""
        doc = makeup.report(cycle, totals["sources"],
                            [(e.fresh_hm_vec, _hm_mol(self._ref_mats[e.assembly_type])) for e in fresh],
                            before_g, recovered_g, sum(state.tru_stock_g.values()),
                            sum(_tru_g(e.hm_g) for e in state.cooling_queue))
        (Path(self._cycle_dir(cycle)) / makeup.FILE).write_text(json.dumps(doc, indent=1))
        print(f"  makeup: {doc['external_fissile_kg']:.1f} kg external fissile in reload {doc['reload']}"
              + ("" if doc["closes"] else f"; WARNING: does not close {doc['closure']}"))

    def _update_burn(self, state: CycleState, boc_mats: dict, eoc_mats: dict) -> None:
        """FIMA and loaded HM per assembly; last cycle's relative power per driver slot."""
        power = {}
        for mid, e in state.in_core.items():
            boc = sum(self._asm_hm_g(boc_mats, mid).values())
            eoc = sum(self._asm_hm_g(eoc_mats, mid).values())
            if e.hm_loaded_g <= 0.0:
                e.hm_loaded_g = boc
            e.fima = 1.0 - eoc / e.hm_loaded_g
            if e.assembly_type in self._driver_types:
                power[e.position_id] = boc - eoc      # HM fissioned ~ energy
        mean = sum(power.values()) / len(power) if power else 0.0
        state.slot_power = {s: p / mean for s, p in power.items()} if mean > 0 else {}

    def _shuffle(self, state: CycleState, cycle: int, discharged: list) -> None:
        """Plan and apply this refuelling's loading pattern; record it in shuffle.json."""
        slot_type = {p.material_id: p.type for p in self._positions if p.type in self._fuel_types}
        if state.shuffle_screen is None:      # legacy state (sorted flatten) unless it is a new run
            state.shuffle_screen = self.cfg.shuffle_screen if not state.cycle_records else False
        screen = None
        if self.cfg.shuffle == "flatten" and self.cfg.shuffle_screen and state.shuffle_screen:
            plan, screen = self._screen_patterns(state, cycle, slot_type)
        else:
            plan = plan_shuffle(
                self.cfg.shuffle, state.in_core, self._slot_qr, slot_type,
                slot_power=state.slot_power, types=self._driver_types,
            )
        doc = plan.to_dict(state.in_core, self._slot_qr, discharged)   # before the move: from = old slot
        apply_plan(plan, state.in_core, self._slot_qr)
        doc["cycle_completed"] = cycle
        if screen is not None:
            doc["screen"] = screen
        with open(os.path.join(self._cycle_dir(cycle), "shuffle.json"), "w") as f:
            json.dump(doc, f, indent=1)
        if plan.moves:
            print(f"  Shuffle ({plan.strategy}): {len(plan.moves)} moves, "
                  f"{len(plan.fresh_slots)} fresh slots" + ("" if plan.symmetric else " (asymmetric)"))

    def _screen_patterns(self, state: CycleState, cycle: int, slot_type: dict) -> tuple:
        """
        flatten: one search-model transport per candidate pattern (shuffle.candidate_plans), fresh
        drivers fabricated at the last reload scale (dry run), the bank at last cycle's BOC
        insertion.  Peak = highest 120°-group-mean driver fission rate / driver mean.  Keeps the
        lowest peak among candidates whose k is within shuffle_screen_k_tol_pcm of the best.
        Returns (plan, screen record for shuffle.json).
        """
        import copy
        cfg = self.cfg
        cands = candidate_plans(state.in_core, self._slot_qr, slot_type, state.slot_power,
                                types=self._driver_types)
        last = state.cycle_records[-1] if state.cycle_records else None
        bank = (last.rod_insertion[0] if cfg.rod_program and last is not None and last.rod_insertion
                else None)
        rods = self._rods(bank) if cfg.rod_program else rods_from_types(self._asm_types)
        scale = self._last_scale(state)
        root = Path(self._cycle_dir(cycle)) / "shuffle_screen"
        groups = symmetry_groups({s: q for s, q in self._slot_qr.items()
                                  if slot_type.get(s) in self._driver_types})
        rows = []
        for name, plan in cands.items():
            trial = copy.deepcopy(state)
            apply_plan(plan, trial.in_core, self._slot_qr)
            fresh, _ = self._reload(trial, cycle, scale, dry_run=True)
            in_core = dict(trial.in_core)
            in_core.update({e.material_id: e for e in fresh})
            k, sd, power = self._pattern_power(in_core, cycle + 1, rods, root / name)
            slot_of = {e.position_id: mid for mid, e in in_core.items()}
            gmean = []
            for g in groups:
                vals = [power[slot_of[s]] for s in g if slot_of.get(s) in power]
                if vals:
                    gmean.append((sum(vals) / len(vals), g[0]))
            peak, peak_slot = max(gmean)
            rows.append(dict(name=name, k=k, k_sd=sd, peak=peak, peak_slot=peak_slot,
                             moves=len(plan.moves), symmetric=plan.symmetric))
            print(f"  shuffle screen {name:20s}: k = {k:.5f} ± {sd:.5f}, peak driver power "
                  f"{peak:.3f} × mean ({peak_slot})")
        k_best = max(r["k"] for r in rows)
        ok = [r for r in rows if (k_best - r["k"]) * 1e5 <= cfg.shuffle_screen_k_tol_pcm]
        chosen = min(ok, key=lambda r: r["peak"])
        shutil.rmtree(root, ignore_errors=True)
        print(f"  shuffle screen: chose {chosen['name']} (peak {chosen['peak']:.3f}, "
              f"k {chosen['k']:.5f})")
        return cands[chosen["name"]], dict(candidates=rows, chosen=chosen["name"], reload_scale=scale,
                                           bank_insertion=bank, k_tol_pcm=cfg.shuffle_screen_k_tol_pcm,
                                           profile=cfg.shuffle_screen_profile)

    def _pattern_power(self, in_core: dict, cycle: int, rods: dict, workdir: Path) -> tuple:
        """k, σ and relative fission rate per driver assembly (driver mean = 1) of a candidate core."""
        cfg = self.cfg
        mats = self._build_per_assembly_mats(in_core, cycle)
        if self._smeared_search:
            mats = Smearer(self._base_mats_dict).smear(
                mats, {a: self._pin_lattices[in_core[a].assembly_type] for a in mats})
        drivers = {mid for mid, e in in_core.items() if e.assembly_type in self._driver_types}
        gpu = cfg.search_backend == "gpu"
        prof = cfg.gpu_search_profile if gpu else cfg.shuffle_screen_profile
        model = self._model(in_core, mats, prof, rods, smeared=self._smeared_search, seed_kind="shuffle_screen")
        owner = {}
        for m in model.geometry.get_all_materials().values():
            asm = re.sub(r"_z\d+$", "", m.name or "")
            if asm in drivers:
                owner[m.id] = asm
        tally = openmc.Tally(name="screen_assembly_fission")
        tally.filters = [openmc.MaterialFilter(sorted(owner))]
        tally.scores = ["fission"]
        tally.estimator = "tracklength"
        model.tallies.append(tally)
        workdir.mkdir(parents=True, exist_ok=True)
        sp_path = None
        self._search_kind = "shuffle_screen"
        t0 = time.time()
        backend = "cpu"
        if gpu:
            from fuel_cycle.gpu_transport import GPUUnavailable, submit
            xml = workdir / "xml"
            model.export_to_xml(directory=str(xml))
            try:
                sp_path = workdir / "statepoint_gpu.h5"
                res = submit(xml, self.run_dir / "gpu_spool", tallies="cell", statepoint_out=sp_path,
                             timeout_s=cfg.gpu_timeout_s, label=self.run_dir.name, cards=cfg.gpu_cards)
                backend = f"gpu:{res['card']}"
            except GPUUnavailable as e:
                print(f"  WARNING: GPU screen transport unavailable ({e}); running it on the CPU")
                sp_path = None
                model = self._model(in_core, mats, cfg.shuffle_screen_profile, rods,
                                    smeared=self._smeared_search, seed_kind="shuffle_screen")
                model.tallies.append(tally)
        if sp_path is None:
            sp_path = model.run(cwd=str(workdir))
        with openmc.StatePoint(str(sp_path)) as sp:
            k = sp.keff
            t = sp.get_tally(name="screen_assembly_fission")
            ids = [int(b) for b in t.filters[0].bins]
            vals = t.mean.ravel()
        if self._timing:
            self._timing["searches"].append({"kind": "shuffle_screen", "backend": backend, "warm": False,
                                             "seconds": round(time.time() - t0, 1)})
        per = {}
        for i, v in zip(ids, vals):
            per[owner[i]] = per.get(owner[i], 0.0) + float(v)
        mean = sum(per.values()) / len(per)
        return k.n, k.s, {a: v / mean for a, v in per.items()}

    def _search_reload(self, state: CycleState, cycle: int) -> tuple[float, Optional[float]]:
        """
        Choose the reload scale (fresh driver TRU fraction / startup TRU fraction)
        so the next cycle's BOEC k-eff hits k_target.  Each trial fabricates on
        copies of the stocks and runs a transport-only solve of the next core.

        Returns (scale, predicted BOEC k); (1.0, None) when the search is off or
        no driver slot is being reloaded.  Halts the run if the best loading
        still exceeds k_max (T7.4) or the search does not converge.
        """
        vacant_drivers = [
            p for p in self.batch_mgr.vacant_fuel_positions(
                state, self._positions, fuel_types=self._fuel_types)
            if p.type in self._driver_types
        ]
        if not self.cfg.search_reload or not vacant_drivers:
            return 1.0, None

        cfg = self.cfg
        search_root = Path(self._cycle_dir(cycle)) / "reload_search"
        n_iter = n_warm = 0
        backends: list[str] = []

        def evaluate(scale: float) -> tuple[float, float]:
            nonlocal n_iter, n_warm
            fresh, _ = self._reload(state, cycle, scale, dry_run=True)
            in_core = dict(state.in_core)
            in_core.update({e.material_id: e for e in fresh})
            workdir = search_root / f"iter_{n_iter:02d}"
            n_iter += 1
            k, k_unc = self._transport_keff(in_core, cycle + 1, workdir, rods=(
                self._rods(0.0) if self.cfg.rod_program else None))   # bank out: k_target = excess
            n_warm += self._last_search_warm
            backends.append(self._last_search_backend)
            print(f"  reload search: scale {scale:.5f} -> k = {k:.5f} ± {k_unc:.5f}"
                  + (" (warm start)" if self._last_search_warm else "") + f" [{self._last_search_backend}]")
            return k, k_unc

        bias = self._search_bias(state)
        if cfg.fixed_reload:
            k, k_unc = evaluate(1.0)
            with open(Path(self._cycle_dir(cycle)) / "reload_search.json", "w") as f:
                json.dump({"fixed": True, "x": 1.0, "k": k, "k_unc": k_unc, "bias": bias,
                           "search_model": "smeared" if self._smeared_search else "same",
                           "profile": (cfg.gpu_search_profile if cfg.search_backend == "gpu"
                                       else cfg.search_profile),
                           "warm_starts": n_warm, "backends": backends}, f, indent=2)
            shutil.rmtree(search_root, ignore_errors=True)
            print(f"  fixed-content reload: next BOC k, bank out = {k + bias:.5f} ± {k_unc:.5f}")
            return 1.0, k
        target = cfg.k_target - bias
        if bias:
            print(f"  reload search on the smeared model: target {target:.5f} "
                  f"(pin-model bias {bias * 1e5:+.0f} pcm)")
        res = secant_search(
            evaluate, target, x0=self._last_scale(state),
            tol_pcm=cfg.search_tol_pcm, max_iter=cfg.search_max_iter,
            bounds=self._scale_bounds(),
        )
        # Highest loading allowed (e.g. HALEU at its enrichment cap) and still short of k_target: with
        # end_on_k that only shortens the next cycle, provided its BOC k clears the end-of-cycle limit.
        capped = bool(not res.converged and cfg.end_on_k and res.x >= self._scale_bounds()[1] - 1e-9
                      and target > res.k > 1.0 + cfg.eoc_margin_pcm * 1e-5 - bias + 2.0 * res.k_unc)
        with open(Path(self._cycle_dir(cycle)) / "reload_search.json", "w") as f:
            json.dump({"k_target": cfg.k_target, "search_target": target, "bias": bias, "capped": capped,
                       "search_model": "smeared" if self._smeared_search else "same",
                       "profile": (cfg.gpu_search_profile if cfg.search_backend == "gpu"
                                   else cfg.search_profile),
                       "warm_starts": n_warm, "backends": backends,
                       **res.to_dict()}, f, indent=2)
        shutil.rmtree(search_root, ignore_errors=True)

        if capped:
            print(f"  reload at the loading cap (scale {res.x:.4f}): next BOC k, bank out = {res.k + bias:.5f}, "
                  f"below k_target {cfg.k_target}; the next cycle will be shorter")
        elif not res.converged:
            raise RuntimeError(
                f"Reload search after cycle {cycle} did not converge "
                f"(best scale {res.x:.4f}, k = {res.k:.5f} ± {res.k_unc:.5f}); "
                f"see reload_search.json"
            )
        if res.k + bias - 2.0 * res.k_unc > cfg.k_max:
            raise RuntimeError(
                f"T7.4 halt: reload for cycle {cycle + 1} gives BOEC k = {res.k:.5f} "
                f"> {cfg.k_max}"
            )
        return res.x, res.k

    def _last_scale(self, state: CycleState) -> float:
        """Start each search from the previous reload's answer."""
        for r in reversed(state.cycle_records):
            if r.predicted_boec_keff is not None:
                return r.reload_scale
        # first reload: the startup loading (haleu_to_tru: x = 2 is all TRU + startup HALEU)
        return 2.0 if self.cfg.reload_mode == "haleu_to_tru" else 1.0

    def _scale_bounds(self) -> tuple[float, float]:
        mode = self.cfg.reload_mode
        if mode == "tru":
            return 0.2, self._max_scale()
        h0 = min(self._startup_enriched_frac(t) for t in self._driver_types)
        if mode == "haleu_once_through":
            return 0.05, 1.0 / h0
        return 0.05, 1.0 + 1.0 / h0

    def _startup_enriched_frac(self, asm_type: str) -> float:
        """Fraction of a driver's startup U that is enriched feed (from its U-235 content)."""
        vec = _hm_vec(self._ref_mats[asm_type])
        u = {n: f for n, f in vec.items() if nuclide_element(n) == "U"}
        e = u.get("U235", 0.0) / sum(u.values())
        e_du = self.cfg.nfrc.du_u235_frac
        e_feed = _norm(U_VECTORS[self.cfg.enriched_u_feed])["U235"]
        h0 = (e - e_du) / (e_feed - e_du)
        if not 0.0 < h0 <= 1.0 + 1e-9:
            raise ValueError(f"'{asm_type}' startup U-235 {e:.4f} is not a blend of "
                             f"{self.cfg.enriched_u_feed} and DU (h = {h0:.3f})")
        return min(h0, 1.0)

    def _max_scale(self) -> float:
        """Keep the reload TRU fraction under the material clamp (0.35 TRU/HM)."""
        fracs = [self._startup_tru_frac(t) for t in self._driver_types]
        return min([2.0] + [0.35 / f for f in fracs if f > 0.0])

    def _startup_tru_frac(self, asm_type: str) -> float:
        return sum(f for n, f in _hm_vec(self._ref_mats[asm_type]).items()
                   if nuclide_element(n) in TRU_ELEMENTS)

    @property
    def _smeared_search(self) -> bool:
        return bool(self.cfg.pin_level) and self.cfg.search_model == "smeared"

    def _stuck_rod_check(self, state: CycleState, cycle: int, mats: dict) -> Optional[dict]:
        """
        T3.6: the BOC core with every rod_bank absorber fully in except one, which stays fully
        withdrawn, for one representative rod of each 120-degree symmetry group of the bank's
        slots (plus all rods in, for the bank worth).  The highest k is the stuck-rod case.
        Search model (smeared copy for pin-level runs, corrected by the pin/smeared bias when
        one has been measured).  Writes cycle_NNN/stuck_rod.json (reused on resume).
        """
        cfg = self.cfg
        bank = self._bank_types
        if not cfg.stuck_rod_check or not bank:
            return None
        cycle_dir = Path(self._cycle_dir(cycle))
        out = cycle_dir / "stuck_rod.json"
        if out.exists():
            return self._with_eol(json.loads(out.read_text()))
        slots = {f"{p.q},{p.r}": (p.q, p.r) for p in self._positions if p.type in bank}
        type_at = {(p.q, p.r): p.type for p in self._positions if p.type in bank}
        groups = symmetry_groups(slots)
        work = cycle_dir / "stuck_rod"
        if self._smeared_search:   # pin-model zone materials -> the smeared copy (as _rod_search)
            mats = Smearer(self._base_mats_dict).smear(
                mats, {a: self._pin_lattices[state.in_core[a].assembly_type] for a in mats})
        rods_in = self._rods(1.0)
        self._search_kind = "stuck_rod"
        k_in, s_in, _ = self._search_keff(state.in_core, mats, rods_in, work / "all_in")
        cases = []
        for g in groups:
            sid = g[0]
            qr = slots[sid]
            t = type_at[qr]
            rods = dict(rods_in)
            rods[absorber_universe(f"{t}_stuck")] = replace(rods[absorber_universe(t)], insertion=0.0)
            self._stuck_slot = qr
            try:
                k, sd, _ = self._search_keff(state.in_core, mats, rods, work / f"stuck_{sid.replace(',', '_')}")
            finally:
                self._stuck_slot = None
            cases.append({"slot": sid, "group": g, "type": t, "k": k, "k_sd": sd})
            print(f"  stuck rod {t} at ({sid}) out, rest of the bank in: k = {k:.5f} ± {sd:.5f}")
        worst = max(cases, key=lambda c: c["k"])
        bias = self._search_bias(state)
        k = worst["k"] + bias
        margin = -(k - 1.0) / k * 1e5
        margin_sd = worst["k_sd"] / k ** 2 * 1e5
        rho_in = (k_in + bias - 1.0) / (k_in + bias)
        doc = {
            "cycle": cycle, "bank": bank, "uss": "at loadout insertion",
            "model": "smeared" if self._smeared_search else "same",
            "bias_pcm": bias * 1e5,
            "bias_note": (None if not self._smeared_search or bias else
                          "no pin/smeared bias measured yet (cycle 0): pin models read ~150-250 pcm "
                          "higher, so this smeared margin is optimistic by about that much"),
            "k_all_in": k_in + bias, "k_all_in_sd": s_in,
            "cases": cases, "worst_slot": worst["slot"], "worst_group": worst["group"],
            "k_stuck": k, "k_stuck_sd": worst["k_sd"],
            "stuck_rod_worth_pcm": (rho_in - (k - 1.0) / k) * -1e5,
            "margin_pcm": margin, "margin_sd_pcm": margin_sd,
            "required_pcm": cfg.stuck_rod_margin_pcm,
            "pass": bool(margin - 2.0 * margin_sd >= cfg.stuck_rod_margin_pcm),
        }
        doc = self._with_eol(doc)
        out.write_text(json.dumps(doc, indent=1))
        print(f"  T3.6 stuck rod: worst ({worst['slot']}) k = {k:.5f}, shutdown margin {margin:.0f} ± "
              f"{margin_sd:.0f} pcm (need {cfg.stuck_rod_margin_pcm:.0f}): {'pass' if doc['pass'] else 'FAIL'}; "
              f"with {doc['eol_allowance_pcm']:.0f} pcm end-of-life absorber loss {doc['margin_eol_pcm']:.0f} pcm "
              f"({'pass' if doc['pass_eol'] else 'short'}, reported only)")
        return doc

    def _eoc_margin_check(self, cycle: int, in_core: dict, eoc_mats: dict, eoec_k: float,
                          eoec_unc: float, insertion: float, cycle_dir: Path) -> dict:
        """
        T1.2(b): end-of-cycle k with the bank out = the depletion model's EOEC k (bank at
        `insertion`) + the bank's remaining worth, from two search-model transports of the EOC
        core (fuel_cycle/eoc_margin.py); none when the bank is already out.  Never stops the
        run on its result.  Writes <cycle_dir>/eoc_margin.json (reused on resume).
        """
        from fuel_cycle.eoc_margin import FILE, make_doc, write_doc
        cfg = self.cfg
        out = cycle_dir / FILE
        if out.exists():
            return json.loads(out.read_text())
        k_at = k_out = None
        if insertion > 0.0:
            mats = self._regroup(eoc_mats, in_core)
            if self._smeared_search:
                mats = Smearer(self._base_mats_dict).smear(
                    mats, {a: self._pin_lattices[in_core[a].assembly_type] for a in mats})
            work = self.run_dir / "eoc_margin_work"
            profile, kind = cfg.gpu_search_profile, self._search_kind
            cfg.gpu_search_profile, self._search_kind = cfg.eoc_margin_gpu_profile, "eoc_margin"
            try:
                k_at = self._search_keff(in_core, mats, self._rods(insertion), work / "at")[:2]
                k_out = self._search_keff(in_core, mats, self._rods(0.0), work / "out")[:2]
            finally:
                cfg.gpu_search_profile, self._search_kind = profile, kind
            shutil.rmtree(work, ignore_errors=True)
        doc = make_doc(cycle, eoec_k, eoec_unc, insertion, k_out, k_at,
                       model="smeared" if self._smeared_search else "same")
        write_doc(cycle_dir, doc)
        print(f"  T1.2 bank-out EOC k = {doc['k_bank_out']:.5f} ± {doc['k_bank_out_sd']:.5f} "
              f"(bank at {insertion:.3f}, {doc.get('bank_left_pcm', 0.0):.0f} pcm left; "
              f"need {1.0 + cfg.eoc_margin_pcm / 1e5:.3f} at 2 sigma)")
        return doc

    def _with_eol(self, doc: dict) -> dict:
        """Add the end-of-life view of a stuck-rod result (stuck_rod_eol_allowance_pcm; reported only)."""
        a = float(self.cfg.stuck_rod_eol_allowance_pcm)
        doc["eol_allowance_pcm"] = a
        doc["margin_eol_pcm"] = doc["margin_pcm"] - a
        doc["pass_eol"] = bool(doc["margin_eol_pcm"] - 2.0 * doc["margin_sd_pcm"] >= doc["required_pcm"])
        return doc

    @property
    def _reference_wanted(self) -> bool:
        cfg = self.cfg
        return bool(cfg.gpu_first_active and self._smeared_search
                    and cfg.search_backend == cfg.depletion_backend == "gpu")

    def _bos_reference(self, in_core: dict, mats: dict, insertion: float, workdir: Path) -> dict:
        """
        Search-model k at the BOC bank position with the statistics of the cycle's first depletion
        solve (gpu_first_active batches), on the same compositions.  boec_search_keff uses it, so the
        pin/smeared bias (_search_bias) is known to ~20 pcm instead of the search's ~50.
        """
        cfg = self.cfg
        prof = RUN_PROFILES[cfg.gpu_deplete_profile]
        RUN_PROFILES["_bos_reference"] = {**prof, "batches": prof["inactive"] + cfg.gpu_first_active}
        mats = Smearer(self._base_mats_dict).smear(
            mats, {a: self._pin_lattices[in_core[a].assembly_type] for a in mats})
        saved = cfg.gpu_search_profile, self._search_kind
        cfg.gpu_search_profile, self._search_kind = "_bos_reference", "bos_reference"
        try:
            k, s, _ = self._search_keff(in_core, mats, self._rods(insertion), workdir)
        finally:
            cfg.gpu_search_profile, self._search_kind = saved
        shutil.rmtree(workdir, ignore_errors=True)
        print(f"  BOC reference (search model, bank at {insertion:.3f}): k = {k:.5f} ± {s:.5f}")
        return {"k_reference": k, "k_reference_unc": s}

    def _search_bias(self, state: CycleState) -> float:
        """
        Mean (pin-model BOEC k - smeared search k) over the last 3 cycles; before there is a
        pair, the start measurement (_measure_start_bias) or 0; 0 when searches run on the run's own model.  The pair is the
        search model's BOC k at the chosen bank position when the cycle has one (its
        reference solve, _bos_reference, else the rod search's accepted point; the
        pin BOEC k is then rods-in), else the previous reload search's prediction.
        """
        if not self._smeared_search:
            return 0.0
        d = self._bias_pairs(state)
        if d:
            return sum(d[-3:]) / len(d[-3:])
        return self._start_bias[0] if self._start_bias else 0.0

    @staticmethod
    def _bias_pairs(state: CycleState) -> list[float]:
        """BOC pin k minus search k of every finished cycle that has both."""
        recs = state.cycle_records
        d = []
        for a, b in zip([None] + recs, recs):
            if b.boec_search_keff is not None:
                d.append(b.boec_keff - b.boec_search_keff)
            elif a is not None and a.predicted_boec_keff is not None and a.search_model == "smeared":
                d.append(b.boec_keff - a.predicted_boec_keff)
        return d

    def _transport_keff(self, in_core: dict, cycle: int, workdir: Path,
                        rods: Optional[dict] = None) -> tuple[float, float]:
        """
        BOC k-eff of the core `in_core` would form at the start of `cycle`, on the
        search model (smeared copy for pin-level runs, see _smeared_search).
        rods: universe -> RodSpec overriding the loadout's insertions (rod searches).
        """
        mats = self._build_per_assembly_mats(in_core, cycle)
        if self._smeared_search:
            mats = Smearer(self._base_mats_dict).smear(
                mats, {a: self._pin_lattices[in_core[a].assembly_type] for a in mats})
        k, s, warm = self._search_keff(in_core, mats,
                                       rods if rods is not None else rods_from_types(self._asm_types),
                                       workdir)
        return k, s

    def _reload(
        self, state: CycleState, cycle: int, scale: float = 1.0, dry_run: bool = False,
    ) -> tuple[list[InCoreEntry], dict]:
        """
        Fabricate one fresh assembly per vacant slot.  Drivers get their zone's
        startup TRU/HM atom fraction × scale: recovered TRU first, the external
        feed (reactor-grade Pu by default) for any shortfall.  Blankets are fresh
        makeup U at their startup isotopics.

        dry_run: fabricate from copies of the stocks and leave the ledger alone
        (used by the reload search to try a loading without committing it).
        """
        nfrc = self.cfg.nfrc
        makeup_u = {"U235": nfrc.du_u235_frac, "U238": 1.0 - nfrc.du_u235_frac}
        external = PU_VECTORS[nfrc.external_feed]
        tru_stock = dict(state.tru_stock_g) if dry_run else state.tru_stock_g
        u_stock = dict(state.u_stock_g) if dry_run else state.u_stock_g

        vacant = self.batch_mgr.vacant_fuel_positions(
            state, self._positions, fuel_types=self._fuel_types
        )
        by_type: dict[str, list[AssemblyPosition]] = {}
        for p in vacant:
            by_type.setdefault(p.type, []).append(p)

        mode = self.cfg.reload_mode
        enriched = U_VECTORS[self.cfg.enriched_u_feed]
        if mode == "haleu_to_tru":
            # spread the recovered TRU evenly over every driver being reloaded
            driver_mol = sum(len(sl) * _hm_mol(self._ref_mats[t])
                             for t, sl in by_type.items() if t in self._driver_types)
            stock_mol = sum(g / atomic_mass(n) for n, g in tru_stock.items())
            avail_frac = min(self.cfg.max_tru_frac, stock_mol / driver_mol) if driver_mol else 0.0

        totals = {"tru": 0.0, "external": 0.0, "makeup_u": 0.0, "enriched_u": 0.0,
                  "tru_frac": {}, "enriched_u_frac": {},
                  "sources": {}}              # source -> {nuclide: grams}, all assembly types
        fresh: list[InCoreEntry] = []
        for asm_type, slots in sorted(by_type.items()):
            ref = self._ref_mats[asm_type]
            if asm_type in self._driver_types and mode == "tru":
                tru_frac = (self.cfg.reload_tru_frac or {}).get(asm_type, self._startup_tru_frac(asm_type)) * scale
                if tru_frac <= 0.0:
                    raise ValueError(
                        f"'{asm_type}' starts on U-only fuel; use reload_mode "
                        f"'haleu_once_through' or 'haleu_to_tru'."
                    )
                fab = fabricate(
                    len(slots), _hm_mol(ref), tru_frac, tru_stock, u_stock,
                    makeup_u_vec=makeup_u, external_vec=external,
                    recycle_u=nfrc.recycle_u,
                )
                totals["tru_frac"][asm_type] = tru_frac
            elif asm_type in self._driver_types:
                h0 = self._startup_enriched_frac(asm_type)
                if mode == "haleu_once_through":
                    tru_frac, h = 0.0, min(1.0, h0 * scale)
                else:
                    tru_frac = avail_frac * min(scale, 1.0)
                    h = min(1.0, h0 * max(scale - 1.0, 0.0))
                fab = fabricate(
                    len(slots), _hm_mol(ref), tru_frac, tru_stock, u_stock,
                    makeup_u_vec=makeup_u, external_vec={},
                    recycle_u=nfrc.recycle_u and mode != "haleu_once_through",
                    enriched_u_vec=enriched, enriched_u_frac=h,
                )
                totals["tru_frac"][asm_type] = tru_frac
                totals["enriched_u_frac"][asm_type] = h
            else:
                fab = fabricate(
                    len(slots), _hm_mol(ref), 0.0, {}, {},
                    makeup_u_vec=_hm_vec(ref), external_vec={},
                )

            ext_g = sum(fab.from_external.values())
            makeup_g = sum(fab.from_makeup_u.values())
            enr_g = sum(fab.from_enriched_u.values())
            totals["tru"] += sum(fab.from_tru_stock.values()) + ext_g
            totals["external"] += ext_g
            totals["makeup_u"] += makeup_g
            totals["enriched_u"] += enr_g
            for name, part in (("recovered_tru", fab.from_tru_stock), ("external_tru", fab.from_external),
                               ("enriched_u", fab.from_enriched_u), ("recovered_u", fab.from_u_stock),
                               ("makeup_u", fab.from_makeup_u)):
                totals["sources"][name] = _sum_comps((totals["sources"].get(name, {}), part))
            if not dry_run:
                state.add_to_ledger("external_tru", ext_g)
                state.add_to_ledger("makeup_u", makeup_g)
                state.add_to_ledger("enriched_u", enr_g)
                state.add_to_ledger("fabricated", fab.total_g)

            for p in slots:
                mid = assembly_id(p.material_id, cycle + 1)
                fresh.append(InCoreEntry(
                    material_id=mid,
                    q=p.q, r=p.r,
                    assembly_type=p.type,
                    cycle_loaded=cycle + 1,
                    cycles_in_core=0,
                    position_id=p.material_id,
                    fresh_hm_vec=fab.hm_vec,
                ))

        # Stocks are mutated in place by fabricate(); drop drained isotopes
        for stock in (tru_stock, u_stock):
            for n in [n for n, g in stock.items() if g <= 1e-9]:
                del stock[n]
        return fresh, totals


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    # Line-buffered prints: GPU searches run no subprocess between them, so block-buffered
    # output (jobq logs are files) would sit unflushed behind openmc.lib's own output.
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(
        description="Multi-cycle PRISM recycle run (reactor-grade Pu by default)."
    )
    ap.add_argument("loadout", nargs="?", default="core_loadouts/prism_breakeven.json",
                    help="core loadout JSON (default: RG-Pu breakeven core)")
    ap.add_argument("--cycles", type=int, default=20, help="maximum cycles to run")
    ap.add_argument("--run-dir", help="default: runs/<loadout>__cycles[__<profile>]")
    ap.add_argument("--profile", choices=RUN_PROFILES, default="standard",
                    help="transport statistics (default: standard)")
    ap.add_argument("--cycle-days", type=float,
                    help="irradiation days per cycle (default: the loadout's Triplett value)")
    ap.add_argument("--first-cycle-days", type=float,
                    help="irradiation days of cycle 0 only, a shorter startup cycle (default: the "
                         "loadout's fuel_cycle.first_cycle_days, else --cycle-days)")
    ap.add_argument("--external-feed", choices=PU_VECTORS,
                    help="Pu vector for startup / shortfall TRU (default: the loadout's "
                         "fuel_cycle.external_feed, else reactor_grade)")
    ap.add_argument("--reload-mode", choices=RELOAD_MODES,
                    help="driver reload fabrication (default: the loadout's fuel_cycle.reload_mode, "
                         "else tru)")
    ap.add_argument("--no-shuffle-screen", action="store_true",
                    help="flatten: the plain sorted pattern instead of screening candidate patterns by "
                         "transport (fuel_cycle.shuffle_screen in the loadout)")
    ap.add_argument("--shuffle-screen-profile", default=None,
                    help="RUN_PROFILES entry for the flatten screening transports (default shuffle_screen)")
    ap.add_argument("--shuffle-screen-k-tol-pcm", type=float, default=None,
                    help="flatten screening: candidates this close in k to the best are eligible (default 300)")
    ap.add_argument("--shuffle", choices=STRATEGIES,
                    help="loading pattern at each refuelling (default: the loadout's fuel_cycle.shuffle, "
                         "else in_place); fuel_cycle/shuffle.py")
    ap.add_argument("--enriched-u-feed", choices=U_VECTORS,
                    help="enriched U for the haleu_* reload modes (default: haleu)")
    ap.add_argument("--no-recycle-u", action="store_true",
                    help="fresh DU matrix only; discard recovered U")
    ap.add_argument("--blanket-cycles", type=int, default=4,
                    help="blanket residence in cycles (default: 4)")
    ap.add_argument("--driver-cycles", type=int,
                    help="driver residence in cycles = number of batches (default: the loadout's "
                         "fuel_cycle.driver_cycles, else 3)")
    ap.add_argument("--fixed-reload", action=argparse.BooleanOptionalAction, default=None,
                    help="reload every driver at its startup content, no k search; one transport records the next "
                         "BOC k (default: the loadout's fuel_cycle.fixed_reload, else off)")
    ap.add_argument("--end-on-k", action=argparse.BooleanOptionalAction, default=None,
                    help="end a cycle when bank-out k minus 2 sigma falls to 1 + --eoc-margin-pcm; the cycle "
                         "length is then the maximum (default: the loadout's fuel_cycle.end_on_k, else off)")
    ap.add_argument("--min-cycle-days", type=float,
                    help="stop the run after a cycle (not cycle 0) shorter than this (default: the loadout's "
                         "fuel_cycle.min_cycle_days, else off)")
    ap.add_argument("--step-bias", action=argparse.BooleanOptionalAction, default=None,
                    help="pin-level runs: re-measure the pin/search offset at every step (default: the "
                         "loadout's fuel_cycle.step_bias, else on)")
    ap.add_argument("--cooling-heat-kw", type=float,
                    help="reprocess fuel once its decay heat is below this many kW per assembly, plus plant time "
                         "and turnaround (default: the loadout's fuel_cycle.cooling_heat_kw, else a fixed cycle)")
    ap.add_argument("--no-stop", action="store_true",
                    help="run all cycles even after equilibrium is detected")
    ap.add_argument("--no-search", action="store_true",
                    help="reload at the startup TRU fraction instead of searching")
    ap.add_argument("--k-target", type=float,
                    help="BOEC k-eff target for the reload search (default: the loadout's "
                         "fuel_cycle.k_target, else 1.005)")
    ap.add_argument("--search-profile", choices=RUN_PROFILES, default="quick",
                    help="transport statistics for reload-search solves (default: quick)")
    ap.add_argument("--k-max", type=float,
                    help="BOEC k-eff above which a reload halts the run (default: the loadout's "
                         "fuel_cycle.k_max, else 1.010, T7.4)")
    ap.add_argument("--search-model", choices=("smeared", "same"), default="smeared",
                    help="pin-level runs: search on a smeared copy of the core, bias-corrected "
                         "(default), or on the pin model itself")
    ap.add_argument("--warm-start", action=argparse.BooleanOptionalAction, default=True,
                    help="start each search transport from the previous one's fission source when "
                         "it was the same core, with --warm-inactive inactive batches (default: on)")
    ap.add_argument("--warm-inactive", type=int,
                    help="inactive batches of a warm-started search transport (default: the loadout's "
                         "fuel_cycle.warm_inactive, else 5)")
    ap.add_argument("--search-backend", choices=("cpu", "gpu"),
                    help="where search transports run: this container (cpu) or the GPU worker "
                         "gpuq.py (gpu, falls back to cpu) (default: the loadout's "
                         "fuel_cycle.search_backend, else cpu)")
    ap.add_argument("--gpu-search-profile", choices=RUN_PROFILES,
                    help="transport statistics for GPU search solves (default: the loadout's "
                         "fuel_cycle.gpu_search_profile, else gpu_search)")
    ap.add_argument("--gpu-cards", type=int, default=1,
                    help="GPUs per GPU transport, one MPI rank each (default: 1)")
    ap.add_argument("--reaction-rate-mode", choices=("direct", "flux"),
                    help="depletion reaction rates: tallied per nuclide (direct, default) or "
                         "collapsed from a multigroup flux per material (flux; run dir gets __rrflux)")
    ap.add_argument("--flux-groups", default=None,
                    help="group structure for --reaction-rate-mode flux (openmc.mgxs.GROUP_STRUCTURES "
                         "name; default ECCO-1968)")
    ap.add_argument("--flux-direct-nuclides",
                    help="comma-separated nuclides still tallied directly in flux mode (hybrid)")
    ap.add_argument("--flux-direct-reactions",
                    help="comma-separated reactions tallied for --flux-direct-nuclides "
                         "(default: fission,(n,gamma))")
    ap.add_argument("--depletion-backend", choices=("cpu", "gpu"),
                    help="where depletion transports run: this container (cpu) or the GPU worker "
                         "(gpu: hybrid flux mode at --gpu-deplete-profile, CPU fallback; run dir gets "
                         "__gpudep) (default: the loadout's fuel_cycle.depletion_backend, else cpu)")
    ap.add_argument("--gpu-deplete-profile", choices=RUN_PROFILES, default="gpu_burnup",
                    help="transport statistics for GPU depletion solves (default: gpu_burnup)")
    ap.add_argument("--gpu-axial-profile", choices=list(RUN_PROFILES) + ["none"], default="gpu_axial",
                    help="statistics of the CPU power_axial companion run beside each GPU "
                         "beginning-of-step solve ('none': no axial power for GPU depletion runs)")
    ap.add_argument("--gpu-trim-eps", type=float,
                    help="GPU depletion: drop from each material's transport input the trace nuclides "
                         "taking <= this share of its absorption and total rate (CRAM still depletes "
                         "them; 1e-4 benchmarked; run dir gets __trim<eps>) (default: the loadout's "
                         "fuel_cycle.gpu_trim_eps, else off)")
    ap.add_argument("--gpu-trim-searches", action=argparse.BooleanOptionalAction, default=None,
                    help="also trim the GPU search transports, with the nuclides the last depletion solve "
                         "dropped (needs --gpu-trim-eps; default: the loadout's fuel_cycle.gpu_trim_searches, else off)")
    ap.add_argument("--gpu-deplete-warm-inactive", type=int,
                    help="inactive batches of warm-started GPU depletion solves (default: the loadout's "
                         "fuel_cycle.gpu_deplete_warm_inactive, else --warm-inactive)")
    ap.add_argument("--gpu-first-active", type=int,
                    help="active batches of a cycle's first, cold-started GPU depletion solve (default: the "
                         "loadout's fuel_cycle.gpu_first_active, else the profile's)")
    ap.add_argument("--seed", type=int,
                    help="base random seed; every transport derives its own, recorded in <run>/seeds.jsonl "
                         "(default: the loadout's fuel_cycle.seed, else from the run directory's name)")
    ap.add_argument("--gpu-strict", action=argparse.BooleanOptionalAction, default=None,
                    help="no CPU fallback for any transport: wait for a GPU worker and resubmit failed "
                         "jobs (2 retries), else stop the run (default: the loadout's fuel_cycle.gpu_strict, else off)")
    ap.add_argument("--rods", action=argparse.BooleanOptionalAction, default=None,
                    help="rod programme: move the control bank before every depletion step to "
                         "hold k = --rod-k-target (default: the loadout's fuel_cycle.rod_program)")
    ap.add_argument("--rod-k-target", type=float,
                    help="k-eff the bank holds (default: the loadout's fuel_cycle.rod_k_target, else 1.0)")
    ap.add_argument("--stuck-rod-margin-pcm", type=float,
                    help="T3.6 shutdown margin with the highest-worth bank rod stuck out (default: the "
                         "loadout's fuel_cycle.stuck_rod_margin_pcm, else 1000)")
    ap.add_argument("--stuck-rod-eol-allowance-pcm", type=float,
                    help="end-of-life absorber worth loss taken off the stuck-rod margin in a second, "
                         "reported-only figure (default: the loadout's fuel_cycle.stuck_rod_eol_allowance_pcm, "
                         "else 1500, from INL/CON-18-45489)")
    ap.add_argument("--no-stuck-rod", action="store_true",
                    help="skip the BOC stuck-rod check (T3.6; ~4 search transports per cycle)")
    ap.add_argument("--no-eoc-margin", action="store_true",
                    help="skip the bank-out EOC k (T1.2; up to 2 search transports per cycle)")
    ap.add_argument("--eoc-margin-pcm", type=float,
                    help="T1.2: bank-out EOC k must be >= 1 + this at 2 sigma (default: the loadout's "
                         "fuel_cycle.eoc_margin_pcm, else 200)")
    ap.add_argument("--max-step-days", type=float, default=60.0,
                    help="longest depletion step after the short leading steps (default: 60)")
    ap.add_argument("--pins", action="store_true", default=None,
                    help="pin-by-pin fuel bundles (default: the loadout's \"pin_level\", else smeared)")
    ap.add_argument("--axial-zones", type=int,
                    help="depletion zones per fuel assembly (default: the loadout's \"axial_zones\", else 1)")
    ap.add_argument("--no-burnup-map", action="store_true",
                    help="skip the per-assembly burnup table and map at the end of the run")
    opts = ap.parse_args()

    name = Path(opts.loadout).stem
    # Mission settings: CLI flag, else the loadout's "fuel_cycle" block, else the built-in default
    mission = json.loads(Path(opts.loadout).read_text()).get("fuel_cycle", {})
    pick = lambda flag, key, default: flag if flag is not None else mission.get(key, default)
    if (pick(opts.fixed_reload, "fixed_reload", False)
            and pick(opts.reload_mode, "reload_mode", "tru") == "haleu_to_tru"):
        ap.error("fixed_reload has no fixed content to use in reload mode haleu_to_tru (TRU + HALEU mix)")
    pin_level = opts.pins if opts.pins is not None else load_pin_level(opts.loadout)
    n_zones = opts.axial_zones or load_axial(opts.loadout).axial_zones
    shuffle = opts.shuffle or mission.get("shuffle", "in_place")
    rod_program = bool(pick(opts.rods, "rod_program", False))
    dep_backend = pick(opts.depletion_backend, "depletion_backend", "cpu")
    rr_mode = pick(opts.reaction_rate_mode, "reaction_rate_mode", "flux" if dep_backend == "gpu" else "direct")
    if dep_backend == "gpu" and rr_mode != "flux":
        ap.error("--depletion-backend gpu needs --reaction-rate-mode flux (the fork can't afford direct tallies)")
    trim_eps = pick(opts.gpu_trim_eps, "gpu_trim_eps", None)
    trim_eps = float(trim_eps) if trim_eps else None
    if trim_eps and dep_backend != "gpu":
        ap.error("--gpu-trim-eps needs --depletion-backend gpu")
    trim_searches = bool(pick(opts.gpu_trim_searches, "gpu_trim_searches", False))
    if trim_searches and not trim_eps:
        ap.error("--gpu-trim-searches needs --gpu-trim-eps (it reuses the depletion solves' lists)")
    flux_groups = pick(opts.flux_groups, "flux_groups", "ECCO-1968")
    direct_nucs = (opts.flux_direct_nuclides.split(",") if opts.flux_direct_nuclides
                   else mission.get("flux_direct_nuclides", []))
    if dep_backend == "gpu" and not direct_nucs:
        from fuel_cycle.gpu_deplete import DIRECT_NUCLIDES
        direct_nucs = list(DIRECT_NUCLIDES)
    from openmc.mgxs import GROUP_STRUCTURES
    if flux_groups not in GROUP_STRUCTURES:
        ap.error(f"unknown group structure {flux_groups!r}")
    detail = (("__pins" if pin_level else "") + (f"__z{n_zones}" if n_zones > 1 else "")
              + ("" if shuffle == "in_place" else f"__sh-{shuffle}")
              + ("__rods" if rod_program else "")
              + ("__gpudep" if dep_backend == "gpu" else "__rrflux" if rr_mode == "flux" else "")
              + (f"__trim{trim_eps:.0e}" if trim_eps else ""))
    run_dir = opts.run_dir or (
        f"runs/{name}__cycles{detail}" if opts.profile == "standard"
        else f"runs/{name}__cycles{detail}__{opts.profile}"
    )
    cfg = CycleRunnerConfig(
        cycle_length_days=opts.cycle_days,
        first_cycle_days=pick(opts.first_cycle_days, "first_cycle_days", None),
        profile=opts.profile,
        batch=BatchConfig.prism_breeder(blanket_cycles=opts.blanket_cycles,
                                        driver_cycles=pick(opts.driver_cycles, "driver_cycles", 3)),
        nfrc=NFRCConfig(external_feed=pick(opts.external_feed, "external_feed", "reactor_grade"),
                        recycle_u=not opts.no_recycle_u),
        reload_mode=pick(opts.reload_mode, "reload_mode", "tru"),
        shuffle=shuffle,
        shuffle_screen=False if opts.no_shuffle_screen else bool(mission.get("shuffle_screen", True)),
        shuffle_screen_profile=pick(opts.shuffle_screen_profile, "shuffle_screen_profile", "shuffle_screen"),
        shuffle_screen_k_tol_pcm=pick(opts.shuffle_screen_k_tol_pcm, "shuffle_screen_k_tol_pcm", 300.0),
        enriched_u_feed=pick(opts.enriched_u_feed, "enriched_u_feed", "haleu"),
        search_reload=not opts.no_search,
        fixed_reload=bool(pick(opts.fixed_reload, "fixed_reload", False)),
        reload_tru_frac=mission.get("reload_tru_frac"),
        step_bias=bool(pick(opts.step_bias, "step_bias", True)),
        end_on_k=bool(pick(opts.end_on_k, "end_on_k", False)),
        min_cycle_days=pick(opts.min_cycle_days, "min_cycle_days", None),
        cooling_heat_kw=pick(opts.cooling_heat_kw, "cooling_heat_kw", None),
        turnaround_days=float(mission.get("turnaround_days", 45.0)),
        plant_t_per_year=float(mission.get("plant_t_per_year", 100.0)),
        k_target=pick(opts.k_target, "k_target", 1.005),
        k_max=pick(opts.k_max, "k_max", 1.010),
        max_step_days=opts.max_step_days,
        search_profile=opts.search_profile,
        search_model=opts.search_model,
        search_warm_start=opts.warm_start,
        warm_inactive=pick(opts.warm_inactive, "warm_inactive", 5),
        search_backend=pick(opts.search_backend, "search_backend", "cpu"),
        gpu_search_profile=pick(opts.gpu_search_profile, "gpu_search_profile", "gpu_search"),
        gpu_cards=opts.gpu_cards,
        pin_level=pin_level,
        axial_zones=n_zones,
        rod_program=rod_program,
        rod_bank=tuple(mission.get("rod_bank", ["control"])),
        rod_k_target=pick(opts.rod_k_target, "rod_k_target", 1.0),
        eoc_margin_check=not opts.no_eoc_margin and mission.get("eoc_margin_check", True),
        eoc_margin_pcm=pick(opts.eoc_margin_pcm, "eoc_margin_pcm", 200.0),
        stuck_rod_check=not opts.no_stuck_rod and mission.get("stuck_rod_check", True),
        stuck_rod_margin_pcm=pick(opts.stuck_rod_margin_pcm, "stuck_rod_margin_pcm", 1000.0),
        stuck_rod_eol_allowance_pcm=pick(opts.stuck_rod_eol_allowance_pcm, "stuck_rod_eol_allowance_pcm", 1500.0),
        reaction_rate_mode=rr_mode,
        flux_groups=flux_groups,
        flux_direct_nuclides=tuple(direct_nucs),
        flux_direct_reactions=tuple(opts.flux_direct_reactions.split(",") if opts.flux_direct_reactions
                                    else mission.get("flux_direct_reactions",
                                                     ["fission", "(n,gamma)", "(n,2n)"])),
        depletion_backend=dep_backend,
        gpu_deplete_profile=opts.gpu_deplete_profile,
        gpu_axial_profile=None if opts.gpu_axial_profile == "none" else opts.gpu_axial_profile,
        gpu_trim_eps=trim_eps,
        gpu_trim_searches=trim_searches,
        gpu_deplete_warm_inactive=pick(opts.gpu_deplete_warm_inactive, "gpu_deplete_warm_inactive", None),
        gpu_first_active=pick(opts.gpu_first_active, "gpu_first_active", None),
        seed=pick(opts.seed, "seed", None),
        gpu_strict=bool(pick(opts.gpu_strict, "gpu_strict", False)),
    )
    print(f"  mission: reload {cfg.reload_mode}, external feed {cfg.nfrc.external_feed}, "
          f"k target {cfg.k_target} (max {cfg.k_max})")
    runner = CycleRunner(loadout_path=opts.loadout, run_dir=run_dir, config=cfg)
    final_state = runner.run(n_cycles=opts.cycles, stop_at_equilibrium=not opts.no_stop)
    print(f"\nCompleted {len(final_state.cycle_records)} cycles.")
    print(f"State saved to: {runner._state_path}")

    if not opts.no_burnup_map:
        # Post-processing only: a failure here must not look like a failed run
        try:
            from fuel_cycle.burnup_map import plot_cycle, write_tables
            df, _ = write_tables(Path(run_dir))
            out = Path(run_dir) / "burnup"
            last = int(df.cycle.max())
            plot_cycle(df, last, out / f"cycle_{last:03d}_burnup.png")
            print(f"Burnup table and cycle-{last} map: {out}/")
        except Exception as exc:   # noqa: BLE001
            print(f"WARNING: burnup map failed ({exc}); run "
                  f"`python -m fuel_cycle.burnup_map {run_dir}` to retry")
