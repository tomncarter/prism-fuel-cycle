# fuel_cycle/gpu_deplete.py
"""
Depletion with the transport solves on the B60 GPUs (OpenMC 0.13 GPU fork via gpuq.py).

GPUCoupledOperator is OpenMC 0.15's CoupledOperator in hybrid flux mode (FluxCollapseHelper:
a multigroup flux per burnable material, collapsed with the pointwise cross sections in this
process, plus fission/(n,gamma)/... tallied directly for the main actinides).  Everything but
the transport stays 0.15: compositions, the CRAM solve, normalisation (fission-q), restarts,
the integrators (CECM, _FreshRestartCECM).  Each operator call instead

  1. exports the model with the current compositions (atom/b-cm, units "sum"), the model's
     own tallies, a MaterialFilter x EnergyFilter flux tally and a MaterialFilter tally of
     the direct reactions for the direct nuclides;
  2. runs it on a free card (fuel_cycle.gpu_transport.submit, tallies="cell"), starting from
     the previous solve's fission source (warm start) when there is one;
  3. reads the statepoint (format patched to 0.15), turns the direct-rate tally into rates
     per atom and hands both tallies' means to the helper in place of openmc.lib's.

The fork has no multiply_density=False and aborts on a tally nuclide no material contains, so
every burnable material carries the direct nuclides at least at DENSITY_FLOOR (atom/b-cm),
and the direct rates are divided by the densities written.  A GPU solve that can't run falls
back to openmc.lib.run() in this process (direct and flux tallies are the helper's own then).

Each beginning-of-step solve's statepoint is saved as openmc_simulation_n{step}.h5 like
CoupledOperator's, so CR, fission_by_assembly, shuffles and figures read them unchanged; it
lacks the mesh tallies (power_axial) the fork can't score.  For those, each beginning-of-step
GPU solve also gets an axial companion (axial_settings): the same exported 0.15 model with only
the power_axial tally, run by the `openmc` executable on this container's CPU in the background
(it overlaps the next GPU solve, CECM's corrector), warm-started from the GPU's fission source,
and saved as openmc_axial_n{step}.h5 next to it (plot_axial_power.axial_statepoint finds it).

Accuracy (2026-12-15, breakeven_k103, one 700-day cycle, CPU): pure flux mode overstates U238
capture by 9% (no unresolved-resonance self-shielding); hybrid with fission + (n,gamma) for
12 actinides matches direct within 0.3% in every tracked actinide except Np237 (+1.2%, U238
(n,2n) collapsed), hence (n,2n) in the default direct reactions.

A zero-source-rate call (the integrator's closing call when final_step=False: every step of a
rod-programme cycle but the last) runs no transport, so the write_bos_data after it is skipped:
it used to copy the corrector's (midpoint) statepoint as the next step's and run a CPU axial
companion on it that finalize() then waited for (~11 min per step on pins+z5), both overwritten
by the next step's own solve (found 2026-12-18 from jobq #35's log).

Nuclide trimming (trim_eps, off by default; fuel_cycle/nuclide_trim.py): each solve's transport
input drops, per material, the trace nuclides that together take <= trim_eps of its absorption and
of its total rate, ranked with the previous solve's flux (the first solve of an operator reads it
from workdir/last_statepoint.h5; without one nothing is trimmed).  Only the transport sees fewer
nuclides: CRAM and the flux collapse keep all of them, and the direct nuclides are never dropped.

Sub-phase timing: `timing` ({phase: seconds}) and `solves` (one dict per operator call) say where
the depletion time goes; cycle_runner writes them into timing.json (depletion_detail).
"""
from __future__ import annotations

import copy
import multiprocessing as mp
import os
import shutil
import subprocess
import time
from collections import defaultdict
from contextlib import contextmanager
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

import numpy as np
import openmc
import openmc.lib
from openmc.deplete import CoupledOperator
from openmc.deplete import abc as _abc, pool as _pool
from openmc.deplete.abc import OperatorResult
from openmc.deplete.helpers import FluxCollapseHelper
from uncertainties import ufloat

from fuel_cycle.gpu_transport import GPUUnavailable, submit
from fuel_cycle.seeds import set_lib_seed, set_seed

DIRECT_NUCLIDES = ("U234", "U235", "U236", "U238", "Np237", "Pu238", "Pu239", "Pu240",
                   "Pu241", "Pu242", "Am241", "Am243")
DIRECT_REACTIONS = ("fission", "(n,gamma)", "(n,2n)")
FLUX_GROUPS = "ECCO-1968"
DENSITY_FLOOR = 1.0e-20          # atom/b-cm: a direct nuclide absent from a material
FLUX_TALLY_ID = 9_000_001        # tally/filter ids far above the model's own
RATE_TALLY_ID = 9_000_002
MAT_FILTER_ID = 9_000_001
ENERGY_FILTER_ID = 9_000_002
AXIAL_TALLY = "power_axial"


def _workers() -> int:
    return len(os.sched_getaffinity(0))


# ---------------------------------------------------------------- flux collapse

_COLLAPSE: dict = {}        # (nuclides, MTs, temperature, groups) -> (n_nuc, n_rx, n_grp) matrix

# An axial companion still running when its operator finalizes (2026-12-21): handed over here
# instead of blocking finalize(), so it overlaps the next step's rod search, operator init and
# beginning-of-step GPU solve.  Collected when the next companion launches (one at a time), by
# collect_detached_axial() at cycle end, or at exit.  Before, every rod step's finalize waited
# for it (~13 min per cycle on pins+z5 untrimmed, growing as trimming shortens the GPU solves).
_DETACHED_AXIAL: Optional[tuple] = None


def _finish_axial(running: tuple) -> None:
    """Wait for a companion (Popen, run dir, output path, start time, log) and keep its statepoint."""
    proc, run, out, t0, log = running
    rc = proc.wait()
    log.close()
    sps = sorted(run.glob("statepoint.*.h5"))
    if rc != 0 or not sps:
        print(f"  WARNING: axial companion for {out.name} failed (exit {rc}); see {run / 'openmc.log'}")
        return
    os.replace(sps[-1], out)
    shutil.rmtree(run, ignore_errors=True)
    try:
        import h5py
        with h5py.File(out, "r") as h:
            ran = f"{float(h['runtime/total'][()]):.0f} s"
    except (OSError, KeyError):
        ran = "?"
    print(f"  [cpu] axial companion {out.name}: ran {ran}, ready {time.time() - t0:.0f} s after launch")


def collect_detached_axial() -> float:
    """Wait for a companion left running by a finalized operator; returns the seconds waited."""
    global _DETACHED_AXIAL
    if _DETACHED_AXIAL is None:
        return 0.0
    running, _DETACHED_AXIAL = _DETACHED_AXIAL, None
    t0 = time.time()
    _finish_axial(running)
    return time.time() - t0


import atexit  # noqa: E402
atexit.register(collect_detached_axial)
_BUILD: tuple = ()          # what _collapse_row needs, inherited by the forked workers


def _collapse_row(name: str) -> np.ndarray:
    """One nuclide's group-averaged cross sections, (n_rx, n_grp)."""
    mts, temp, energies = _BUILD
    nuc, n_grp = openmc.lib.nuclides[name], len(energies) - 1
    ones, one = np.ones(n_grp), np.ones(1)
    out = np.zeros((len(mts), n_grp))
    for j, mt in enumerate(mts):
        if nuc.collapse_rate(mt, temp, energies, ones) != 0.0:
            for g in range(n_grp):
                out[j, g] = nuc.collapse_rate(mt, temp, energies[g:g + 2], one)
    return out


def collapse_matrix(nuclides, mts, temp: float, energies: np.ndarray) -> np.ndarray:
    """
    Group-averaged cross sections W[nuclide, reaction, group] with rate = W @ flux: OpenMC's
    collapse_rate is linear in the flux, so one set serves every material and every step.  Built
    once per process and temperature, on all cores (2026-12-16, 553 nuclides x 1968 groups: 6 s,
    equal to collapse_rate within 3e-14; calling that for 960 materials took 110 s per solve).
    """
    global _BUILD
    key = (tuple(nuclides), tuple(mts), float(temp), energies.tobytes())
    if key not in _COLLAPSE:
        _BUILD = (list(mts), float(temp), energies)
        with mp.get_context("fork").Pool(_workers()) as pool:
            _COLLAPSE[key] = np.array(pool.map(_collapse_row, list(nuclides), chunksize=2))
    return _COLLAPSE[key]


# ---------------------------------------------------------------- Bateman solves

_BATEMAN: tuple = ()        # what _bateman needs, inherited by the forked workers


def _bateman(i: int) -> np.ndarray:
    func, chain, n, rates, yields, dt = _BATEMAN
    fy = yields[0] if len(yields) == 1 else yields[i]
    return func(chain.form_matrix(rates[i], fy), n[i], dt)


def parallel_deplete(func, chain, n, rates, dt, current_timestep=None, matrix_func=None,
                     transfer_rates=None, external_source_rates=None, *matrix_args):
    """openmc.deplete.pool.deplete with the depletion matrices formed in the workers too (it
    forms them one by one in the parent, then pickles them to the workers)."""
    global _BATEMAN
    if (matrix_func is not None or transfer_rates is not None or external_source_rates is not None
            or len(chain.fission_yields) not in (1, len(n))):
        return _pool.deplete(func, chain, n, rates, dt, current_timestep, matrix_func,
                             transfer_rates, external_source_rates, *matrix_args)
    _BATEMAN = (func, chain, n, rates, chain.fission_yields, dt)
    try:
        with mp.get_context("fork").Pool(_workers()) as pool:
            return pool.map(_bateman, range(len(n)), chunksize=4)
    finally:
        _BATEMAN = ()


class _InjectedFluxHelper(FluxCollapseHelper):
    """FluxCollapseHelper whose tally means can be set from outside (a GPU statepoint), and
    that collapses with collapse_matrix.  With nothing injected it reads openmc.lib's tallies
    as usual (CPU fallback)."""

    _inj_flux: Optional[np.ndarray] = None
    _inj_rates: Optional[np.ndarray] = None

    def inject(self, flux: Optional[np.ndarray], rates: Optional[np.ndarray]) -> None:
        self._inj_flux, self._inj_rates = flux, rates

    @property
    def flux_tally_means(self):
        return self._inj_flux if self._inj_flux is not None else super().flux_tally_means

    @property
    def rate_tally_means(self):
        return self._inj_rates if self._inj_rates is not None else super().rate_tally_means


    def get_material_rates(self, mat_index, nuc_index, react_index):
        energies = np.asarray(self._energies, dtype=float)
        n_mat, names = len(self._materials), list(self.nuclides)
        w = collapse_matrix(names, self._mts, self._materials[mat_index].temperature, energies)
        flux = self.flux_tally_means.reshape(n_mat, len(energies) - 1)[mat_index]
        rates = (w.reshape(-1, w.shape[2]) @ flux).reshape(w.shape[:2])
        if self._reactions_direct:
            direct = list(self._rate_tally.nuclides)
            tallied = self.rate_tally_means[mat_index].reshape(len(direct), len(self._reactions_direct))
            row = {n: a for a, n in enumerate(names)}
            for b, rx in enumerate(self._reactions_direct):
                if rx in self._scores:
                    for a, nuc in enumerate(direct):
                        if nuc in row:
                            rates[row[nuc], self._scores.index(rx)] = tallied[a, b]
        self._results_cache.fill(0.0)
        self._results_cache[np.ix_(list(nuc_index), list(react_index))] = rates
        return self._results_cache


class GPUCoupledOperator(CoupledOperator):
    """
    CoupledOperator (hybrid flux mode) whose transport runs on the GPU worker.

    gpu_settings: {"particles", "batches", "inactive"} for the GPU solves (the model's own
    settings are for the CPU fallback).  source_path: where the last solve's fission source is
    kept; a later solve (this operator or a new one on the same core: rod steps, resumes)
    starts from it with warm_inactive inactive batches.  workdir/spool: exported inputs and
    the gpuq spool.  cards: GPUs per solve.  axial_settings: {"particles", "batches", "inactive"} of the CPU axial
    companion run after each beginning-of-step GPU solve (None: no companion).  trim_eps:
    nuclide trimming of the transport input (module doc; None: off).
    """

    def __init__(self, model: openmc.Model, chain_file, *, gpu_settings: dict, spool: Path,
                 workdir: Path, source_path: Optional[Path] = None, warm_inactive: int = 5,
                 energies=None, direct_nuclides=DIRECT_NUCLIDES, direct_reactions=DIRECT_REACTIONS,
                 timeout_s: float = 4 * 3600, label: str = "", axial_settings: Optional[dict] = None,
                 cards: int = 1, trim_eps: Optional[float] = None,
                 trim_dump: Optional[Path] = None, draw_seed=None,
                 first_active: Optional[int] = None, **kwargs):
        if energies is None:
            from openmc.mgxs import GROUP_STRUCTURES
            energies = GROUP_STRUCTURES[FLUX_GROUPS]
        kwargs.update(reaction_rate_mode="flux",
                      reaction_rate_opts={"energies": list(energies), "nuclides": list(direct_nuclides),
                                          "reactions": list(direct_reactions)})
        super().__init__(model, chain_file, **kwargs)
        _abc.deplete = parallel_deplete      # what the integrators call
        self._rate_helper.__class__ = _InjectedFluxHelper    # same state, injectable means
        self._energies = np.asarray(energies, dtype=float)
        self._direct_nuclides = list(direct_nuclides)
        self._direct_reactions = list(direct_reactions)
        self.gpu_settings = dict(gpu_settings)
        self.spool, self.workdir = Path(spool).resolve(), Path(workdir).resolve()
        self.source_path = Path(source_path).resolve() if source_path else None
        self.warm_inactive = warm_inactive
        self.timeout_s, self.label, self.cards = timeout_s, label, cards
        self._last_statepoint: Optional[Path] = None   # None: last solve ran on the CPU
        self.backends: list[str] = []
        self.axial_settings = dict(axial_settings) if axial_settings else None
        self._axial_pending: Optional[Path] = None     # last GPU solve's inputs, trimmed to power_axial
        self._axial_running: Optional[tuple] = None    # (Popen, dir, output path, start time, log file)
        self._bos_stale = False                        # last call ran no transport (zero source rate)
        self.timing: dict = defaultdict(float)         # sub-phase -> wall seconds (see _timed)
        self.solves: list[dict] = []                   # per transport: where its wall time went
        self.trim_eps = trim_eps
        self.first_active = first_active    # active batches of a cold-started solve (a cycle's first); None: as the others
        self.draw_seed = draw_seed      # draw_seed(kind) -> a new recorded seed (fuel_cycle/seeds.py)
        self.trim_dump = trim_dump      # write each solve's dropped nuclides here (search trimming)
        self._trim_flux: Optional[dict] = None         # {material id: group flux} of the last GPU solve
        self._trim_stats: Optional[dict] = None        # this solve's trim summary (for self.solves)

    @contextmanager
    def _timed(self, phase: str, into: Optional[dict] = None):
        t0 = time.time()
        try:
            yield
        finally:
            dt = time.time() - t0
            self.timing[phase] += dt
            if into is not None:
                into[phase] = round(into.get(phase, 0.0) + dt, 2)

    # ------------------------------------------------------------ inputs

    def _materials_xml(self, path: Path) -> dict:
        """Write materials.xml with the current compositions; return {mat id: {nuc: atom/b-cm}}
        of the burnable materials as written."""
        tree = ET.parse(path)
        by_id = {m.get("id"): m for m in tree.getroot().iter("material")}
        all_dens = {}
        for mat in self.local_mats:
            dens = {}
            for nuc in self.number.nuclides:
                if nuc in self.nuclides_with_data:
                    val = 1.0e-24 * self.number.get_atom_density(mat, nuc)
                    if val > 0.0:
                        dens[nuc] = val
            all_dens[str(mat)] = dens
        keep = self._trim_keep(all_dens) if getattr(self, "trim_eps", None) else None
        written = {}
        for mat in self.local_mats:
            el = by_id[str(mat)]
            for child in list(el):
                if child.tag in ("nuclide", "element", "density", "macroscopic"):
                    el.remove(child)
            dens = all_dens[str(mat)]
            if keep is not None:
                dens = {n: v for n, v in dens.items() if n in keep[str(mat)]}
            for nuc in self._direct_nuclides:
                if dens.get(nuc, 0.0) < DENSITY_FLOOR:
                    dens[nuc] = DENSITY_FLOOR
            ET.SubElement(el, "density", units="sum")
            for nuc, val in dens.items():
                ET.SubElement(el, "nuclide", name=nuc, ao=f"{val:.10e}")
            written[str(mat)] = dens
        tree.write(path, xml_declaration=True, encoding="utf-8")
        return written

    def _trim_keep(self, dens: dict) -> Optional[dict]:
        """{material id: nuclides kept} at trim_eps, or None (trimming off, or no flux yet)."""
        if not self.trim_eps:
            return None
        if self._trim_flux is None:
            self._trim_flux = self._load_trim_flux(self.workdir / "last_statepoint.h5")
        if not self._trim_flux:
            print("  nuclide trim: no previous flux for this core yet; this solve is untrimmed")
            return None
        from fuel_cycle.nuclide_trim import keep_sets
        t0 = time.time()
        temps = {m: openmc.lib.materials[int(m)].temperature for m in dens}
        keep = keep_sets(dens, self._trim_flux, list(self._rate_helper.nuclides), temps,
                         self._energies, self.trim_eps, self._direct_nuclides)
        if getattr(self, "trim_dump", None):
            from fuel_cycle.nuclide_trim import write_dropped
            write_dropped(self.trim_dump, dens, keep, {m: openmc.lib.materials[int(m)].name for m in dens})
        full = np.mean([len(d) for d in dens.values()])
        kept = np.mean([len(k) for k in keep.values()])
        self._trim_stats = {"trim_eps": self.trim_eps, "nuclides_full": round(float(full), 1),
                            "nuclides_kept": round(float(kept), 1), "trim_s": round(time.time() - t0, 2)}
        print(f"  nuclide trim eps {self.trim_eps:g}: {full:.0f} -> {kept:.0f} nuclides per material"
              f" ({time.time() - t0:.1f} s)")
        return keep

    def _load_trim_flux(self, sp_path: Path) -> dict:
        """{material id: group flux} from a GPU statepoint's flux tally ({} if none fits)."""
        if not sp_path.exists():
            return {}
        try:
            with openmc.StatePoint(str(sp_path), autolink=False) as sp:
                t = sp.tallies[FLUX_TALLY_ID]
                mids = [str(int(b)) for b in t.filters[0].bins]
                n_grp = len(t.filters[1].values) - 1
                if n_grp != len(self._energies) - 1:
                    return {}
                flux = t.mean.reshape(len(mids), n_grp)
        except (KeyError, OSError, ValueError) as e:
            print(f"  nuclide trim: can't read the flux in {sp_path.name} ({e})")
            return {}
        return {m: flux[i].copy() for i, m in enumerate(mids)}

    def _tallies_xml(self, path: Path) -> None:
        """Append the flux and direct-rate tallies (burnable materials in helper order)."""
        root = ET.parse(path).getroot() if path.exists() else ET.Element("tallies")
        mats = " ".join(str(m) for m in self.burnable_mats)
        ET.SubElement(root, "filter", id=str(MAT_FILTER_ID), type="material").append(_text("bins", mats))
        ET.SubElement(root, "filter", id=str(ENERGY_FILTER_ID), type="energy").append(
            _text("bins", " ".join(f"{e:.8e}" for e in self._energies)))
        t = ET.SubElement(root, "tally", id=str(FLUX_TALLY_ID), name="gpu_deplete_flux")
        for tag, val in (("filters", f"{MAT_FILTER_ID} {ENERGY_FILTER_ID}"), ("scores", "flux"),
                         ("estimator", "tracklength")):
            t.append(_text(tag, val))
        t = ET.SubElement(root, "tally", id=str(RATE_TALLY_ID), name="gpu_deplete_rates")
        for tag, val in (("filters", str(MAT_FILTER_ID)), ("nuclides", " ".join(self._direct_nuclides)),
                         ("scores", " ".join(self._direct_reactions)), ("estimator", "tracklength")):
            t.append(_text(tag, val))
        ET.ElementTree(root).write(path, xml_declaration=True, encoding="utf-8")

    def _new_seed(self, kind: str) -> Optional[int]:
        draw = getattr(self, "draw_seed", None)
        return draw(kind) if draw else None

    def _settings_xml(self, path: Path, warm: bool, seed: Optional[int] = None) -> None:
        tree = ET.parse(path)
        s = tree.getroot()
        g = self.gpu_settings
        inactive = min(self.warm_inactive, g["inactive"]) if warm else g["inactive"]
        active = g["batches"] - g["inactive"]
        if not warm and getattr(self, "first_active", None):
            active = self.first_active
        batches = active + inactive
        for tag, val in (("particles", g["particles"]), ("batches", batches), ("inactive", inactive)):
            el = s.find(tag)
            if el is None:
                el = ET.SubElement(s, tag)
            el.text = str(val)
        for el in s.findall("state_point"):         # the model's is at its own last batch
            s.remove(el)
        sp = ET.SubElement(s, "state_point")
        ET.SubElement(sp, "batches").text = str(batches)
        out = s.find("output")
        if out is None:
            out = ET.SubElement(s, "output")
        for el in out.findall("tallies"):
            out.remove(el)
        ET.SubElement(out, "tallies").text = "false"   # tallies.out: ~50 MB of text per solve
        if warm:
            for src in s.findall("source"):
                s.remove(src)
            ET.SubElement(s, "source", type="file", file=str(self.source_path))
        set_seed(s, seed)
        tree.write(path, xml_declaration=True, encoding="utf-8")

    # ------------------------------------------------------------ transport

    def _gpu_solve(self) -> Optional[tuple]:
        """Run the current state on a GPU; return (keff, statepoint path) or None (CPU fallback)."""
        n = self._n_calls
        rec = {"call": n}
        self.solves.append(rec)
        xml = self.workdir / f"gpu_step_{n:03d}"
        self._trim_stats = None
        with self._timed("export", rec):
            if xml.exists():
                shutil.rmtree(xml)
            self.model.export_to_xml(directory=str(xml))
            written = self._materials_xml(xml / "materials.xml")
        with self._timed("axial_prepare", rec):
            self._axial_pending = self._prepare_axial(xml)
        with self._timed("export", rec):
            self._tallies_xml(xml / "tallies.xml")
            warm = self.source_path is not None and self.source_path.exists()
            rec["seed"] = self._new_seed("depletion")
            self._settings_xml(xml / "settings.xml", warm, rec["seed"])
        if self._trim_stats:
            rec.update(self._trim_stats)
        sp_path = xml / "statepoint.h5"
        t_submit = time.time()
        try:
            res = submit(xml, self.spool, source=self.source_path if warm else None,
                         source_out=self.source_path, timeout_s=self.timeout_s, label=self.label,
                         tallies="cell", statepoint_out=sp_path, cards=self.cards)
        except GPUUnavailable as e:
            self.timing["gpu_failed"] += time.time() - t_submit
            rec["gpu_failed"] = round(time.time() - t_submit, 2)
            print(f"  WARNING: GPU depletion transport unavailable ({e}); running it on the CPU")
            self._discard_axial()      # the CPU statepoint has power_axial itself
            return None
        self._split_submit(res, time.time() - t_submit, rec)
        with self._timed("inject", rec):
            self._inject(sp_path, written)
            kept = self.workdir / "last_statepoint.h5"     # for write_bos_data; the rest is scratch
            os.replace(sp_path, kept)
            shutil.rmtree(xml, ignore_errors=True)
        rec.update(warm=warm, card=res["card"])
        self.backends.append(f"gpu:{res['card']}" + (" (warm)" if warm else ""))
        print(f"  [gpu {res['card']}] k = {res['k']:.5f} ± {res['k_sd']:.5f}"
              f"{' (warm start)' if warm else ''}, {res.get('wall_s')} s"
              f" [export {rec.get('export', 0):.0f} s, spool {rec.get('gpu_prepare', 0):.0f} s,"
              f" queue {rec.get('gpu_queue', 0):.0f} s, container {rec.get('gpu_container', 0):.0f} s,"
              f" convert {rec.get('gpu_convert', 0):.0f} s]")
        return ufloat(res["k"], res["k_sd"]), kept

    def _split_submit(self, res: dict, total: float, rec: dict) -> None:
        """Split submit()'s wall time: gpu_prepare (spool conversion), gpu_queue (waiting for a
        card + result polling), gpu_container (docker/MPI start and teardown around the fork's own
        run), gpu_transport (the fork's Total time elapsed), gpu_convert (back to 0.15)."""
        t = res.get("timing") or {}
        wait = float(t.get("wait_s", total))
        wall = float(res.get("wall_s") or wait)           # gpuq: claim -> finish
        elapsed = float(res.get("elapsed_s") or wall)     # the fork's own run
        parts = {"gpu_prepare": float(t.get("prepare_s", 0.0)),
                 "gpu_queue": max(wait - wall, 0.0),
                 "gpu_container": max(wall - elapsed, 0.0),
                 "gpu_transport": elapsed,
                 "gpu_convert": float(t.get("convert_s", 0.0))}
        parts["gpu_other"] = max(total - sum(parts.values()), 0.0)
        for k, v in parts.items():
            self.timing[k] += v
            rec[k] = round(v, 2)

    def _inject(self, sp_path: Path, written: dict) -> None:
        """Flux and direct-rate tally means from a GPU statepoint into the rate helper."""
        helper = self._rate_helper
        n_mat, n_grp = len(self.burnable_mats), len(self._energies) - 1
        with openmc.StatePoint(str(sp_path), autolink=False) as sp:
            flux = sp.tallies[FLUX_TALLY_ID].mean.reshape(n_mat * n_grp)
            rt = sp.tallies[RATE_TALLY_ID]
            rates = rt.mean.reshape(n_mat, len(rt.nuclides), len(rt.scores))
            tally_nucs, tally_scores = list(rt.nuclides), list(rt.scores)
        # the helper indexes its rate means by its own openmc.lib tally's nuclide order
        nucs = list(helper._rate_tally.nuclides)
        rxs = list(helper._reactions_direct)
        out = np.zeros((n_mat, len(nucs) * len(rxs)))
        for i, mat in enumerate(self.burnable_mats):
            dens = written[str(mat)]
            for a, nuc in enumerate(nucs):
                for b, rx in enumerate(rxs):
                    val = rates[i, tally_nucs.index(nuc), tally_scores.index(rx)]
                    out[i, a * len(rxs) + b] = val / dens[nuc]     # per atom, as multiply_density=False
        helper.inject(flux, out)
        if getattr(self, "trim_eps", None):
            f2 = flux.reshape(n_mat, n_grp)
            self._trim_flux = {str(m): f2[i].copy() for i, m in enumerate(self.burnable_mats)}

    def __call__(self, vec, source_rate):
        if source_rate == 0.0:
            self._bos_stale = True                      # nothing to write for the next step
            return super().__call__(vec, source_rate)   # zero rates, no transport
        self._bos_stale = False
        with self._timed("update_materials"):
            self._update_materials_and_nuclides(vec)
        solved = self._gpu_solve()
        if solved is None:
            self._rate_helper.inject(None, None)
            self._last_statepoint = None
            self.backends.append("cpu")
            with self._timed("cpu_fallback"):
                set_lib_seed(self._new_seed("depletion_cpu"))
                return super().__call__(vec, source_rate)   # openmc.lib.run(), helper reads its tallies
        keff, self._last_statepoint = solved
        t0 = time.time()
        with self._timed("rate_collapse", self.solves[-1]):
            rates = self._calculate_reaction_rates(source_rate)
        print(f"  [cpu] reaction rates collapsed in {time.time() - t0:.1f} s")
        self._rate_helper.inject(None, None)
        self._n_calls += 1
        return copy.deepcopy(OperatorResult(keff, rates))

    def write_bos_data(self, step):
        """The beginning-of-step statepoint, as CoupledOperator names it (+ its axial companion)."""
        if self._bos_stale:
            # closing call of a non-final step: no solve at this state; the next step's own
            # beginning-of-step solve writes openmc_simulation_n{step}.h5 (and its companion)
            return
        if self._last_statepoint is None:
            return CoupledOperator.write_bos_data(step)
        with self._timed("bos_write"):
            shutil.copyfile(self._last_statepoint, f"openmc_simulation_n{step}.h5")
        self._launch_axial(step)

    def finalize(self):
        global _DETACHED_AXIAL
        if self._axial_running is not None:      # don't wait: see _DETACHED_AXIAL
            if _DETACHED_AXIAL is not None:
                with self._timed("axial_wait"):
                    collect_detached_axial()
            _DETACHED_AXIAL, self._axial_running = self._axial_running, None
        self._discard_axial()
        return super().finalize()

    def timing_summary(self) -> dict:
        """{"phases": {sub-phase: s}, "solves": [...]} for timing.json."""
        return {"phases": {k: round(v, 1) for k, v in self.timing.items()}, "solves": self.solves}

    # ------------------------------------------------------------ axial companion

    def _prepare_axial(self, xml: Path) -> Optional[Path]:
        """Copy the exported 0.15 inputs (current compositions) with only the power_axial tally."""
        self._discard_axial()
        if not self.axial_settings:
            return None
        root = ET.parse(xml / "tallies.xml").getroot() if (xml / "tallies.xml").exists() else None
        tally = None if root is None else next(
            (t for t in root.iter("tally") if t.get("name") == AXIAL_TALLY), None)
        if tally is None:
            return None
        fids = set((tally.findtext("filters") or "").split())
        filters = [f for f in root.iter("filter") if f.get("id") in fids]
        mids = {f.findtext("bins").strip() for f in filters if f.get("type") == "mesh"}
        meshes = [m for m in root.iter("mesh") if m.get("id") in mids]
        out = self.workdir / "axial_pending"
        out.mkdir(parents=True)
        for name in ("geometry.xml", "materials.xml", "settings.xml"):
            shutil.copyfile(xml / name, out / name)
        new = ET.Element("tallies")
        new.extend(meshes + filters + [tally])
        ET.ElementTree(new).write(out / "tallies.xml", xml_declaration=True, encoding="utf-8")
        return out

    def _axial_settings_xml(self, path: Path, source: Optional[Path], seed: Optional[int] = None) -> None:
        tree = ET.parse(path)
        s = tree.getroot()
        a = self.axial_settings
        inactive = min(self.warm_inactive, a["inactive"]) if source else a["inactive"]
        batches = a["batches"] - a["inactive"] + inactive
        for tag, val in (("particles", a["particles"]), ("batches", batches), ("inactive", inactive)):
            el = s.find(tag)
            if el is None:
                el = ET.SubElement(s, tag)
            el.text = str(val)
        for el in s.findall("state_point") + s.findall("output"):
            s.remove(el)
        ET.SubElement(ET.SubElement(s, "state_point"), "batches").text = str(batches)
        out = ET.SubElement(s, "output")
        ET.SubElement(out, "summary").text = "false"
        ET.SubElement(out, "tallies").text = "false"
        if source:
            for src in s.findall("source"):
                s.remove(src)
            ET.SubElement(s, "source", type="file", file=str(source))
        set_seed(s, seed)
        tree.write(path, xml_declaration=True, encoding="utf-8")

    def _launch_axial(self, step: int) -> None:
        """Start the companion for the solve just written as step `step` (cwd: output dir)."""
        with self._timed("axial_wait"):        # one at a time, a finalized operator's too
            collect_detached_axial()
        self._collect_axial()
        pending, self._axial_pending = self._axial_pending, None
        if pending is None:
            return
        run = self.workdir / f"axial_n{step:03d}"
        if run.exists():
            shutil.rmtree(run)
        t_launch = time.time()
        os.replace(pending, run)
        source = None
        if self.source_path is not None and self.source_path.exists():
            source = run / "source.h5"         # the next GPU solve overwrites source_path
            shutil.copyfile(self.source_path, source)
        self._axial_settings_xml(run / "settings.xml", source, self._new_seed("axial"))
        log = open(run / "openmc.log", "w")
        proc = subprocess.Popen(["openmc"], cwd=run, stdout=log, stderr=subprocess.STDOUT)
        self.timing["axial_launch"] += time.time() - t_launch
        self._axial_running = (proc, run, Path.cwd() / f"openmc_axial_n{step}.h5", time.time(), log)

    def _collect_axial(self) -> None:
        if self._axial_running is None:
            return
        running, self._axial_running = self._axial_running, None
        with self._timed("axial_wait"):      # blocking: the companion outlived what it overlapped
            _finish_axial(running)

    def _discard_axial(self) -> None:
        if self._axial_pending is not None:
            shutil.rmtree(self._axial_pending, ignore_errors=True)
            self._axial_pending = None
        stale = self.workdir / "axial_pending"
        if stale.exists():
            shutil.rmtree(stale, ignore_errors=True)


def _text(tag: str, text: str) -> ET.Element:
    el = ET.Element(tag)
    el.text = text
    return el
