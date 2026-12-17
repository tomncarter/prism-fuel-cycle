# GPU transport and depletion: status

As of 2026-12-16. Numbers marked *projected* were not measured directly.

## Summary

| Use | Status | Result |
|---|---|---|
| k searches (reload, rods, loading, rod worth) | In use: `--search-backend gpu`, `--backend gpu` | About 255 s per search on a depleted core, no failures |
| Depletion, smeared core | Working, validated for one cycle: `--depletion-backend gpu` | About 8 min per solve; matches CPU direct except Np237 (+1.3%) |
| Depletion with the rod programme | Ran 3 cycles (jobq #30) | 87 depletion solves and 101 searches, no CPU fallbacks, 21.4 h |
| Depletion, pin level | One-step smoke test passed; first 3-cycle run is jobq #35, started 2026-12-16 | See [Pin level](#pin-level-on-two-cards) |
| Two cards per solve: `--gpu-cards 2` | In use in jobq #35 | Same answer as one card, 1.73× faster in active batches |
| `power_axial` in GPU depletion runs | Smoke-tested only | Comes from a CPU companion run, see [Open items](#open-items) |

"CPU node" means one NUMA node of the server with 44 threads.

## How it works

- **Hardware:** two Intel Arc Pro B60s (24 GB), one per NUMA node: `0000:79:00.0` on node 0 and
  `0000:a8:00.0` on node 1. They need the 32 GiB Resizable BAR, which comes from the patched UEFI; a BIOS
  update or reset may undo it. A separate RTX 3090 machine is used for benchmarks only.
- **Code:** ExaSMR's OpenMP-offload fork of OpenMC (0.13.0-dev, commit `022ae9dc0`), in the image
  `prism-openmc-gpu:intel` (`Dockerfile.gpu-intel`). It only does transport. Model building, depletion
  (CRAM), normalisation and restarts stay in OpenMC 0.15.3.
- **Worker:** `gpuq.py` runs on the host as the user service `prism-gpuq`. The cycle runner writes a job to
  `runs/<run>/gpu_spool/<job>/`, the worker runs it on a free card, and the result
  comes back as `result.json`. If the worker is down or a job fails, the solve runs on the CPU. With `--gpu-cards 2` a
  solve takes both cards (one MPI rank each, image `prism-openmc-gpu:intel-mpi`). Jobs run strictly in
  order, so a one-card job behind a two-card job waits for it.
- **Depletion:** `fuel_cycle/gpu_deplete.py` uses hybrid flux mode (next section), because the fork
  can't tally rates for every nuclide in the depletion chain.

```bash
python3 gpuq.py status                    # cards, heartbeat, jobs
systemctl --user status prism-gpuq        # the worker; log in logs/gpuq.log
./run_openmc.sh python -m fuel_cycle.cycle_runner core_loadouts/prism_breakeven_k103_rods.json \
    --profile burnup --search-backend gpu --depletion-backend gpu
python3 gpu_bench.py summary              # transport benchmark table
```

## Depletion reaction-rate modes

- **Direct** (CPU default): every reaction of every nuclide is tallied during transport.
- **Pure flux:** a 1968-group flux is tallied per material and collapsed with the cross sections
  afterwards. It misses unresolved-resonance self-shielding. **Do not use it for these cores.**
- **Hybrid:** flux mode, but the main reactions of 12 actinides (U234–U236, U238, Np237, Pu238–Pu242,
  Am241, Am243) are tallied directly. The CPU test tallied fission and (n,γ); the GPU run added (n,2n).

### Accuracy

One 700-day cycle of `prism_breakeven_k103` (smeared), 14 steps, 29 transport solves, compared with
CPU direct. Runs: `runs/rrtest_direct`, `rrtest_flux`, `rrtest_hybrid`, `rrtest_gpu`.

| | CPU pure flux | CPU hybrid | GPU hybrid |
|---|---|---|---|
| k at end of cycle, pcm | +1715 | +657 | +163 |
| k difference averaged over steps, pcm | +659 | +65 | +13 |
| RMS difference per step, in σ | 4.1 | 1.4 | 0.9 |
| U238 consumed | +8.9% | +0.3% | +0.2% |
| Pu239 at end of cycle | +4.3% | +0.16% | +0.08% |
| Pu240, Pu241, Pu242, Am241 | up to +0.6% | within 0.04% | within 0.02% |
| Pu238 | −0.9% | +0.3% | +0.3% |
| Am243 | −0.5% | +0.1% | −0.2% |
| U234 / U236 | +1.1% / −0.7% | +0.8% / +0.6% | +0.7% / +0.3% |
| Cm244 | −2.6% | −0.3% | −0.6% |
| Np237 | +2.3% | +1.2% | +1.3% |

The CPU runs used the `cycle` profile (200k active histories per solve), so their k has σ of about
110–200 pcm per step. The hybrid's +657 pcm at the last step is about 4σ, but the other steps scatter
around zero and the inventories agree, so it looks like noise. The GPU run used 5M active histories.

### Speed

**CPU hybrid against CPU direct was measured**, on the same node and the same core at the `cycle` profile:

| Per solve, depleted fuel | Direct | Hybrid | Hybrid gain |
|---|---|---|---|
| Transport time | 140 s | 79 s | 1.8× |
| Active batches, histories/s | 1,970 | 3,750 | 1.9× |
| Inactive batches, histories/s | 2,620 | 4,000 | 1.5× |
| Whole cycle, wall time | 83 min | 72 min | 1.15× |

The whole-cycle gain is small because hybrid spends about 40 s more per solve outside transport. That
cost should matter much less at `burnup` statistics, where transport dominates, but hybrid has not been
timed on the CPU there.

**GPU hybrid** (one B60, `gpu_burnup` profile, 500k histories per batch, 5M active histories per solve):

| Solve | Time | Histories/s, inactive / active |
|---|---|---|
| Fresh fuel, cold start (20 inactive batches) | 131 s | 148,000 / 85,000 |
| Depleted fuel, warm start (5 inactive batches) | 480–500 s | 21,000 / 15,000–15,700 |
| Depleted fuel, cold start (20 inactive batches) | 790 s | 23,000 / 16,300 |

About 38 s of each depleted solve is spent loading cross sections. The validation cycle took 4.4 h, of
which 3.8 h was GPU solves.

**GPU against CPU at equal active histories** (5M, depleted smeared core). The CPU times are *projected*
from the `cycle`-profile rates above:

| CPU case | CPU time per solve | One B60 (~480 s) is faster by |
|---|---|---|
| Direct, 50 inactive batches (`burnup` profile today) | ~74 min | ~9× |
| Hybrid, 50 inactive batches | ~43 min | ~5× |
| Hybrid, warm-started with 5 inactive batches | ~24 min | ~3× |

So of the 9×, only about 3× is the card itself; the rest comes from hybrid mode and the warm start, which
the CPU could use too. Transport without tallies gives the same 3× (`t2dep` below). The CPU projections may
be too slow, since they come from 5k-history batches: CPU direct solves at the `burnup` profile on the larger
*pin-level* models took a median of 55–64 min. CPU depletion has no warm start today.

### Pin level on two cards

Breakeven core with rods, pins and 5 axial zones: 960 depletable materials of ~540 nuclides, part-way through
job 31's first cycle, with the depletion tallies and 500k histories per batch (2026-12-16).

| | One B60 | Two B60s | CPU node (job 31, direct mode) |
|---|---|---|---|
| Inactive, histories/s | 7,600 | 12,700 | 3,550 |
| Active, histories/s | 5,900 | 10,100 | 2,000 |
| `burnup`-size solve (5M active), warm | ~21 min (projected) | ~13 min (projected) | ~64 min (measured, cold) |

k and every tally bin were identical on one card and two. One card used about 9 of its 24 GB.

The CPU work between solves used to leave the cards idle for about 6 minutes at this size. Two steps now
use every core (`fuel_cycle/gpu_deplete.py`), checked against stock OpenMC on this core:

| Step, 960 materials | Stock | Now | Agreement |
|---|---|---|---|
| Flux collapse: cross sections averaged per group once, then a matrix product | 170 s | 2 s | 2e-14 |
| Depletion solve: matrices also built in the worker processes | 144 s | 56 s | identical |

Both times are scaled from a subset of the materials. In the smoke test the gap fell to about 90 s.
Projected time for jobq #35 is about 28 h for 3 cycles.

## Transport benchmarks

`gpu_bench.py`, speed in active batches relative to one CPU node:

| Case | B60 | RTX 3090 | B60 k − CPU, pcm |
|---|---|---|---|
| `t1` Tier-1 smeared, fresh | 0.92× | 1.34× | +51 (1.4σ) |
| `t2` one material per assembly, fresh | 0.93× | 1.22× | +44 (1.3σ) |
| `t2rods` with pinned absorbers, fresh | 0.93× | 1.20× | −16 (0.3σ) |
| `t3pins` pin level, 5 axial zones, fresh | 0.65× | 1.03× | +24 (0.6σ) |
| `t2dep` depleted core, no tallies | 3.0× | — | −15 (0.3σ) |

- **Depleted fuel is where the GPU wins.** With ~535 nuclides per material, cross-section lookups dominate.
- **The current B60 image is faster than the fresh-fuel rows show.** They were run before the SIMD16 build,
  which added about 10% in active batches on `t1`.
- **Batches must be large.** On the depleted core the gain is 3.0× at 500k histories per batch, 2.6× at 250k
  and 1.9× at 100k.
- **Energy** (`t1`): the B60 ran about 1.3× more histories per joule than the CPU node, counting card and
  socket power, or 1.6× counting only power above idle. It is also much quieter.
- **Two cards on one solve** (MPI, image `prism-openmc-gpu:intel-mpi`) ran 1.99× as fast as one on `t1`,
  and 1.73× on depleted pin-level fuel.

## Limits of the fork

- Only track-length tallies work. Collision and analog estimators abort.
- **Surface tallies and cell × mesh tallies come back as all zeros with no error.** The converter strips them,
  so GPU solves have no leakage tallies, and `power_axial` needs the CPU companion run.
- k reads about −15 to +60 pcm against 0.15.3. Only pin-level runs correct for this, through their
  search bias.
- A tally nuclide missing from every material aborts the run, so each burnable material carries the 12
  direct nuclides at 1e-20 atom/b-cm or more.
- With only 10 active batches per depletion solve (6 for a warm search), the reported σ is a rough estimate.

## Open items

1. **Time CPU hybrid at the `burnup` profile.** This replaces the projections above with a measurement.
2. **Check pin-level GPU depletion against CPU direct.** Compare jobq #35 with job 31 (same core and schedule)
   in `notebooks/03_gpu_vs_cpu.ipynb`. Hybrid accuracy has only been checked on the smeared core. Both runs
   search rod positions and reloads on their own, so small differences there are expected.
3. **Avoid reloading cross sections.** Every GPU solve is a new process and spends ~40–55 s starting up, roughly
   45–60 min per pin-level cycle. Fixing it means keeping the fork running and updating compositions on the card.
4. **Axial companion wait.** At its real profile it takes ~11 min on this core. It overlaps the next GPU solve
   except at the end of a cycle, where the run waits for it.
5. **Explain Np237 (+1.3%).** At beginning of cycle the GPU's fission and capture rates match a
   high-statistics CPU run within 0.15%, and its (n,2n) rates are 0.8–1.2% *low* (about 2σ). That is the wrong
   direction to explain the excess. Noise in the reference run is possible but not shown
   (`bench/np237_boc_check.py`).
