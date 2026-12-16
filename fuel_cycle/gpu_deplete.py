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
lacks the mesh tallies (power_axial) the fork can't score.

Accuracy (2026-12-15, breakeven_k103, one 700-day cycle, CPU): pure flux mode overstates U238
capture by 9% (no unresolved-resonance self-shielding); hybrid with fission + (n,gamma) for
12 actinides matches direct within 0.3% in every tracked actinide except Np237 (+1.2%, U238
(n,2n) collapsed), hence (n,2n) in the default direct reactions.
"""
from __future__ import annotations

import copy
import os
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

import numpy as np
import openmc
import openmc.lib
from openmc.deplete import CoupledOperator
from openmc.deplete.abc import OperatorResult
from openmc.deplete.helpers import FluxCollapseHelper
from uncertainties import ufloat

from fuel_cycle.gpu_transport import GPUUnavailable, submit

DIRECT_NUCLIDES = ("U234", "U235", "U236", "U238", "Np237", "Pu238", "Pu239", "Pu240",
                   "Pu241", "Pu242", "Am241", "Am243")
DIRECT_REACTIONS = ("fission", "(n,gamma)", "(n,2n)")
FLUX_GROUPS = "ECCO-1968"
DENSITY_FLOOR = 1.0e-20          # atom/b-cm: a direct nuclide absent from a material
FLUX_TALLY_ID = 9_000_001        # tally/filter ids far above the model's own
RATE_TALLY_ID = 9_000_002
MAT_FILTER_ID = 9_000_001
ENERGY_FILTER_ID = 9_000_002


class _InjectedFluxHelper(FluxCollapseHelper):
    """FluxCollapseHelper whose tally means can be set from outside (a GPU statepoint).
    With nothing injected it reads openmc.lib's tallies as usual (CPU fallback)."""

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


class GPUCoupledOperator(CoupledOperator):
    """
    CoupledOperator (hybrid flux mode) whose transport runs on the GPU worker.

    gpu_settings: {"particles", "batches", "inactive"} for the GPU solves (the model's own
    settings are for the CPU fallback).  source_path: where the last solve's fission source is
    kept; a later solve (this operator or a new one on the same core: rod steps, resumes)
    starts from it with warm_inactive inactive batches.  workdir/spool: exported inputs and
    the gpuq spool.
    """

    def __init__(self, model: openmc.Model, chain_file, *, gpu_settings: dict, spool: Path,
                 workdir: Path, source_path: Optional[Path] = None, warm_inactive: int = 5,
                 energies=None, direct_nuclides=DIRECT_NUCLIDES, direct_reactions=DIRECT_REACTIONS,
                 timeout_s: float = 4 * 3600, label: str = "", **kwargs):
        if energies is None:
            from openmc.mgxs import GROUP_STRUCTURES
            energies = GROUP_STRUCTURES[FLUX_GROUPS]
        kwargs.update(reaction_rate_mode="flux",
                      reaction_rate_opts={"energies": list(energies), "nuclides": list(direct_nuclides),
                                          "reactions": list(direct_reactions)})
        super().__init__(model, chain_file, **kwargs)
        self._rate_helper.__class__ = _InjectedFluxHelper    # same state, injectable means
        self._energies = np.asarray(energies, dtype=float)
        self._direct_nuclides = list(direct_nuclides)
        self._direct_reactions = list(direct_reactions)
        self.gpu_settings = dict(gpu_settings)
        self.spool, self.workdir = Path(spool).resolve(), Path(workdir).resolve()
        self.source_path = Path(source_path).resolve() if source_path else None
        self.warm_inactive = warm_inactive
        self.timeout_s, self.label = timeout_s, label
        self._last_statepoint: Optional[Path] = None   # None: last solve ran on the CPU
        self.backends: list[str] = []

    # ------------------------------------------------------------ inputs

    def _materials_xml(self, path: Path) -> dict:
        """Write materials.xml with the current compositions; return {mat id: {nuc: atom/b-cm}}
        of the burnable materials as written."""
        tree = ET.parse(path)
        by_id = {m.get("id"): m for m in tree.getroot().iter("material")}
        written = {}
        for mat in self.local_mats:
            el = by_id[str(mat)]
            for child in list(el):
                if child.tag in ("nuclide", "element", "density", "macroscopic"):
                    el.remove(child)
            dens = {}
            for nuc in self.number.nuclides:
                if nuc in self.nuclides_with_data:
                    val = 1.0e-24 * self.number.get_atom_density(mat, nuc)
                    if val > 0.0:
                        dens[nuc] = val
            for nuc in self._direct_nuclides:
                if dens.get(nuc, 0.0) < DENSITY_FLOOR:
                    dens[nuc] = DENSITY_FLOOR
            ET.SubElement(el, "density", units="sum")
            for nuc, val in dens.items():
                ET.SubElement(el, "nuclide", name=nuc, ao=f"{val:.10e}")
            written[str(mat)] = dens
        tree.write(path, xml_declaration=True, encoding="utf-8")
        return written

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

    def _settings_xml(self, path: Path, warm: bool) -> None:
        tree = ET.parse(path)
        s = tree.getroot()
        g = self.gpu_settings
        inactive = min(self.warm_inactive, g["inactive"]) if warm else g["inactive"]
        batches = g["batches"] - g["inactive"] + inactive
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
        tree.write(path, xml_declaration=True, encoding="utf-8")

    # ------------------------------------------------------------ transport

    def _gpu_solve(self) -> Optional[tuple]:
        """Run the current state on a GPU; return (keff, statepoint path) or None (CPU fallback)."""
        n = self._n_calls
        xml = self.workdir / f"gpu_step_{n:03d}"
        if xml.exists():
            shutil.rmtree(xml)
        self.model.export_to_xml(directory=str(xml))
        written = self._materials_xml(xml / "materials.xml")
        self._tallies_xml(xml / "tallies.xml")
        warm = self.source_path is not None and self.source_path.exists()
        self._settings_xml(xml / "settings.xml", warm)
        sp_path = xml / "statepoint.h5"
        try:
            res = submit(xml, self.spool, source=self.source_path if warm else None,
                         source_out=self.source_path, timeout_s=self.timeout_s, label=self.label,
                         tallies="cell", statepoint_out=sp_path)
        except GPUUnavailable as e:
            print(f"  WARNING: GPU depletion transport unavailable ({e}); running it on the CPU")
            return None
        self._inject(sp_path, written)
        kept = self.workdir / "last_statepoint.h5"     # for write_bos_data; the rest is scratch
        os.replace(sp_path, kept)
        shutil.rmtree(xml, ignore_errors=True)
        self.backends.append(f"gpu:{res['card']}" + (" (warm)" if warm else ""))
        print(f"  [gpu {res['card']}] k = {res['k']:.5f} ± {res['k_sd']:.5f}"
              f"{' (warm start)' if warm else ''}, {res.get('wall_s')} s")
        return ufloat(res["k"], res["k_sd"]), kept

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

    def __call__(self, vec, source_rate):
        if source_rate == 0.0:
            return super().__call__(vec, source_rate)   # zero rates, no transport
        self._update_materials_and_nuclides(vec)
        solved = self._gpu_solve()
        if solved is None:
            self._rate_helper.inject(None, None)
            self._last_statepoint = None
            self.backends.append("cpu")
            return super().__call__(vec, source_rate)   # openmc.lib.run(), helper reads its tallies
        keff, self._last_statepoint = solved
        rates = self._calculate_reaction_rates(source_rate)
        self._rate_helper.inject(None, None)
        self._n_calls += 1
        return copy.deepcopy(OperatorResult(keff, rates))

    def write_bos_data(self, step):
        """The beginning-of-step statepoint, as CoupledOperator names it."""
        if self._last_statepoint is None:
            return CoupledOperator.write_bos_data(step)
        shutil.copyfile(self._last_statepoint, f"openmc_simulation_n{step}.h5")


def _text(tag: str, text: str) -> ET.Element:
    el = ET.Element(tag)
    el.text = text
    return el
