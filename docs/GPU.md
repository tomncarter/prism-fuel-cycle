# Depletion on GPUs: speed, optimizations and status

As of 2026-12-24. The pin-level timings below were measured before the [coordinate-reset fix](#coordinate-reset-bug-fixed-2026-12-24). Numbers marked *projected* were not measured directly.

A pin-level PRISM depletion solve took 65 minutes on a 24-core CPU node. It now takes 8.5 minutes on one Intel
Arc Pro B60, for the same 5 million active histories. The card alone accounts for only part of that. The rest
comes from changing what is tallied, what is sent to the card, and what the CPU does between solves.

## Results

Breakeven core with control rods, explicit pins and 5 axial zones: 960 depletable materials with about 530
nuclides each once depleted. Every row has 5M active histories.

| Configuration | Particles/s, inactive / active | Time per solve | Speedup |
|---|---|---|---|
| CPU node, direct tallies, cold start | 3,500 / 2,000 | 3,900 s | 1× |
| One B60, hybrid tallies, warm start | 6,100 (all batches) | ~1,330 s (*projected*) | 2.9× |
| Two B60s, hybrid tallies, warm start | 14,900 / 11,300 | 675 s | 5.8× |
| **One B60, hybrid, warm start, trimmed nuclides** | **20,200 / 14,100** | **507 s** | **7.7×** |

One card with trimming is faster than two cards without it.

The times are medians of the saved solves in one cycle. The CPU row is from the first cycle, the others from the
third. The one-card untrimmed row is scaled from a longer benchmark run.

A 700-day cycle of the same core has 14 depletion steps and 29 transport solves, plus rod and reload searches:

| Run | Depletion | Whole cycle |
|---|---|---|
| CPU node, direct tallies | ~31 h (*projected*, transport only) | not finished: cancelled after 10 steps, ~23 h |
| Two B60s | 9.4–9.7 h | 11.1–12.0 h |
| Two B60s, wasted CPU run removed ([details](#cpu-work-between-solves)) | 7.0 h | 9.2 h |
| One B60 per solve, trimmed, cards shared with other missions | 5.8–5.9 h | 9.3–10.2 h |

The last row uses half the cards per solve, waits in a queue behind other missions, and includes a stuck-rod
check (0.3–0.6 h) that the earlier runs did not have.

**Whole campaign.** Over 24 hours of the seven-mission campaign, the four cards together averaged 45,300
particles/s (3.9 billion histories). They were busy 81–83% of the time and drew about 80 W each. That average
mixes pin-level depletion with the faster smeared-core searches.

## How it works

- **Hardware:** four Intel Arc Pro B60s (24 GB), one per NUMA node in two dual-socket servers. `compute2` has
  24 cores per socket and `compute1` has 16; a 100 Gb/s link joins them. The cards need a 32 GiB Resizable BAR.
  On `compute2` that comes from a patched UEFI, so a BIOS update or reset may undo it. A separate RTX 3090
  machine is used for benchmarks only.
- **"CPU node"** below means one NUMA node of `compute2` running 44 threads.
- **Code:** ExaSMR's OpenMP-offload fork of OpenMC (0.13.0-dev, commit `022ae9dc0`), in the image
  `prism-openmc-gpu:intel` (`Dockerfile.gpu-intel`). It only does transport. Model building, depletion
  (CRAM), normalisation and restarts stay in OpenMC 0.15.3.
- **Worker:** `gpuq.py` runs on each host as a user service. The cycle runner writes a job to
  `runs/<run>/gpu_spool/<job>/`, a worker runs it on a free card, and the result comes back as `result.json`.
  If no worker is up or a job fails, the solve runs on the CPU. With `--gpu-strict` it waits and retries
  instead, then stops the run.
- **Depletion:** `fuel_cycle/gpu_deplete.py` replaces OpenMC's transport call with a GPU job and feeds the
  tallies back in.

```bash
python3 gpuq.py status                    # cards, heartbeat, jobs
./run_openmc.sh python -m fuel_cycle.cycle_runner core_loadouts/prism_breakeven_k103_rods.json \
    --pins --axial-zones 5 --profile burnup --search-backend gpu --depletion-backend gpu \
    --gpu-trim-eps 1e-4 --gpu-strict
python3 gpu_bench.py summary              # transport benchmark table
```

## Multiple GPUs

There are two ways to use several cards: split one solve across them with MPI, or give each card its own solve.

### One solve on 1, 2 and 4 cards

Measured 2026-12-20 on the pin-level core at the start of its fourth cycle, untrimmed, with the real depletion
tallies, 1M particles per batch, and 10 inactive + 5 active batches from a cold start (`bench/scaling/pin3dep`):

| Cards | Particles/s, inactive | Particles/s, active | Wall time | Speedup, wall | Speedup, active |
|---|---|---|---|---|---|
| 1 | 10,800 | 7,800 | 1,626 s | 1× | 1× |
| 2, one host | 19,600 | 14,300 | 923 s | 1.76× | 1.84× |
| 4, two hosts | 32,200 | 24,200 | 608 s | 2.67× | 3.11× |

The fresh, smeared core `t1` (1M particles per batch, 20 inactive + 10 active) scales about the same:

| Cards | Particles/s, inactive | Particles/s, active | Wall time | Speedup, wall |
|---|---|---|---|---|
| 1 | 183,000 | 99,900 | 215 s | 1× |
| 4, two hosts | 497,000 | 309,000 | 77 s | 2.8× |

- **The answer does not change.** k was 0.99958 ± 0.00027 on 1, 2 and 4 cards.
- **The network is not the limit.** Synchronizing the fission bank took 0.4 s of the 608 s four-card run.
- **Start-up does not shrink.** Every rank loads the full cross sections, so initialization took 49 s on one
  card and 62 s on four.
- **Each card gets a smaller share of the batch.** Four cards had 250k particles each, and on depleted fuel a
  B60 is slower at that size than at 500k ([benchmarks](#transport-benchmarks)). Larger batches help: at 2M
  per batch, two cards ran `t1` 1.99× as fast as one.
- **Host memory** is about 9 GB per rank.

Each host runs a container with one MPI rank per card. The ranks talk over TCP on the 100 Gb/s link.

```bash
deploy/gpu_mpi.sh -l c2x1|c2x2|all4 WORKDIR   # 1, 2 or 4 cards
```

Two cards per solve are available in normal runs with `--gpu-cards 2`. Four-card solves work only through the
script above. Neither multi-card layout has been timed with trimmed nuclides.

### One solve per card

The campaign runs a separate solve on each card. Four independent solves give four cards' worth of throughput,
while one solve split over four cards gives 2.7×. Splitting is worth it only when a single run has to finish
sooner and the other cards would sit idle.

The depletion steps of one run must happen in order, so this needs several runs at once. Each run also has CPU
phases that leave its card free, so there are more runs than cards: `jobq.py` starts up to two GPU-backed runs
per NUMA node, and `gpuq.py` gives any free card on either host to the next solve. The cost is queueing. In the
breakeven run's third cycle, depletion solves waited 0.2 h in total out of 5.8 h.

## Optimizations

| Optimization | Main effect | Measured gain |
|---|---|---|
| [Hybrid depletion](#hybrid-depletion) | Far fewer tallies per particle | 1.9× particles/s, 1.8× transport time (CPU) |
| [Nuclide trimming](#nuclide-trimming) | Fewer cross-section lookups | 2.3× particles/s at pin level, 2.6× smeared |
| [Warm starts](#warm-starts-and-batch-size) | 5 inactive batches instead of 20 | 790 s → ~490 s per solve |
| [CPU multiprocessing](#cpu-work-between-solves) | Shorter gaps between solves | 314 s → 58 s for the two main steps |
| [Removing a wasted CPU run](#cpu-work-between-solves) | No wait at the end of each step | 9.7 h → 7.0 h of depletion per cycle |
| [Compiler settings](#compiler-settings) | Less register spilling on the B60 | 1.17× particles/s in active batches |

The gains were measured on different cases, so they should not be multiplied together.

### Hybrid depletion

- **Direct** (CPU default): every reaction of every nuclide is tallied during transport.
- **Pure flux:** a 1968-group flux is tallied per material and collapsed with the cross sections
  afterwards. It misses unresolved-resonance self-shielding. **Do not use it for these cores.**
- **Hybrid:** flux mode, but the main reactions of 12 actinides (U234–U236, U238, Np237, Pu238–Pu242,
  Am241, Am243) are tallied directly. The CPU test tallied fission and (n,γ); the GPU run added (n,2n).

#### Accuracy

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

#### Speed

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

On the GPU, hybrid mode is required rather than optional: the fork can't tally every nuclide in the depletion chain.

### Nuclide trimming

After a cycle, each fuel material holds about 530 nuclides, and the card looks up cross sections for all of them
at every collision. Most are traces that hardly affect the neutrons.

Before each solve, `fuel_cycle/nuclide_trim.py` ranks the nuclides in every material using the previous solve's
flux. It drops the smallest contributors as long as everything dropped adds up to no more than a fraction `eps`
of that material's absorption, and of its total reaction rate. Only the transport input is trimmed. Depletion still
tracks every nuclide, and the 12 directly tallied actinides are never dropped.

Benchmark at the end of the third cycle, pin-level core, one B60, 50M active histories (`bench/nuclide_trim.py`):

| `eps` | Nuclides per material | Particles/s | Speedup | Cross-section load | k change, pcm |
|---|---|---|---|---|---|
| off | 534 | 6,100 | 1× | 40 s | – |
| 1e-5 | 159 | 12,700 | 2.07× | 15 s | +11 ± 13 |
| **1e-4** (used) | 123 | 14,100 | 2.29× | 11 s | +16 ± 13 |
| 1e-3 | 84 | 15,700 | 2.56× | 8 s | +46 ± 13 |

`1e-3` is a real bias for little extra speed. At `1e-4`, fission and capture rates of the direct actinides moved
by at most 0.15%.

**Over a full cycle.** The smeared core was depleted for 700 days twice, with and without trimming, on one B60 each
(`runs/rrtest_gpu_ref`, `rrtest_gpu_trim`; 14 steps, 29 solves):

| | Untrimmed | Trimmed, 1e-4 |
|---|---|---|
| Particles/s, inactive / active | 21,000 / 15,800 | 54,200 / 41,300 |
| Median warm solve | 479 s | 177 s |
| Whole cycle, wall time | 3.93 h | 1.52 h (2.6× faster) |
| k difference averaged over steps | – | +1 pcm |
| k difference at end of cycle | – | −67 pcm (about 1.5σ) |
| Largest actinide inventory change | – | −0.14% (Np237) |

### Warm starts and batch size

Each depletion solve starts from the fission source of the one before it, so it needs 5 inactive batches instead
of 20. On the depleted smeared core that cut a solve from 790 s to 480–500 s. Searches on an unchanged core do the same.

GPU solves also use fewer, larger batches: 500k particles, against 100k on the CPU. A warm GPU solve therefore
runs 7.5M histories in total, against 10M for the CPU's cold `burnup` profile. That explains about 1.3× of the
7.7× in the [results](#results).

### CPU work between solves

While the CPU prepares the next solve, the card has nothing to do for that run. At pin level the gap was about
6 minutes per solve. Two steps now use every core of the node (`fuel_cycle/gpu_deplete.py`), checked against
stock OpenMC:

| Step, 960 materials | Stock | Now | Agreement |
|---|---|---|---|
| Flux collapse: cross sections averaged per group once, in parallel, then a matrix product | 170 s | 2 s | 2e-14 |
| Depletion (CRAM): matrices also built in the worker processes | 144 s | 56 s | identical |

Both times are scaled from a subset of the materials. In the campaign, the flux collapse takes about 3 s per solve.

Three scheduling changes keep the CPU from holding up the card:

- **Axial power runs in the background.** The fork can't tally axial power, so a small CPU run does it while the
  card works on the next solve.
- **A wasted CPU run was removed (2026-12-18).** With the rod programme on, nearly every step ended by starting an
  axial run that was then thrown away, and waiting about 11 minutes for it. Depletion fell from 9.7 h to 7.0 h per cycle.
- **The next step no longer waits for the last axial run (2026-12-21).** That wait was still 0.2 h per cycle. In the
  campaign it is zero.

Two runs can share a node because their CPU phases rarely coincide. Each gets half the OpenMP threads, but the
collapse and CRAM steps can still use every core when the other run is idle.

### Compiler settings

The hot kernels on the B60 spend most of their time waiting on memory, and some spilled registers. Two build
settings help, measured on `t1`: large register files (+6%), then compiling for SIMD16 instead of SIMD32 (+19%
inactive, +10% active). Both are defaults in `Dockerfile.gpu-intel`.

## Where the time goes now

Third cycle of the campaign's breakeven run (9.3 h; 700 days, 14 steps, trimmed, one card per solve):

| Phase | Time | Share |
|---|---|---|
| Depletion: GPU transport, including start-up | 4.50 h | 48% |
| Depletion: CRAM and other CPU work | 0.74 h | 8% |
| Depletion: operator start-up | 0.25 h | 3% |
| Depletion: waiting for a free card | 0.21 h | 2% |
| Depletion: export, collapse, other | 0.11 h | 1% |
| Rod searches | 2.44 h | 26% |
| Reload search | 0.55 h | 6% |
| Stuck-rod check | 0.31 h | 3% |
| End of cycle, refuelling, other | 0.20 h | 2% |

Searches are now over 30% of the cycle. They run on the smeared core without trimming, and their times include
waiting for a card.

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
- **The current B60 image is faster than the fresh-fuel rows show.** They were run before the SIMD16 build
  (see [Compiler settings](#compiler-settings)).
- **Batches must be large.** On the depleted core the gain is 3.0× at 500k histories per batch, 2.6× at 250k
  and 1.9× at 100k.
- **Energy** (`t1`): the B60 ran about 1.3× more histories per joule than the CPU node, counting card and
  socket power, or 1.6× counting only power above idle. It is also much quieter.

## Coordinate-reset bug (fixed 2026-12-24)

**Every GPU solve before 2026-12-24 with explicit pins and movable rods is wrong.** k reads 300–1,000 pcm low in campaign 1's cores.

- **Cause:** on a surface crossing, OpenMC clears a neutron's leftover position data for deeper geometry levels. The fork's
  `neighbor_list_find_cell` doesn't. A rod's moving part is a universe fill at the level where fuel assemblies have their pin lattice, and
  a universe fill never sets the lattice. A neutron leaving the core top or bottom through fuel and re-entering through a rod could
  therefore keep the fuel's pin lattice.
- **Not affected:** pin models without movable rods, and smeared models with or without them.
- **Fix:** both Dockerfiles now add upstream's reset. Both hosts have run patched images since 2026-12-24 (`intel`, `intel-mpi`); the old ones
  are kept as `intel-old-20261224` and `intel-mpi-old-20261224`. The installed images are the old ones recompiled with that one change.
  The NVIDIA image has not been rebuilt.

UNF startup core, pins:

| | CPU | GPU before | GPU patched |
|---|---|---|---|
| Bank out | 1.03137 ± 0.00023 | 1.01936 ± 0.00017 | 1.03151 ± 0.00021 (one card and two) |
| Bank in | 0.95482 | 0.94912 | 0.95421 ± 0.00043 |

Independent check: the same rods with one geometry level fewer read 1.03135 ± 0.00023 on the *unpatched* build.

On a depleted reactor-Pu core, bank out, the old build reads 1,052 ± 46 pcm below the patched one. Reaction rates per fission differ much less:
U238 capture −0.9 %, Pu239 absorption −0.5 %, Pu240/Pu242/Am fission +0.8 to +1.0 %, conversion ratio −0.4 %, assembly power 2.5 % rms
(`bench/coordreset_rates.py`).

**Lesson:** the December benchmarks covered pins without rods and rods without pins, never both. A new build or geometry feature must
match the CPU on the combination it will run (S0.5 in `CAMPAIGN2_TEST_PLAN.md`).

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

1. **Trim the searches too.** Rod and reload searches still carry every nuclide, and trimming made the smeared
   core's depletion solves 2.7× faster.
2. **Time multi-card solves with trimming.** A trimmed solve is short, so start-up is a larger share and scaling
   will probably be worse than in the tables above.
3. **Avoid reloading cross sections.** Every GPU solve is a new process. Start-up is about 35 s per trimmed
   pin-level solve (55 s untrimmed), roughly 17 min per 29-solve cycle. Fixing it means keeping the fork running and
   updating compositions on the card.
4. **Check pin-level GPU depletion against CPU direct.** Hybrid accuracy has only been checked on the smeared core.
   The CPU run meant for this (jobq #31) was cancelled after 10 steps of its first cycle, so only those steps can
   be compared.
5. **Time CPU hybrid: done 2026-12-24** (`bench/cpu_tricks*.py`). The campaign 2 depletion solve (breeder, pins + 5 zones, depleted,
   trimmed 1e-4, hybrid tallies, warm start, 500k × (3 + 10)) takes 366–398 s on one 24-core compute2 node (44 threads) and
   459–474 s on one B60. So most of the GPU's earlier lead came from the method, not the hardware. CPU active rates, particles/s:
   16,300–17,900 with everything, 5,600 without trimming, 4,100 event-based, 1,020 with every rate tallied directly. Campaigns stay on the GPUs all the same: the CPU fans are loud (user, 2026-12-24).
   Three seeds each: CPU − GPU = +15 ± 28 pcm; assembly-power scatter (rms) CPU–CPU 1.5 %, GPU–GPU 1.3 %, CPU–GPU 1.4 %, so one solve carries
   about 1 % noise in assembly power. (n,2n) reads up to 1 % low on the CPU for several actinides, 2–3 σ; the 10⁸-history check in
   item 6 found no such difference.
6. **Explain Np237 (+1.3%).** The CPU hybrid run shows the same excess, so it comes from hybrid mode and not the GPU.
   GPU and CPU (n,2n) rates agree within 0.04 ± 0.2% at 10⁸ histories (`bench/n2n_check.py`).
7. **Tally axial power on the GPU.** Splitting each axial zone into thinner cells would let a cell tally replace the CPU
   companion run. Untested; see "Possible future experiments" in `CAMPAIGN2_PLAN.md`.

## Queue claim race (fixed in the code 2026-12-24)

With two hosts, a `gpuq.py` worker that lost the race for a job deleted the winner's claim, then ran the job itself in the same
directory. One copy failed with exit 2 (it could not overwrite the other's files) and the caller retried or fell back to the CPU. It hit 3 of
about 3,500 jobs. Test: `tests/test_gpuq_claim.py`. Both workers were restarted on the fix that evening.
