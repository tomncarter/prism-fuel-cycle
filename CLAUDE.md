# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

All simulation commands must be run through the Docker wrapper:

```bash
# Transport-only (quick test, ~minutes)
./run_openmc.sh python build_prism_core.py core_loadouts/prism_unf_recycle.json

# Full depletion (~90 min)
./run_openmc.sh python build_prism_core.py core_loadouts/prism_unf_recycle.json --deplete

# Extract results to Parquet
./run_openmc.sh python postprocess.py
```

Run profiles (`--profile smoke|quick|cycle|burnup|standard|production`, default `standard`) set
particles/batches and the depletion schedule — see `RUN_PROFILES` in
`build_prism_core.py`. Non-standard profiles write to `runs/<loadout>__<profile>/`.
`burnup` (50 inactive + 50 active × 100k) targets the ~100 pcm usually accepted for depletion.
Spectrum and leakage tallies use the `ECCO-33` structure (`SPECTRUM_GROUPS`); runs before
2026-12-04 used ad-hoc 7-group bins.
```bash
# Fuel-test matrix (core_loadouts/fueltest_*.json: HALEU, WG-U, RG-Pu, WG-Pu, WG-U+Pu)
./run_fuel_tests.sh quick             # BOC k-eff screen, then postprocess
./run_fuel_tests.sh quick --deplete   # ~1-year depletion (6 steps)
```

Geometry figures (2-D slices + 3-D ray-traced views, plot mode only, no transport):
```bash
./run_openmc.sh python visualize_geometry.py [loadout]   # default prism_breeder → figures/geometry/<loadout>/
```

Fuel-volume-fraction sweep (loading search per Table 14-3 pin design, then TRU and CR):
```bash
./run_openmc.sh python -m fuel_cycle.vf_sweep run core_loadouts/prism_breeder.json   # → runs/vf_sweep/
./run_openmc.sh python -m fuel_cycle.vf_sweep summarize                              # summary.csv + vf_sweep.png
```

Per-assembly burnup for a cycle run (written automatically when `fuel_cycle.cycle_runner` finishes):
```bash
./run_openmc.sh python -m fuel_cycle.burnup_map runs/<run>__cycles__cycle [--cycle N | --all]   # → <run>/burnup/
```

Pin-level bundles and axial depletion zones (Tier-2 cycle runs; loadout keys `"pin_level": true`,
`"axial_zones": 5`, or the flags below; the run dir gets `__pins` / `__z5` and records them in
`model_detail.json`, so a run can't be resumed with different geometry):
```bash
./run_openmc.sh python -m fuel_cycle.cycle_runner core_loadouts/prism_breakeven_k103.json --pins --axial-zones 5 --profile burnup
./run_openmc.sh python -m fuel_cycle.power_burnup runs/<run> [--cycle N] [--assembly q+1,r-2]   # power-vs-burnup scatter + one assembly's axial zones
```
Pin designs (`fuel_params.pin_design`): a `PIN_DESIGNS` key, `"p<pins>_d<OD cm>"` (e.g. `"p217_d0.85"`;
0.056 cm clad, 75% smear), or `{"pins", "pin_od_cm", "clad_cm"?, "smear_density"?}`. `geometry/pins.py`
fits the pitch to the duct (wire gap = p − OD ≥ 0.05 cm; max OD ≈ 1.25/1.08/0.95/0.85/0.76 cm for
127/169/217/271/331 pins). Named ANL designs keep exactly their smeared HM loading; Till & Chang
`tc_*` designs don't fit this duct at pin level. Zone materials are named `<assembly>_z<k>` (k=0 bottom).
`power_burnup` estimates the zone split from `power_axial` for single-zone runs.

Movable pinned absorbers (`geometry/absorbers.py`): an assembly type with `"absorber"` (an
`ABSORBER_DESIGNS` key or dict, optionally `{"design": key, ...overrides}`) and `"insertion"`
(fraction of active height covered by B4C, 0 = out) becomes universe `u_absorber_<type>`: fixed outer
duct around a moving part (inner duct, Na follower, B4C pin bundle, pin plenum) placed by
`Cell.translation`. Works in both builders. Designs `control_37` (37 × 1.85 cm) and `shutdown_19`
(19 × 2.90 cm) are **assumed** (no PRISM absorber data in `sources/`); natural boron, 92% TD, He gap
as void. Loadouts using `u_control`/`u_control_withdrawn` keep the old solid-B4C/sodium universes.
```bash
./run_openmc.sh python -m fuel_cycle.rod_worth core_loadouts/prism_breakeven_k103_rods.json [--types control] [--insertions 0,0.5,1] [--bank]
```
Rod programme (`--rods`, or `fuel_cycle.rod_program` in the loadout; run dir gets `__rods`): the cycle
depletes one step at a time and, before each step, searches the control bank (`rod_bank`, default
`["control"]`; USS stays at its loadout insertion) to hold `rod_k_target` (default 1.0) on the search
model at `search_profile`. Each continued step does a fresh BOS transport at the new position
(`_FreshRestartCECM`). The reload search then targets `k_target` **with the bank out**, so 1.03 = excess
the bank holds. Writes `cycle_NNN/rod_program.json`; records `rod_insertion` (per step) and
`boec_search_keff` (BOC search k at the chosen position, which the pin/smeared bias uses with rods in).
B4C is not depleted.
Before 2026-12-21 the stuck-rod check in pin-level runs fed unsmeared pin materials to the smeared model
(k ≈ 1.5, e.g. jobq #54 cycles 3–4 `stuck_rod.json`); loading checks (non-pin) were unaffected.
Stuck-rod check (T3.6, 2026-12-19; `stuck_rod_check`/`stuck_rod_margin_pcm` in the loadout's `fuel_cycle`, `--no-stuck-rod`,
`--stuck-rod-margin-pcm`, default 1000 pcm, assumed): at every BOC the runner puts the whole bank in except one rod held
out (its own universe `u_absorber_<type>_stuck`, `CycleRunner._stuck_slot`), one rod per 120° group (3 for the 9-rod
bank) plus all-in, on the search model with the pin/smeared bias; writes `cycle_NNN/stuck_rod.json` and the cycle
record's `stuck_rod_*`/`bank_in_k`. `loading_check` runs it too and reports `k_stuck_rod_max`, the highest bank-out
BOC k that keeps the margin (`stuck_rod_ok` per length). End-of-life view (2026-12-21, reported only, never judged): B4C isn't depleted, so each
result also gives `margin_eol_pcm` = margin − `stuck_rod_eol_allowance_pcm` (default 1500, assumed from INL/CON-18-45489,
the VTR rod study: −1050…−1782 pcm at end of absorber life; `geometry/absorbers.py` docstring), `pass_eol`, the cycle
record's `stuck_rod_margin_eol_pcm`, and loading_check's `k_stuck_rod_max_eol`/`stuck_rod_ok_eol`. Campaign loadouts
(`*_k103_rods`) use `control_37` at 90 % B-10 since 2026-12-21. Reload targets (2026-12-19): reactor-Pu 1.04, HALEU
once-through 1.055, HALEU→EG24 1.06 (k_max +0.01); the other missions stay at 1.03. Needs pinned absorbers: `prism_<mission>_k103_rods.json` (all seven missions)
(rod programme + `low_leakage` shuffle on). Depletable fuel materials get fixed ids
(`_pin_material_ids`: reuse the cycle's `materials.xml`, else 1 000 000 + sorted name index) so a resumed
cycle matches `depletion_results.h5` (before 2026-12-08, resuming a cycle that wasn't a process's first
failed with `KeyError` in `transfer_volumes`, e.g. jobq #11).

Bank-out EOC k (T1.2, rewritten 2026-12-23; `fuel_cycle/eoc_margin.py`): T1.2 now judges **every** cycle on
(a) each depletion step's BOS k within ±200 pcm of the rod target and (b) EOC k with the bank out − 2σ ≥ 1.002
(`eoc_margin_pcm`, `--eoc-margin-pcm`, `--no-eoc-margin`). EOEC k itself sags below 1 because the bank is held through
the last step, so (b) = EOEC k (pin model) + the difference of two search-model transports (bank out vs at its last
position; `eoc_margin_gpu_profile` `gpu_burnup`); a bank already out needs none. The runner writes
`cycle_NNN/eoc_margin.json` at each EOC and never stops on it; the dashboard shows pending until it exists. Older cycles
(the backfill only adds that file; it works in `runs/eoc_margin_backfill`, so it is safe beside a live run):
```bash
python3 jobq.py add --name eoc_margin_backfill -- python -m fuel_cycle.eoc_margin backfill runs/<run> [...] [--dry-run]
```

Startup-core loading check (`fuel_cycle/loading_check.py`, 2026-12-17): for a loadout's cycle-0 core, the control
bank's worth (search model, fully in vs out) and a bank-out cycle-0 depletion; reports the swing, EOC k per cycle
length, the longest cycle ending at k ≥ 1 + margin (200 pcm), the bank-out BOC k a full cycle needs and whether
the bank can hold it (T1.1/T1.2/T7.4; `TESTING_REVIEW_2026-12.md`). GPU by default (`gpu_burnup`, no axial companion).
Run dirs must sit directly under `runs/` (`runs/loading_check__<loadout>__<backend>`): `gpuq.py` only scans
`runs/*/gpu_spool/`.
```bash
./run_openmc.sh python -m fuel_cycle.loading_check run core_loadouts/<loadout>.json [--backend gpu|cpu] [--days D] [--lengths 365,550]
./run_openmc.sh python -m fuel_cycle.loading_check summarize    # → runs/loading_check_summary/
```

Missions (`missions.json`): UNF recycle, breakeven, breeder, weapons-Pu, reactor-Pu disposition
(`prism_reactor_pu*`: UNF-recycle burner core fed RG-Pu), HALEU once-through (`prism_haleu_once_k103`)
and HALEU→EG24 (`prism_haleu_eg24_k103`). A loadout's `"fuel_cycle"` block (`external_feed`,
`reload_mode`, `k_target`, `k_max`, `first_cycle_days`) sets the cycle_runner defaults, so the feed no
longer has to be passed by hand; CLI flags still override. `first_cycle_days` (`--first-cycle-days`, 2026-12-19)
shortens cycle 0 only: the all-fresh startup core can't carry a full cycle's excess under the bank (loading_check);
the `*_k103_rods` loadouts set it from each check's longest bank-out cycle (UNF: none; reactor-Pu: pending). Each
cycle record keeps its `cycle_days`. `reload_mode` (`RELOAD_MODES` in `cycle_runner.py`):
`tru` (default; TRU/HM = startup × scale, recovered TRU then external feed), `haleu_once_through`
(no reprocessing — discharges go to the `stored` ledger; HALEU fraction of the U matrix = startup ×
scale), `haleu_to_tru` (all recovered TRU + recovered U, HALEU tops up: knob x ≤ 1 uses x of the TRU,
x > 1 adds HALEU fraction (x−1) × startup). Each launch writes `run_config.json` in the run dir, and each
finished cycle `cycle_NNN/timing.json` (since 2026-12-16): wall time per phase (build, depletion, rod_search,
reload_search, eoc_and_refuel, fabrication), every search transport (kind, backend, warm, s), and per-step
rod-search/depletion seconds; `notebooks/01_timing_and_cost.ipynb` reads it (older cycles are estimated).
GPU depletion (since 2026-12-18) also records `depletion_detail` (per cycle and per step: operator_init, export,
gpu_prepare/queue/container/transport/convert, inject, rate_collapse, bos_write, axial_prepare/launch/wait,
cram_and_other) and `depletion_solves` (the same per transport). Before that date each non-final rod step's closing
call re-wrote the next step's statepoint from the corrector and waited ~11 min for a throwaway axial companion.

Fixed-content reloads (2026-12-24, campaign 2; `fuel_cycle.fixed_reload` or `--fixed-reload`, off by default): every fresh driver gets its
zone's startup content (`tru`: recovered TRU first, external feed for the rest), no k search; one search-model transport records the next
core's bank-out BOC k in `reload_search.json`; `k_target`/`k_max` are ignored. Not for `haleu_to_tru`. Driver batches:
`fuel_cycle.driver_cycles` (default 3; Triplett's UNF core is 4, and campaign 1 wrongly ran it at 3). Don't change either in an existing run.
Triplett benchmark loadouts `prism_<mission>_triplett_{hm,alloy}.json` (`bench/make_triplett_loadouts.py`): Table II contents read as wt% of
heavy metal or of alloy, with his fissile share (`PU_VECTORS` `triplett_*`).

Campaign 2 runner rules (2026-12-24; keys in the loadout's `fuel_cycle`; all but `step_bias` off by default; don't change them in an existing run):
- `reload_tru_frac` `{type: TRU/HM atom fraction}` (needs `fixed_reload`): reload content; the loadout's own content is then the startup core only.
- `end_on_k` (`--end-on-k`): the cycle ends when bank-out k − 2σ reaches 1 + `eoc_margin_pcm`, `cycle_length_days` at most
  (`fuel_cycle/cycle_end.py`: line through up to 4 bank-out search transports + the current offset). `rod_program.json` steps carry `days`, `final`,
  `bank_out`, `end_prediction`, plus a `pending` step for resuming; use the cycle record's `cycle_days`, not the loadout's. `min_cycle_days` stops the run
  after a shorter cycle (not cycle 0); `jobq.py restart` accepts it and goes on.
- A k-searched reload (`haleu_to_tru`) pinned at its loading cap below `k_target` is accepted under `end_on_k` if its BOC k clears the end-of-cycle
  limit (`capped` in `reload_search.json`); otherwise it still halts. Campaign loadouts: `prism_c2_*` (`bench/make_campaign2_loadouts.py`); B4 also counts as E3.
- `step_bias` (pin-level, **on by default**): the pin/search offset is re-measured each step (last 3 pairs); before a run's first step two transports measure
  it (`cycle_NNN/start_bias.json`).
- `cooling_heat_kw` (5.0), `turnaround_days` (45), `plant_t_per_year` (100): `fuel_cycle/decay_heat.py`; a discharged batch returns once its hottest
  assembly is below the limit + plant time + turnaround (`cooling.json`), used at the first refuelling after. Off: one cycle's cooling.
- Always written: `makeup.json` (external fissile per reload, closure, T7.5) and `disposition.json` (T4.5, Pu-240/Pu-239 > 0.10 in discharged drivers).
- Early stop at equilibrium: rod-programme runs now use bank-out k and require cycle length within 5 %.
```bash
./run_openmc.sh python -m fuel_cycle.makeup runs/<run>
./run_openmc.sh python -m fuel_cycle.disposition runs/<run>    # older runs too
```

Loading patterns (`fuel_cycle/shuffle.py`; `--shuffle` or `fuel_cycle.shuffle` in the loadout; run dir
gets `__sh-<strategy>`): `in_place` (default, old behaviour), `out_in`, `low_leakage` (each zone's oldest
batch on the zone edge, the rest as `flatten`), `flatten` (most reactive into the slots with the least
power last cycle). Drivers only, never across inner/outer, whole 120° symmetry groups at a time.
Since 2026-12-19 `flatten` **screens candidate patterns by transport** (`CycleRunner._screen_patterns`): in_place,
low_leakage, sorted flatten and two scattered flattens (`shuffle.candidate_plans`; `scatter` penalises reactive
neighbours) each get one search-model transport (profile `shuffle_screen`, 2M histories; GPU with `search_backend` gpu),
fresh drivers at the last reload scale, bank at last BOC; the lowest peak driver power (120°-group mean) within
`shuffle_screen_k_tol_pcm` (300) of the most reactive wins (`shuffle.json["screen"]`). Why: sorted flatten clusters
fresh fuel (52 % of fresh drivers' neighbours fresh vs 13 % in place) and peaked at 1.55 × driver mean vs 1.35 in place
(breakeven k103, 20 cycles); a fitted local power predictor ranked the strategies backwards, so no predictor.
`--no-shuffle-screen` = old behaviour; states from before keep it on resume (`CycleState.shuffle_screen`). The old
sorted run is `runs/prism_breakeven_k103__cycles__sh-flatten__cycle`, the screened one `...__sh-flatten-screen__cycle`.
New runs deal startup ages per symmetry group (`symmetric_stagger`), so they differ from pre-2026-12-04
runs even in place. Since 2026-12-21 the deal balances groups per age across a family (drivers: 4 inner + 32 outer groups
→ 12/12/12; before, every type started at age 0, so reloads went 11/12/13 driver groups and EOEC k
swung with a 3-cycle period, +150–450 pcm in the 13-group cycles, in every strategy). Older runs keep their ages on resume. Each refuelling writes `cycle_NNN/shuffle.json`; each cycle writes
`cycle_NNN/positions.json` (assembly → slot), which `burnup_map`/`article_figures` use because material
names keep the slot an assembly was loaded in. State tracks FIMA per assembly and power per slot.
```bash
./run_openmc.sh python -m fuel_cycle.shuffle_map runs/<run> [--cycle N] [--compare runs/<in_place run>]   # → <run>/shuffle/
```

Warm-started searches (`--warm-start`, default on; `--warm-inactive 5`): each search transport writes its
final fission source to `runs/<run>/search_source.h5`, and the next one on the same core (same assemblies in
the same slots: a cycle's rod searches, reload-search trials after the first) starts from it with 5 inactive
batches instead of the profile's 20, keeping the active batches. A reloaded/shuffled core starts cold.
`reload_search.json` / `rod_program.json` record `warm_starts` and `backends`.

GPU search transports (`--search-backend gpu` or `fuel_cycle.search_backend`; profile `gpu_search`, 250k
particles): the runner exports the search model, converts it for the 0.13 GPU fork (`fuel_cycle/gpu_xml.py`,
`fuel_cycle/gpu_transport.py`; source files lose/regain 0.15's `time` field) and drops it in
`runs/<run>/gpu_spool/<job>/`; the host worker `gpuq.py` (stdlib, `deploy/prism-gpuq.service`) runs it on a free
B60 (one job per card unless `--gpu-cards 2`, the card's NUMA node memory and its 2 reserved cores) and writes `result.json`. No
worker heartbeat (`queue/gpuq_heartbeat.json`), a failure or a timeout falls back to the CPU. The fork reads
~−15…+60 pcm vs 0.15 (2026-12-14 benchmarks); only pin-level runs' search bias absorbs that.
`fuel_cycle.loading_search` and `fuel_cycle.rod_worth` take `--backend gpu [--gpu-profile gpu_search]`
(`gpu_transport.run_keffs`: exports every model, submits them all at once, CPU fallback at `--profile`);
rod-worth points run in parallel, one per card, and are cached as `<point>/keff.json`. GPU trials keep
no statepoint, so `vf_sweep` (reads CR tallies) stays on the CPU.

Depletion reaction rates (`--reaction-rate-mode direct|flux`, `--flux-groups ECCO-1968`,
`--flux-direct-nuclides`, `--flux-direct-reactions` default `fission,(n,gamma),(n,2n)`; run dir `__rrflux`):
flux mode collapses a per-material multigroup flux with pointwise XS. Pure flux mode is **wrong for these
cores** (2026-12-15, breakeven_k103 one cycle: U238 capture +9%, Pu239 production +33%, EOC k +1700 pcm;
no URR self-shielding); hybrid (12 actinides' fission + (n,γ) tallied directly) matches direct within 0.3%.
`FluxCollapseHelper` tallies `reactions` × `nuclides` — nuclides alone tally nothing.
**GPU results with pins + movable rods from before 2026-12-24 are wrong** (k 300-1000 pcm low, all of campaign 1): the fork kept stale
coordinate levels on surface crossings. Fixed in both Dockerfiles; both hosts' `intel`/`intel-mpi` tags are patched (`docs/GPU.md`).
GPU status, benchmarks, limits and open items: `docs/GPU.md`.
Strict GPU mode (`--gpu-strict` or `fuel_cycle.gpu_strict`, 2026-12-21; `gpu_transport.set_strict`, env
`PRISM_GPU_STRICT=1`): no transport ever falls back to the CPU. `submit` waits for a worker heartbeat (up to 12 h),
resubmits a failed/timed-out job twice, then raises `GPUStrictError` (not a `GPUUnavailable`, so no caller catches it):
the run stops and resumes with `jobq.py restart`. Physics unchanged, so the run dir name is too.
Random seeds (2026-12-24; `fuel_cycle/seeds.py`, `--seed` or `fuel_cycle.seed`): every transport (searches, depletion, axial companions, stuck-rod,
EOC margin, screens) draws a new seed from the run's base (default: hash of the run dir name) and logs it in `<run>/seeds.jsonl`; `run_config.json` has
`seed_base`. Runs that already had depletion results keep OpenMC's default seed. `rod_worth`, `loading_search` and `vf_sweep` still use the default.
Batch counts: `bench/batch_convergence.py` (warm start needs 3 inactive, cold 20; 121 pcm per 500k batch; at least 6 active, fewer than 4 gives no combined k).
Campaign 2 depletion batches (off by default): `fuel_cycle.gpu_deplete_warm_inactive` 3 and `fuel_cycle.gpu_first_active` 65 (a cycle's cold first solve, ~15 pcm), or the flags of the same name.
`gpu_first_active` also runs a search-model solve of the same size at the BOC rod position (`_bos_reference`; `k_reference` in `rod_program.json`),
which becomes the cycle's `boec_search_keff`, i.e. the pin/smeared bias pair.
Nuclide trimming (`--gpu-trim-eps 1e-4` or `fuel_cycle.gpu_trim_eps`, off by default; run dir `__trim1e-04`;
`fuel_cycle/nuclide_trim.py`, 2026-12-20): each GPU depletion solve's transport input drops, per material, the trace
nuclides that together take <= eps of its absorption and of its total rate, ranked with the previous solve's flux
(`gpu_deplete/last_statepoint.h5` for a fresh operator; none = untrimmed). CRAM and the flux collapse keep every
nuclide; the direct nuclides are never dropped. `bench/nuclide_trim.py` (pins+z5, cycle-2 EOC, one B60): 1e-4 keeps
123 of 534 per material, 2.29x faster, k +16 +- 13 pcm, direct rates within ~0.1 %, XS read 40 -> 11 s.
Search trimming (`--gpu-trim-searches` or `fuel_cycle.gpu_trim_searches`, 2026-12-24, off by default, needs a trim eps): the operator writes
each solve's dropped nuclides to `cycle_NNN/gpu_deplete/trim_dropped.json` and `CycleRunner._trim_search` leaves them out of the GPU
search transports (unlisted materials, new products and steel/sodium nuclides stay). Benchmark: `bench/gpu_batch_search.py`.
Multi-host MPI (experimental, not in gpuq): `deploy/gpu_mpi.sh -l c2x1|c2x2|all4 WORKDIR` runs the fork over
1, 2 or all 4 B60s (2 + 2 with compute1 over the 100G link; Hydra bootstrap `deploy/hydra_bootstrap.sh`).
t1: 4 cards 2.75x one card, identical k and tallies.
`--gpu-cards 2` splits every GPU transport (searches and depletion) over both B60s (MPI image
`prism-openmc-gpu:intel-mpi`; gpuq runs jobs strictly in order). `jobq.py add` predicts the run dir without
`__gpudep`/`__rrflux`: pass `--run-dir` when a CPU twin of the run exists, or jobq holds the job.
GPU depletion (`--depletion-backend gpu`, `--gpu-deplete-profile gpu_burnup`; run dir `__gpudep`):
`fuel_cycle/gpu_deplete.py` `GPUCoupledOperator` = CoupledOperator in hybrid flux mode whose transports run
via gpuq (flux + direct-rate tallies, direct nuclides floored at 1e-20 atom/b-cm as the fork lacks
`multiply_density=False`; warm-started from the previous solve; CPU fallback). Fork statepoints are made
0.15-readable by patching the format version (`gpu_transport.statepoint_to_v015`) and saved as
`openmc_simulation_n{i}.h5`, so CR/shuffle/figures work. They lack `power_axial` (mesh), so after each
beginning-of-step GPU solve the operator runs an **axial companion** on the container's CPU in the background
(same exported 0.15 model, only `power_axial`, warm from the GPU source, overlapping the corrector's GPU solve;
profile `gpu_axial` = 100k × 25 active, `--gpu-axial-profile none` turns it off) and saves
`openmc_axial_n{i}.h5` beside it; `plot_axial_power.axial_statepoint` picks it up (power_burnup, postprocess,
notebooks). Since 2026-12-21 an operator's `finalize` no longer waits for its last companion: it is handed to
`gpu_deplete._DETACHED_AXIAL` and collected at the next companion launch (after the next rod step's search, operator
init and BOS solve), at cycle end after the reload search (`axial_tail` phase), or at exit. Kept on for the campaign
(user, 2026-12-21: fine axial shape/peaking for the power–burnup charts). Runs before 2026-12-16 (incl. jobq #30) have none. Speed: 15M
histories in 134 s on fresh fuel, ~470 s for a warm 7.5M on depleted fuel (one B60).
Validated 2026-12-15 (`runs/rrtest_gpu` vs `rrtest_direct`, breakeven_k103, 700 d / 14 steps, 29 solves, no
fallbacks): k within ~1σ per step, actinide EOC inventories within 0.1% (U236/U234 +0.3–0.7%, Cm244 −0.6%),
Np237 +1.3% (same as CPU hybrid, so a flux-mode effect). BOC reaction rates match the CPU (`bench/np237_boc_check.py`: fission/(n,γ) within
0.13%); an apparent −1% in (n,2n) was a correlated fluctuation (`bench/n2n_check.py`, 10⁸ histories per code:
(n,2n) within 0.04 ± 0.2%, fast-flux tail within 0.1%, 2026-12-17). ~8 min/solve at σ ≈ 30 pcm vs ~74 min projected
for CPU direct at the `burnup` profile (≈9×, but only ≈3× against a warm-started CPU hybrid; CPU hybrid
measured 1.8× faster than direct per solve). The Bi209/Po209 "is negative" warnings (~1e-21) appear in CPU runs too.
```bash
python3 gpuq.py run        # worker (or the systemd unit)
python3 gpuq.py status     # cards, heartbeat, pending/running jobs
```

Searches in pin-level runs (`--search-model smeared`, default) run on a smeared copy of the same core
(`fuel_cycle/smeared.py`: slug + bond Na + HT9 clad + wire/coolant mixed by area, atoms conserved), with
the pin-vs-smeared k bias (BOEC pin k − previous search prediction, mean of last 3) taken off the target.
Measured at BOC on 2026-12-04: pin model +150 pcm (UNF) / +250 pcm (breeder) above smeared, ±100 pcm.
The rod programme's searches use the same smeared model (`CycleRunner._rod_search`).

Status dashboard (host Python, stdlib only — NOT through `run_openmc.sh`; it reads docker/`/proc`):
```bash
nohup python3 status_dashboard.py --serve --host 0.0.0.0 > logs/status_dashboard.log 2>&1 &   # :8050
# permanent: deploy/prism-dashboard.service (systemd user unit; install steps in the file)
# --read-only drops the controls below
```
Shows NUMA load, a tile per Intel GPU (xe sysfs/hwmon + DRM fdinfo: busy %, MHz, W vs cap, temps, fan,
throttle reasons, VRAM and the container using it), running containers + log tails, and every run's progress/ETA, k/CR/burnup history
and T-test chips (T1.1, T1.2, T1.4, T2.1, T2.2, T3.6, T5.1, T7.1, T7.4). Burnup tests read
`runs/<run>/burnup/burnup_summary.json` (written by `burnup_map.write_tables`). Rod-programme runs: T1.1
checks BOEC k against the rod target, plus a bank-insertion chart. Controls (serve mode): **Stop** on
running containers (`docker stop -t 30`; `jobq-<id>` containers go through `jobq.py cancel --kill`),
Stop/Cancel in the queue table, Restart/Remove on stopped or failed jobs
(`jobq.py restart`/`remove`; these stay listed until removed) plus **Remove N cancelled**, and **Add job…** (`/add`: a form that builds a `fuel_cycle.cycle_runner`
command from validated fields only and calls `jobq.py add`). POSTs need the per-start token embedded in
the page (anti-CSRF); docker/jobq calls go through `sg docker` when the process lacks the group.
POST actions are logged to the dashboard's stdout.

Monitoring (2026-12-22; `monitoring/`, `deploy/prism-monitoring.service`, a user unit on every host whose
`~/.config/prism-monitoring/env` picks the role): compute2 runs Prometheus :9090 (400 d), Loki :3100 (90 d) and
Grafana :3000 (anonymous read-only, admin password in the env file; the status dashboard header links to it); every
host runs node_exporter :9100, Alloy (logs → Loki: compute2 ships the repo's `logs/*.log` and its journal, compute1
its `~/gpuq.log`/`~/jobq.log` and journal; OpenMC batch lines and IDWarnings dropped; per-nuclide cross-section "Reading ..." lines counted as `warning="xs_reading"` and dropped; CRAM negative-density
(~1e-21), URR probability-table and UFloat `std_dev==0` (`ufloat_zero_std`: placeholder k closing a rod step) warnings counted as `prism_log_suppressed_total{warning,nuclide}` and dropped) and
`monitoring/prism_exporter.py` :9101 (stdlib, in the `prism-openmc` image as root with host PID/cgroup namespaces):
B60 sysfs/fdinfo metrics (the dashboard's readers), per-container memory/peak/CPU/IO from cgroup v2 (cAdvisor 0.52
can't read Docker 29's image store), and `prism_histories_total{host,backend,kind}` counted from the batch lines of
GPU solves (gpuq spool, owned by the claim's host) and CPU axial companions (owned by the jobq job whose argv matches
`run_config.json`); `prism_histories_phase_total{...,phase}` (2026-12-24) splits it into inactive/active batches; OpenMC's own speed per
phase is `prism_gpu_openmc_rate_particles_per_second` (card) / `prism_cpu_openmc_rate_particles_per_second` (run); `rate()` = particles per second, lifetime totals in `monitoring/state/<host>.json` (git-ignored).
`--cluster` (compute2 only) adds jobq/gpuq queues and each active run's cycle, transports, bank, k and stuck-rod
margins. Compose containers have no `docker run` client, so jobq ignores them; the dashboard skips `prism-monitoring-*`.
Queue dashboard (`prism-queue`, 2026-12-24; job table also on the overview): `monitoring/job_progress.py` gives every running/queued/held job a
status, progress, time left and expected start (`prism_jobq_job_*{id}`; names and status in `prism_jobq_job_info`), plus GPU solves
(`prism_gpuq_solve_*`). loading_check counts solves in `seeds.jsonl`, cycle_runner counts depletion steps (`timing.json`), other jobs use the median of finished
jobs with the same script; `basis` names the source, and no data = no estimate. `simulate` mirrors `jobq.tick`'s placement: change both together.
Runs dashboard (`prism-runs`, 2026-12-24): every cycle run with its T-test verdicts, one run's tests and per-cycle charts, and the loading checks.
`monitoring/run_results.py` serves them at the exporter's `/results` (own Prometheus job, 60 s); verdicts come from `status_dashboard.tests`, so
`status_dashboard.py` must stay (jobq and the exporter import it) even if its web service is stopped.
After editing the exporter: `docker restart prism-monitoring-prism-exporter-1`.
Dashboards are generated: edit `monitoring/build_dashboards.py`, run it (Grafana reloads within 30 s). All containers
use the host network; Prometheus scrapes compute1 over 10.100.0.2.
```bash
python3 monitoring/build_dashboards.py
docker compose -f monitoring/compose.yml [--profile server] ps|logs   # with the env file's variables
```

JupyterLab (always on, port 8888): `deploy/prism-jupyter.service` runs `jupyter lab` in the
`prism-openmc` image as you (repo at `/work`, XS/chain mounted, 4 threads, not NUMA-pinned). Token in
`~/.config/prism-jupyter/env`; install steps in the unit file. The dashboard header links to it
(`--jupyter-port 0` drops the link) and `jobs()`/`containers()` skip the `prism-jupyter` container, so
jobq never counts it as a job. Notebooks (`notebooks/00_run_catalog` … `10_axial_power_and_rods`: catalog,
timing and cost, cycle trajectories, GPU vs CPU, burnup/power hex maps, inventories, spectra, pin-level runs vs
their smeared twins: search bias, axial zones and peaking; `08_blanket_breeding`: per-run blanket fissile gain, Pu grade, residence, axial;
`09_assembly_tracker`: one assembly's slots, power, burnup, isotopes, axial zones, cooling time to 5 kW;
`10_axial_power_and_rods`: axial power shape against control-bank insertion, step by step) are plotly +
ipywidgets over `analysis/` (`runs`, `timing`, `compare`, `maps`, `style`, `pins`, `breeding`, `tracker`, `rods`), reading run dirs directly. They are
generated by `notebooks/_build.py` (edit there; `--execute` smoke-tests them), outputs cleared.

Solid 3-D core viewer (2026-12-25; `analysis/solid.py` + `solid_viewer.html`, plain WebGL2, no libraries; `11_solid_core`): one offline
HTML per cycle run, hex prisms at real resolution (power 20 bins from `power_axial`, burnup/contents per depletion zone), rods at height:
```bash
./run_openmc.sh python -m analysis.solid runs/<run>    # -> figures/solid/<run>.html
```

Job queue (host Python, stdlib only): starts queued `run_openmc.sh` jobs on free NUMA nodes. Since 2026-12-21 a node
holds two GPU-backed jobs (`jobq.gpu_job`: `--depletion-backend gpu`, GPU loading_check/rod_worth/loading_search, or a
loadout with `fuel_cycle.depletion_backend` gpu; `add --gpu/--cpu` overrides; `SHARE=2` halves OpenMP threads, same cpuset)
or one other job; a hand-started `prism-openmc` container takes the whole node. Multi-host: one scheduler per host
(compute1: `deploy/prism-jobq-remote.service` as prism over the NFS mount, needs the `no_root_squash` export),
each launches on its own nodes and polls/kills only jobs with its `host`; `add --host H`; `cancel --kill` of another
host's job sets `kill_requested`; POSIX lock (`fcntl.lockf`) so the lock holds over NFS; `queue/`, `logs/` group prism
(setgid, umask 002); heartbeats `queue/hosts/<host>.json`. Queue jobs run as
container `jobq-<id>` (`DOCKER_NAME` in `run_openmc.sh`), detached, with logs in `logs/<name>.log` and state in
`queue/` (git-ignored). `target: cloud` jobs (`kick`) wait for a cloud backend that isn't written yet
(`BACKENDS` in `jobq.py`).
```bash
python3 jobq.py add [--node 0|1] [--after ID] [--hold] [--top] -- python -m fuel_cycle.cycle_runner ...
python3 jobq.py list | log ID | cancel ID [--kill] | retry ID | pause | resume
python3 jobq.py restart ID               # requeue a stopped/failed job (cycle runs resume) and drop the old entry
python3 jobq.py remove ID... | --cancelled [--failed] [--done]   # delete entries; logs and runs/ kept
python3 jobq.py run                      # scheduler; permanent: deploy/prism-jobq.service (KillMode=process)
```

Morning post-processing (host Python, stdlib only; timer `deploy/prism-process.{service,timer}`, 06:00):
reruns `postprocess.py` if any single run is new/changed and `fuel_cycle.burnup_map` for cycle runs whose
`burnup/burnup.parquet` is older than their newest complete cycle. Skips runs a container is still writing.
State `logs/processed_runs.json`, status `logs/process_status.json`, log `logs/process_new_runs.log`.
```bash
python3 process_new_runs.py [--dry-run] [--force]
```

Axial power (`power_axial` tally; runs made before 2026-11-29 lack it) and article figures:
```bash
./run_openmc.sh python plot_axial_power.py runs/<run> [--cycle N]   # → figures/axial/
./run_openmc.sh python article_figures.py [fig1 fig2 ...]          # k103 cycle runs → figures/article/
```

Files under `runs/` are written by the container as root — delete them with
`./run_openmc.sh rm -rf runs/<dir>`.

Rebuild the Docker image after Dockerfile changes:
```bash
docker build -t prism-openmc .
```
Docker/containerd storage lives on `/home/container-storage` (moved off the 70 GB root volume on
2026-12-14 with `deploy/move_docker_storage.sh`; `data-root` in `/etc/docker/daemon.json`, `root` in
`/etc/containerd/config.toml`, SELinux labels via `semanage fcontext -e`).

GPU images (ExaSMR 0.13 fork, transport only; `gpu_bench.py` targets `3090`, `b60-0`, `b60-1`):
`Dockerfile.gpu-nvidia` (RTX 3090 box) and `Dockerfile.gpu-intel` (the two Arc Pro B60s in this host, one
per NUMA node; need the 32 GiB Resizable BAR from the patched UEFI).

`./run_openmc.sh` pins each container to one NUMA node (24 cores / 48 threads):
`NUMA_NODE=0|1` picks the node (default 0). Since 2026-12-04 it leaves `RESERVE_CORES` (default 2)
physical cores per node out of the container's cpuset for the OS/dashboard/builds, so jobs get 44
threads; `RESERVE_CORES=0` gives the whole node, `THREADS=n` overrides the thread count. Run two jobs
at once on nodes 0 and 1. Transparent hugepages are already `always` on this host.

## Architecture

### Model tiers
- **Tier 1 (done)**: Homogenized zones, shared material per assembly type. Fast but no spatial burnup detail.
- **Tier 2 (working; benchmarking against Triplett Table II)**: Unique material per assembly, GEMs/control rods, criticality search, equilibrium cycle via `fuel_cycle/`.
- **Tier 3 (built; first runs in progress)**: Pin-level bundles, axial zones, movable pinned absorbers, shuffling (`fuel_cycle/shuffle.py`), smeared search model (`fuel_cycle/smeared.py`).

### Core data flow

```
JSON loadout → core_maps/loader.py → build_prism_core.py → OpenMC XML → statepoint.*.h5
                                                                       ↓
                                                              postprocess.py → results/*.parquet
```

1. **`build_prism_core.py`** — Main entry point. Loads a JSON loadout, calls `geometry/` and `materials/` modules to build the OpenMC `Model`, sets up tallies, exports XML, and runs transport or depletion.
2. **`geometry/`** — Three modules: `params.py` (frozen dataclasses for dimensions), `universe_factory.py` (builds the 3-cell hex assembly universes), `hexmap.py` (hex coordinate math + ring-ordered lattice builder).
3. **`materials/tier1_homog.py`** — All Tier-1 material definitions. Tunable constants (`FISSILE_SCALE`, `PU_HM_INNER/OUTER`, smear fractions) live at the top. `make_materials_from_loadout()` is the primary factory.
4. **`core_maps/`** — `loader.py` parses JSON loadouts into `AssemblyPosition` objects. `abr_like_assignment.py` provides the default ring-based zoning (397 assemblies, rings 0–11).
5. **`postprocess.py`** — Reads all `runs/*/` directories, extracts depletion results into 5 Parquet files under `results/`.
6. **`fuel_cycle/`** — Tier-2 multi-cycle loop, run via `python -m fuel_cycle.cycle_runner`; builds per-assembly models with `build_prism_core.build_model_per_assembly`: `state.py` (persistent cycle JSON), `nfrc.py` (electrorefining + fuel fab), `batch_manager.py` (discharge/cooling/reload scheduling), `cycle_runner.py` (per-cycle orchestration, reload k search), plus `loading_search.py`, `search.py`, `mass_balance.py`, `burnup_map.py`, `vf_sweep.py`. HALEU drivers reload through `reload_mode` `haleu_once_through` / `haleu_to_tru`.

### JSON loadout format

Core configurations live in `core_loadouts/*.json`. Layout modes:
- `"rings_with_overrides"` — ring ranges, then per-position overrides; `"sym": 3|6` expands an
  override to its rotational images. Used by the four Triplett cores.
- `"rings"` — ring ranges only (e.g., `{"range": [0, 3], "type": "inner_fuel"}`)
- `"positions"` — explicit per-slot `(q, r)` coordinates (for shuffled Tier-2 states)

`"expected_counts"` ({type: n}) makes the loader fail if the core doesn't match (Triplett
Table III for the PRISM cores). `tests/test_loader.py` loads every loadout.

A loadout may set `active_height_cm` (default 101.6, the `Prism3D` value).

Each `assembly_type` entry specifies the OpenMC universe name and `fuel_params` (e.g., `pu_hm_frac`, `zr_frac`).

### Hex lattice convention

The OpenMC `HexLattice` (default orientation) has flat-top cells in vertical columns; each
ring starts directly above the centre and runs **clockwise**. `hexmap.axial_to_xy` must use
the same flat-top frame (`(0, n)` straight up), and `ring_angle_sort` sorts clockwise from
90°. Before 2026-11-15 `axial_to_xy` was pointy-top, which shifted each ring by about n/2
cells, so overrides (rods, GEMs, notches) landed in the wrong slots. `tests/test_hexmap.py`
checks every slot against the real lattice.

### Root universe structure

9 cells: active core (hex lattice), IHX annulus, vessel wall, upper/lower plenums, upper/lower end plates, outer void. Defined inline in `build_prism_core.py`. `VesselGeom` dataclass in `geometry/params.py` holds all radial/axial bounds.

### Tallies

- `fission_inner` / `fission_outer` — fission rate per driver zone (CellFilter on that zone's interior cells)
- `flux_spectrum_*` — energy-binned flux per zone
- `blanket_breeding_internal` / `blanket_breeding_radial` — absorption + fission scores (separate tallies, not combined — ordering was non-deterministic with a shared CellFilter)
- `leakage_radial_total`, `leakage_axial_top/bot` + spectra — on vacuum boundary surfaces

### Key constants (all in `materials/tier1_homog.py`; assembly geometry in `geometry/params.py` is ANL-AFCI-202's 16.142 cm pitch / 0.394 cm duct)

| Constant | Value | Notes |
|---|---|---|
| `FISSILE_SCALE` | 1.0 | Criticality tuning knob — scales Pu/fissile content |
| `PU_HM_INNER` | 0.20 | Inner driver Pu/HM atom fraction |
| `PU_HM_OUTER` | 0.17 | Outer driver Pu/HM atom fraction |
| `PIN_DESIGNS` / `DEFAULT_PIN_DESIGN` | `anl_sprism_driver` | Whole-cell volume fractions per pin design, converted to interior fractions around the explicit duct/gap (`recipe_from_cell_fractions`; bond Na → sodium). Sources: ANL-AFCI-202 (`sources/134264.pdf`: `anl_abr_driver`, `anl_sprism_driver`, `anl_hcr_driver` 271 pins; `anl_blanket` 127 pins) and Till & Chang Table 14-3 (`tc_d090`–`tc_d120`). Loadouts set top-level `"pin_design"`, per-type `fuel_params.pin_design`, or `"volume_fractions"`; `"legacy"` = pre-2026-11-15 interior 0.27/0.53/0.20 |
| `ZR_METAL_FRAC` | 0.10 | Zr **weight** fraction of fuel alloy |
| `T_INTERIOR_K` | 900 | Smeared interior temperature (assumed, no paper value) |
| `T_COOLANT_K` | 702.65 | Mean of 360/499 °C sodium (Triplett Table I); sets Na density |
| Thermal power | 840 MWth | Used for depletion normalization |
| Depletion step | 30 days | Default timestep |

### Temperature

`run_openmc.sh` uses the official ENDF/B-VIII.0 library (250–2500 K) with temperature
interpolation.  Runs before this change used 293.6 K data and 0.92 g/cm³ sodium, so their
k-eff, reload loadings and matched-k enrichments are cold-state values.

### OpenMC API notes (v0.15.3)

- `HexagonalPrism`: use `-prism` for interior region (not `~prism`)
- `Model.export_to_xml(directory=...)` not `path=`
- `IndependentSource(constraints={"fissionable": True})` not `only_fissionable=`
- `settings.statepoint["filename"]` is ignored by OpenMC; actual output is `statepoint.{batch}.h5`; use the path returned by `model.run()`

### Results schema

All Parquet files in `results/` join on `run_tag`. Key files:
- `metadata.parquet` — provenance (run_tag, statepoint path, OpenMC version, particle counts)
- `keff.parquet`, `inventories.parquet`, `tallies.parquet`, `spectra.parquet`

The notebooks in `notebooks/` read run directories directly (via `analysis/`), not these files.
