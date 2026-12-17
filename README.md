# PRISM Fuel Cycle — OpenMC Simulation

An OpenMC model of a PRISM-type sodium-cooled fast reactor (840 MWth, metallic U-TRU-Zr
fuel) for comparing **fuel cycles** in one reactor design. The questions it answers include:

- How does the same core perform as a **TRU burner** (recycling LWR spent fuel), a
  **breakeven** core, a **breeder**, and a **weapons-Pu disposition** core?
- What does a closed cycle with on-site **pyroprocessing** do over many cycles: how much
  TRU does each reload need, how much external feed, how do minor actinides build up, and
  where does it reach equilibrium?
- How do different **startup fissile sources** (reactor-grade Pu, weapons-grade Pu, HALEU,
  down-blended HEU) compare at the same reactivity, and how does a HALEU-started core move
  to U/TRU recycle (EG23 → EG24)?
- How much do **pin-level detail**, **axial burnup zones**, **shuffling patterns** and **control
  rod position** change the conversion ratio and the burnup distribution?

The reference designs are the four PRISM cores of Triplett, Loewen & Dooies, *Nucl.
Technol.* 178 (2012) 186 (Tables II–III, Fig. 8), with assembly and pin data from
ANL-AFCI-202 and Till & Chang, *Plentiful Energy*. Sources are listed in `sources/README.md`.

## Missions

`missions.json` lists the seven fuel-cycle missions; the status dashboard groups runs by
them. Each mission's `*_k103` loadout carries a `"fuel_cycle"` block (external feed, reload
mode, k target, shuffle) that `cycle_runner` uses as its defaults, so a run needs only the
loadout.

| Mission | Loadout | Triplett CR | Cycle | Startup driver | Reloads |
|---|---|---|---|---|---|
| UNF recycle (EG23) | `prism_unf_recycle_k103` | 0.72 | 12 mo | 18.9 / 22.7 wt% TRU (inner/outer) | recovered TRU + LWR SF TRU (50 MWd/kg, 10-y cooled) |
| Breakeven | `prism_breakeven_k103` | 1.06 | 23 mo | 21.1 wt% TRU | recovered TRU + reactor-grade Pu |
| Breeder | `prism_breeder_k103` | 1.23 | 23 mo | 20.9 wt% TRU | recovered TRU + reactor-grade Pu |
| Weapons-Pu consumption | `prism_weapons_pu_k103` | 1.00 | 26 mo | 18.3 wt% TRU | recovered TRU + weapons-grade Pu |
| Reactor-Pu disposition (project) | `prism_reactor_pu_k103` | — | 12 mo | 15.4 / 18.4 % Pu/HM | recovered TRU + reactor-grade Pu, in the UNF burner core |
| HALEU once-through (project) | `prism_haleu_once_k103` | — | 23 mo | 15.7 % U-235 | fresh HALEU + DU each reload; discharges stored |
| HALEU → EG24 (project) | `prism_haleu_eg24_k103` | — | 23 mo | 15.7 % U-235 | all recovered TRU + U, HALEU tops up the U matrix |

The first four are the Triplett, Loewen & Dooies cores. The other three are project designs on
the same geometry: the reactor-Pu burner is the UNF core fed separated reactor-grade Pu, and both
HALEU missions use `prism_haleu` (below).

Other loadouts:

- **`*_k103`**: the same core with the driver TRU fraction searched so the fresh core has
  BOC k-eff = 1.03 (`fuel_cycle.loading_search`). The searched scale is recorded in the
  file's `loading_search` block.
- **`*_rods`, `prism_breakeven_rods_ib25*` / `_ib17*`**: the breakeven core with movable
  pinned absorbers, in the current internal-blanket layout and two alternatives (see
  [Core geometry](#core-geometry)).
- **`prism_cr072`**: the UNF core with all absorbers inserted; use it with
  `prism_unf_recycle` to compute rod worth.
- **`abr1000_breakeven`**: ABR-1000-style three-zone core with no blankets.
- **`prism_haleu`**: Pu-free startup core with U-10Zr HALEU drivers. It keeps the Triplett
  breakeven geometry (rods, USS, GEMs, source, radial blanket, notches) but makes the 42
  internal blankets drivers (54 inner + 96 outer). Fresh HALEU in the breakeven layout
  would need about 24 % U-235, above the 19.75 % HALEU limit. See
  [HALEU testing](#haleu-testing).
- **Fresh-fuel comparison** (all-driver ring layout with no rods, GEMs or blankets;
  one fissile source each):
  - `fueltest_*` use fixed enrichments: HALEU and WG-U both at 16.5 % U-235, RG-Pu at
    21 % Pu/HM, WG-Pu at 17 % Pu/HM.
  - `matchedk_*` use loadings searched to k = 1.005.

## HALEU testing

Two sets of HALEU loadouts cover this:

| Loadout | Layout | U-235 | Purpose |
|---|---|---|---|
| `fueltest_haleu` | All-driver rings 0–8 | 16.5 % (fixed) | Fresh-fuel screen next to WG-U, RG-Pu, WG-Pu |
| `matchedk_haleu` | All-driver rings 0–8 | searched to k = 1.005 | Matched-reactivity comparison |
| `prism_haleu` | Triplett geometry, no internal blankets | 16.5 % (Natrium DEMO) | Full HALEU startup core |
| `prism_haleu_k103` | Same | 15.7 %, searched to BOC k = 1.03 | Matched-reactivity HALEU core |

Each loadout mixes HALEU and DU through `u_vector`, which names vectors from
`U_VECTORS` in `materials/tier1_homog.py` with their weights, for example
`{"haleu": 0.8338, "depleted": 0.1662}`. `haleu` is 19.75 % U-235 with 0.18 % U-234. For a
uranium-only core, `loading_search` scales the enriched share of the blend (the
`u_fissile` knob) and stops at pure HALEU.

```bash
# Fresh-core k-eff, then search the enrichment to BOC k = 1.03
./run_openmc.sh python build_prism_core.py core_loadouts/prism_haleu.json --profile quick
./run_openmc.sh python -m fuel_cycle.loading_search core_loadouts/prism_haleu.json --k-target 1.03

# One depletion cycle (burnup, Pu-239 build-in, k swing)
./run_openmc.sh python build_prism_core.py core_loadouts/prism_haleu.json --deplete

# HALEU in the fresh-fuel matrix
./run_fuel_tests.sh quick [--deplete]
```

At 16.5 % the fresh core has BOC k ≈ 1.05 (`quick`). The search to k = 1.03 lands at
15.7 % (`prism_haleu_k103`), well under the 19.75 % ceiling.

HALEU cores reload through two reload modes (`--reload-mode`, or `reload_mode` in the
loadout's `fuel_cycle` block):

- **`haleu_once_through`**: every reload is HALEU + DU, and the search sets the HALEU share
  of the U matrix. Discharged fuel goes to storage (the `stored` ledger entry) and is not
  reprocessed.
- **`haleu_to_tru`**: each reload takes all the recovered TRU and recovered U, and HALEU tops
  up the U matrix. One search knob `x` covers the whole transition: `x ≤ 1` uses that fraction
  of the TRU stock with no HALEU, and `x > 1` uses all of it plus HALEU. As bred TRU builds up,
  the HALEU need falls toward zero (EG24).

Both modes are unit-tested but have not run a full cycle yet.

## Closed fuel cycle

`fuel_cycle.cycle_runner` runs a core through repeated cycles:

```
BOC core ──transport + depletion──▶ EOC core
   ▲                                   │ discharge oldest batch
   │                                   ▼
fresh fuel ◀── fabrication ◀── NFRC pyroprocessing ◀── in-vessel cooling
   ▲              (U + TRU)       (electrorefiner:          (≥ 1 cycle)
   └─ external TRU makeup if the recovered stock runs short   all TRU co-recovered)
```

- **Per-assembly depletion.** Every fuel and blanket assembly has its own material,
  named by the lattice slot it was loaded in and its load cycle (e.g.
  `inner_fuel_q+1_r-2_c004`). With axial zones each assembly has one material per zone
  (`_z0` bottom … `_z4` top).
- **Geometry detail** (`--pins`, `--axial-zones N`): smeared or pin-by-pin bundles, and 1 or
  more axial depletion zones. A run directory keeps one choice (`model_detail.json`).
- **Batch management** (`batch_manager.py`): driver and blanket residence times, discharge,
  and the cooling queue. Startup ages are dealt per 3-fold symmetry group.
- **Shuffling** (`shuffle.py`, `--shuffle`): `in_place` (the default; fresh fuel goes into the
  vacated slot), `out_in`, `low_leakage` or `flatten` (the most reactive assemblies go to the
  coolest slots). Drivers move within their own zone, a whole 120° symmetry group at a time.
  Each refuelling is written to `cycle_NNN/shuffle.json`, and `shuffle_map.py` draws it.
- **Rod programme** (`--rods`, or `"rod_program": true` in the loadout's `fuel_cycle` block): before
  every depletion step the control bank is moved to hold k = 1 (`--rod-k-target`), and the reload
  search targets its k (1.03) with the bank withdrawn. Needs pinned absorbers; the
  `prism_<mission>_k103_rods.json` loadouts (all seven missions) have it on, with `low_leakage`
  shuffling. Positions per step go to `cycle_NNN/rod_program.json`.
- **Reprocessing and fabrication** (`nfrc.py`): recovers U and all TRU together, with no
  separate Pu stream, and fabricates fresh U-TRU-Zr from the recovered stock. External
  makeup uses `--external-feed reactor_grade | weapons_grade | lwr_sf_tru`.
- **Reload search**: each reload's loading (TRU fraction, or HALEU share) is searched to the
  BOEC k target (`--k-target`). The run stops if a reload exceeds `--k-max`. Pin-level runs
  search on a smeared copy of the same core (`smeared.py`, atoms conserved) and correct the
  target by the measured pin-vs-smeared bias, about +150 to +250 pcm at BOC.
- **Reload modes** (`--reload-mode`): `tru`, `haleu_once_through`, `haleu_to_tru`; see
  [HALEU testing](#haleu-testing).
- **GPU backends** (`--search-backend gpu`, `--depletion-backend gpu`): run k searches and depletion
  transport on the two Intel B60s. Status, accuracy and speed: [`docs/GPU.md`](docs/GPU.md).
- **Bookkeeping**: the state is saved to `cycle_state.json` after every cycle, so a run can
  be restarted. `mass_balance.py` checks heavy-metal closure across the whole system, and
  `burnup_map.py` writes per-assembly burnup tables and maps.

Each cycle prints its BOC/EOC k-eff, in-core TRU, MA/TRU, conversion ratio, and the reload
mass, including how much came from outside. The acceptance tests (k-eff band, CR against
Triplett, discharge burnup, cooling time, Doppler, etc.) are in
`PRISM_Simulation_Testing_Requirements.md`.

## Running

Everything runs in the `prism-openmc` Docker image (OpenMC v0.15.3) through
`./run_openmc.sh`. It uses ENDF/B-VIII.0 at operating temperature, mounted from
`/opt/data/openmc/{xs,chain}`. Each container is pinned to one NUMA node (24 cores /
48 threads), minus `RESERVE_CORES` (default 2) physical cores per node kept free for the OS and
the dashboard, so a job gets 44 threads. `NUMA_NODE=0|1` picks the node (default 0),
`RESERVE_CORES=0` gives the whole node, and `THREADS=n` overrides the thread count. Two jobs
can run side by side:

```bash
NUMA_NODE=0 ./run_openmc.sh python -m fuel_cycle.cycle_runner ... &
NUMA_NODE=1 ./run_openmc.sh python build_prism_core.py core_loadouts/prism_haleu.json --deplete
```

```bash
docker build -t prism-openmc .                       # first time / after Dockerfile changes

# Single core: transport, or one depletion cycle
./run_openmc.sh python build_prism_core.py core_loadouts/prism_breeder.json [--profile quick]
./run_openmc.sh python build_prism_core.py core_loadouts/prism_breeder.json --deplete

# Fresh-core loading search to a target k
./run_openmc.sh python -m fuel_cycle.loading_search core_loadouts/prism_breakeven.json --k-target 1.03

# Multi-cycle closed fuel cycle (feed, reload mode and k target come from the loadout)
./run_openmc.sh python -m fuel_cycle.cycle_runner core_loadouts/prism_breakeven_k103.json \
    --profile cycle --cycles 20 [--shuffle low_leakage]
# Pin-level bundles + 5 axial zones on the 100 pcm burnup profile
./run_openmc.sh python -m fuel_cycle.cycle_runner core_loadouts/prism_unf_recycle_k103.json \
    --pins --axial-zones 5 --profile burnup --max-step-days 90

# Per-cycle views of a run
./run_openmc.sh python -m fuel_cycle.burnup_map runs/<run> [--cycle N | --all]
./run_openmc.sh python -m fuel_cycle.power_burnup runs/<run> [--cycle N] [--assembly q+1,r-2]
./run_openmc.sh python -m fuel_cycle.shuffle_map runs/<run> [--cycle N] [--compare runs/<other>]
./run_openmc.sh python -m fuel_cycle.mass_balance runs/<run> <loadout>

# Control-rod worth (movable pinned absorbers)
./run_openmc.sh python -m fuel_cycle.rod_worth core_loadouts/prism_breakeven_k103_rods.json [--bank]

# Fresh-fuel comparison matrix
./run_fuel_tests.sh quick [--deplete]

# Pin-design / fuel-volume-fraction sweep
./run_openmc.sh python -m fuel_cycle.vf_sweep run core_loadouts/prism_breeder.json
./run_openmc.sh python -m fuel_cycle.vf_sweep summarize

# Results, geometry figures
./run_openmc.sh python postprocess.py
./run_openmc.sh python visualize_geometry.py [loadout]
```

`--profile smoke|quick|cycle|burnup|standard|production` sets the particle counts and the
depletion schedule (`RUN_PROFILES` in `build_prism_core.py`). `burnup` (50 inactive + 50
active batches of 100,000) targets the ~100 pcm usually accepted for depletion. Spectra use
the ECCO-33 group structure. Output goes to `runs/` and is owned by root, so delete it with
`./run_openmc.sh rm -rf runs/<dir>`. Unit tests are in `tests/`
(`./run_openmc.sh python -m pytest -q tests/`).

### Status dashboard

`status_dashboard.py` serves a live page on port 8050. It shows:

- each NUMA node's CPU load and memory bandwidth (memory bandwidth needs `perf`; the page
  shows the one-time setup);
- the running containers, with their log tails;
- every run's progress, ETA, k / CR / discharge-burnup history and test chips (T1.1, T1.2,
  T1.4, T2.1, T2.2, T5.1, T7.1, T7.4), grouped by mission;
- controls: **Stop** on a running job, **Stop / Cancel** in the queue table, and **Add job…**,
  a form that queues a `cycle_runner` run through `jobq.py add`. `--read-only` removes them.
  Anyone who can reach the port can use them, so keep it on the LAN / Tailscale.

It uses only the standard library and runs on the host, not in Docker. To run it permanently,
install `deploy/prism-dashboard.service` as a systemd user unit (steps in the file).

```bash
python3 status_dashboard.py --serve --host 0.0.0.0     # or the systemd unit
```

### Job queue

`jobq.py` keeps a list of runs and starts the next one whenever a NUMA node is free. A node
counts as busy while any `prism-openmc` container is pinned to it, including runs started by
hand. Jobs can wait for other jobs (`--after`), be pinned to a node, held, reordered or
retried. A cycle run never starts while another container is writing the same run directory.
Jobs run detached, so restarting the scheduler doesn't stop them. The queue appears on the
dashboard. `kick` marks a waiting job for the cloud; no cloud backend exists yet, so such
jobs just wait.

```bash
python3 jobq.py add -- python -m fuel_cycle.cycle_runner core_loadouts/prism_breakeven_k103.json \
    --pins --axial-zones 5 --profile burnup --cycles 20
python3 jobq.py add --after 1 -- python -m fuel_cycle.burnup_map runs/<run>
python3 jobq.py list            # also: show, log, hold, release, top, move, cancel [--kill], retry, restart, remove, kick, pause, resume
python3 jobq.py run             # scheduler; permanently: deploy/prism-jobq.service
```

## Code layout

`ARCHITECTURE.md` explains how these pieces fit together, with data-flow diagrams for each
pipeline.

```
build_prism_core.py      single-core model build, transport / depletion
core_loadouts/*.json     one file per core and fuel cycle
core_maps/               JSON loader, ring/override expansion, count checks
geometry/                assembly + vessel dimensions, hex lattice
materials/tier1_homog.py fuel/blanket/structure materials, Pu/TRU/U vectors, pin designs
fuel_cycle/              cycle runner, batch manager, shuffle planner + map, NFRC, loading
                         search, smeared search model, mass balance, burnup / power-burnup
                         maps, rod worth, VF sweep
missions.json            the seven missions and their Triplett targets
status_dashboard.py      live machine + run + test status page (host, stdlib only)
deploy/                  systemd user unit for the dashboard
postprocess.py           runs/ → results/*.parquet (keff, inventories, tallies, spectra, metadata)
notebooks/               analysis notebooks reading results/
article/                 draft paper
```

## Core geometry

These figures show the breeder core (`prism_breeder`). Regenerate them with
`visualize_geometry.py`, which writes to `figures/geometry/<loadout>/` (not tracked); the copies shown here live in `docs/img/`.

| Breeder (CR 1.23) | UNF recycle (CR 0.72), cf. Triplett 2012 Fig. 8 |
|---|---|
| ![Breeder core map](docs/img/prism_breeder_core_map.png) | ![UNF recycle core map](docs/img/prism_unf_recycle_core_map.png) |

| 3-D cutaway (sodium, vessel, plena hidden) | Absorber, GEM and source columns |
|---|---|
| ![Breeder solid ray trace](docs/img/prism_breeder_raytrace_solid_cutaway.png) | ![Breeder wireframe ray trace](docs/img/prism_breeder_raytrace_wireframe.png) |

![Breeder axial slice](docs/img/prism_breeder_yz_axial.png)

Each assembly is a sodium gap, an HT9 duct and an interior. In the default (smeared) model
the interior is one homogenised material, with volume fractions from the pin design
(`PIN_DESIGNS`: ANL-AFCI-202 driver/blanket designs and Till & Chang Table 14-3). With
`--pins` the interior is an explicit hexagonal pin bundle (slug, bond sodium, HT9 cladding,
wire-wrapped coolant). The pin count and OD are set per assembly type (`"pin_design":
"p217_d0.85"` or a named design), and the pitch is fitted to the duct. Named ANL designs keep
the same heavy-metal loading in both models. Till & Chang designs don't fit this duct at pin
level.

![Assembly close-up](docs/img/prism_breeder_xy_assembly_zoom.png)

All four Triplett cores have 391 assemblies (Table III): 9 control, 3 ultimate shutdown,
1 source, 6 GEMs, 114 reflector and 66 shield, at the Fig. 8 positions. The rod positions are
fixed by the vessel-head actuators.

**Absorbers.** A type with an `"absorber"` entry becomes a movable pinned absorber. A fixed outer
duct holds a moving inner duct (sodium follower, B4C pin bundle, plenum), positioned with
`Cell.translation` by `"insertion"`. The designs are **assumed**, since there are no PRISM
absorber data in `sources/`:

| Design | Pins | Pin OD (cm) | B4C share of the duct interior |
|---|---|---|---|
| `control_37` (control) | 37 | 1.85 | 38 % |
| `shutdown_19` (ultimate shutdown) | 19 | 2.90 | 51 % |

Both use natural boron at 92 % of theoretical density. Withdrawn-core bank worths in the
breakeven core are about 5,000 pcm for control and 600 pcm for shutdown (`fuel_cycle.rod_worth`).

**Internal blankets.** Triplett publishes a map only for the UNF core, so where the 42 internal
blankets go in the other three cores is our own choice: rings 1, 2 and 4. That layout leaves
the ring-3 shutdown rods with little worth (565 pcm). Two alternatives give them enough to shut
the core down alone (quick profile, `core_loadouts/prism_breakeven_rods_ib*.json`):

| Layout (internal blankets) | Pu/HM for k = 1.03 | Shutdown worth (pcm) |
|---|---|---|
| Rings 2 and 5 | 24.3 % | 3,256 |
| Ring 1 and ring 7 | 17.3 % | 4,630 |

The layout is still open for the breakeven, breeder and weapons-Pu cores.

## Loadout format

```json
"layout": {
  "mode": "rings_with_overrides",
  "rings": [
    {"range": [0, 5], "type": "inner_fuel"},
    {"range": [6, 8], "type": "outer_fuel"},
    {"range": [9, 10], "type": "reflector"},
    {"range": [11, 11], "type": "shield"}
  ],
  "overrides": [
    {"q": 0, "r": 0, "type": "source"},
    {"q": 0, "r": 3, "sym": 3, "type": "control"},
    {"q": 0, "r": 7, "sym": 6, "type": "gem"}
  ]
},
"expected_counts": {"inner_fuel": 84, "outer_fuel": 108, "control": 9, "gem": 6}
```

- **Coordinates** are axial `(q, r)` on OpenMC's flat-top lattice, where `(0, n)` is
  straight up. `_gen_qr_map.py` draws a labelled map.
- **`sym`** adds the override's 3- or 6-fold rotational images.
- **`expected_counts`** makes the loader fail if the core does not match. The loader also
  rejects overrides outside the map and positions overridden twice.
- **Other modes:** `"rings"` (no overrides) and `"positions"` (one explicit entry per
  slot).
- **Fuel settings** go in each assembly type's `fuel_params`: `pu_hm_frac`, `pu_vector`,
  `u_vector`, `u235_frac`, `zr_frac` and `pin_design`. The top level of the file can set
  `cycle_length_days`, `active_height_cm` and `pin_design`.

## Status

| Tier | Description | Status |
|---|---|---|
| 1 | Homogenised assemblies, Triplett core layouts, rods/GEMs placed | Done |
| 2 | Per-assembly depletion, batch reloads, NFRC recycle, reload k search, equilibrium | Working; 20-cycle smeared runs done for the four Triplett missions |
| 3 | Pin-level bundles, axial depletion zones, movable pinned absorbers, shuffling, HALEU / reactor-Pu missions | Built and unit-tested; first pin-level burnup-profile runs (UNF recycle, breeder) in progress |

**Benchmarks against Triplett Table II**, from the 20-cycle smeared `cycle`-profile runs (k target
1.03; mean of the last 3 cycles). The status dashboard keeps these current.

| Mission | CR (target, ±5 %) | Avg discharge burnup, MWd/kg (target, ±5) |
|---|---|---|
| UNF recycle | 0.837 (0.72) — fail, +16 % | 76.6 (87.5) — fail |
| Breakeven | 1.129 (1.06) — fail, +6.5 % | 124.9 (106.3) — fail |
| Breeder | 1.179 (1.23) — pass, −4.1 % | 106.3 (106.3) — pass |
| Weapons-Pu | 1.114 (1.00) — fail, +11 % | 135.9 (106.3) — fail |

None of these runs reached the 3-cycle equilibrium test (T7.1), and the `cycle` profile's
~150 pcm k uncertainty is far above the 15 pcm of T5.1. All runs so far used `in_place`
reloading. Discharge burnup in the UNF core ranges from 44 to 100 MWd/kg (ring 8 against
ring 1). The shuffling patterns are meant to narrow that spread, and the pin-level runs show
what heterogeneity does to CR.

Next:

- shuffling A/B runs (in place vs low-leakage vs out-in);
- a rod insertion programme (bank moved to hold k = 1 through each cycle, on the smeared
  search model);
- axial TRU zoning to flatten axial burnup;
- the HALEU missions' first full cycles;
- an internal-blanket layout decision for the non-UNF cores.

All results are provisional until the Triplett benchmarks pass. Runs made before 2026-11-01
used room-temperature (293.6 K) cross sections. Runs made before 2026-11-15 used a hex frame
that put rods, GEMs and notches in the wrong lattice slots. Runs made before 2026-12-04 used
an asymmetric startup stagger and ad-hoc 7-group spectrum bins.
