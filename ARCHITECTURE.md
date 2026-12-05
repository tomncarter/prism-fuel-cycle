# Architecture

How the PRISM fuel-cycle model is put together: where each piece of the code sits, how
data moves from a JSON loadout to Parquet results, and how the multi-cycle loop keeps
track of every assembly and every gram of heavy metal. For what the project studies and
how to run it, see `README.md`. For the acceptance tests (T1–T7) referenced below, see
`PRISM_Simulation_Testing_Requirements.md`.

## 1. Overview

```mermaid
flowchart LR
    subgraph inputs[Inputs]
        L[core_loadouts/*.json]
        XS[(ENDF/B-VIII.0 HDF5<br/>/opt/data/openmc/xs)]
        CH[(depletion chain<br/>chain_endfb80_fast.xml)]
    end
    subgraph build[Model build]
        LD[core_maps/loader.py]
        MAT[materials/tier1_homog.py]
        GEO[geometry/]
    end
    subgraph drivers[Entry points]
        BPC[build_prism_core.py<br/>one core]
        LS[fuel_cycle.loading_search<br/>fresh-core k search]
        CR[fuel_cycle.cycle_runner<br/>multi-cycle recycle]
        VF[fuel_cycle.vf_sweep]
    end
    OMC[[OpenMC 0.15.3<br/>transport + CECM depletion]]
    subgraph outputs[Outputs]
        RUNS[runs/&lt;tag&gt;/]
        PQ[results/*.parquet]
        FIG[burnup maps, figures]
    end

    L --> LD --> BPC & LS & CR & VF & RW
    MAT --> BPC & CR
    GEO --> BPC & CR
    BPC & LS & CR & VF & RW --> OMC
    XS & CH --> OMC
    OMC --> RUNS
    RUNS --> PP[postprocess.py] --> PQ
    RUNS --> BM[fuel_cycle.burnup_map<br/>power_burnup · shuffle_map] --> FIG
    RUNS --> MB[fuel_cycle.mass_balance]
    RUNS --> DASH[status_dashboard.py<br/>host, live page :8050]
    PQ --> NB[notebooks/]
    RW[fuel_cycle.rod_worth]
```

`missions.json` names the seven fuel-cycle missions (the four Triplett cores, reactor-Pu
disposition, HALEU once-through, HALEU → EG24) and their Triplett targets. The dashboard groups
runs by mission.

The code is in layers, and lower layers never import higher ones:

| Layer | Modules | Imports OpenMC? |
|---|---|---|
| Inputs | `core_loadouts/*.json` | — |
| Pure bookkeeping | `fuel_cycle/state.py`, `batch_manager.py`, `nfrc.py`, `search.py`, `shuffle.py`, `core_maps/loader.py`, `geometry/hexmap.py`, `params.py`, `pins.py`, `absorbers.py` | No (`nfrc.py` uses OpenMC's mass table if it can) |
| Model construction | `materials/tier1_homog.py`, `geometry/universe_factory.py`, `fuel_cycle/smeared.py`, `build_prism_core.build_model*` | Yes |
| Orchestration | `build_prism_core.py` (CLI), `fuel_cycle/loading_search.py`, `cycle_runner.py`, `rod_worth.py`, `vf_sweep.py` | Yes |
| Analysis | `postprocess.py`, `fuel_cycle/burnup_map.py`, `power_burnup.py`, `shuffle_map.py`, `mass_balance.py`, `visualize_geometry.py`, `article_figures.py`, `notebooks/` | Yes |
| Monitoring | `status_dashboard.py` (host Python, stdlib only; reads `/proc`, docker clients, `runs/`) | No |

Because of this split, the bookkeeping (batching, reprocessing, the search) can be tested
on the host without OpenMC. Most of `tests/` does exactly that.

## 2. Runtime environment

```
host (Rocky 10, 2 × 24-core NUMA nodes)
 └─ ./run_openmc.sh  ──docker run──▶  prism-openmc image (openmc/openmc:v0.15.3 + pyarrow, pandas, jupyterlab)
      --cpuset-cpus / --cpuset-mems = one NUMA node minus RESERVE_CORES (default 2) cores
                                      (NUMA_NODE=0|1; 44 threads by default; THREADS=n)
      -v $PWD → /work                 (repo; outputs written as root)
      -v /opt/data/openmc/xs → /xs    (cross_sections.xml, read-only)
      -v /opt/data/openmc/chain → /chain
```

- Every OpenMC command goes through `run_openmc.sh`. The wrapper sets
  `OPENMC_CROSS_SECTIONS`, the OpenMP and BLAS thread counts, and checks that the
  cross-section and chain files exist before it runs anything.
- Each container is pinned to one NUMA node, so two jobs can run side by side without
  sharing cores or memory. `run_overnight.sh` does this with a cycle run on node 0 and
  the fuel-comparison matrix on node 1.
- Two physical cores per node (4 threads) are kept out of each container for the OS, the
  dashboard and builds; `RESERVE_CORES=0` gives a job the whole node. Transparent hugepages are
  `always` on the host, so cross-section tables already sit on huge pages.
- `run_jupyter.sh` starts JupyterLab in the same image for `notebooks/`. It isn't pinned
  to a node.
- `status_dashboard.py` runs on the host, outside Docker, as a systemd user service
  (`deploy/prism-dashboard.service`). It maps each docker client process to its run directory and
  log through `/proc`, samples per-node CPU from `/proc/stat` and memory bandwidth from the IMC
  uncore counters through `perf`, which needs `perf_event_paranoid ≤ 0`.
- `jobq.py` (host, stdlib) is a FIFO queue in `queue/queue.json`, guarded by a file lock. Its
  scheduler (`deploy/prism-jobq.service`) polls every 30 s. It treats a node as busy if any
  `prism-openmc` container is pinned to it, and starts the first ready job (dependencies done,
  run directory not in use) on a free node. That job runs as a detached
  `NUMA_NODE=n DOCKER_NAME=jobq-<id> ./run_openmc.sh …`, and its exit code lands in
  `queue/jobs/<id>.exit`. Backends are pluggable (`BACKENDS`): `local` is the only one so far,
  and a cloud backend would implement the same `busy` / `launch` / `poll` / `kill`.
- Cross sections are evaluated at operating temperature (`settings.temperature =
  interpolation`). `_require_temperatures` refuses to build a model with any material
  left at the 293.6 K default.

## 3. Inputs: the loadout

A loadout JSON file fully describes one core: the layout, the assembly types, and the fuel
in each type. `core_maps/loader.py` turns it into a flat list of positions:

```mermaid
flowchart LR
    J[loadout.json] --> R{layout.mode}
    R -- rings --> RT[ring → type]
    R -- rings_with_overrides --> RT --> OV[overrides<br/>sym 3/6 rotations,<br/>no double-sets, in-map]
    R -- positions --> EX[explicit q,r list]
    OV & EX --> AP["list[AssemblyPosition]<br/>q, r, type, universe,<br/>material_id = type_q±Q_r±R"]
    AP --> CHK{expected_counts?}
    CHK -- mismatch --> ERR[ValueError]
    J --> PD[top-level pin_design →<br/>each fuel_params]
    PD --> AT[assembly_types dict]
```

- **`load_core(path)`** returns `(positions, asm_types)`. **`load_axial(path)`** returns
  the active height and `axial_zones` (`Prism3D`), and **`load_pin_level(path)`** returns
  `pin_level`.
- **Absorber types.** A type with an `"absorber"` entry (an `ABSORBER_DESIGNS` key or a dict)
  and an `"insertion"` gets universe `u_absorber_<type>` (§4.2).
- **The `fuel_cycle` block** (`external_feed`, `reload_mode`, `k_target`, `k_max`, `shuffle`)
  is read only by the `cycle_runner` CLI, as defaults that its flags override.
- **Coordinates** are axial `(q, r)` in OpenMC's flat-top `HexLattice` frame: `(0, n)`
  points straight up, and each ring runs clockwise from the top.
  `hexmap.axial_to_xy` and `ring_angle_sort` must agree with OpenMC on this, and
  `tests/test_hexmap.py` checks every slot against a real lattice.
- **`material_id`** is a stable name for each slot, such as `inner_fuel_q+1_r-2`. The
  cycle runner adds the load cycle (`…_c004`) to name each physical assembly.
- **`fuel_params`** keys the model reads:

  | Assembly kind | Keys |
  |---|---|
  | Drivers | `pu_hm_frac`, `pu_vector`, `u_vector` (a name or a weighted blend), `zr_frac` |
  | Blankets | `u235_frac` |
  | Both | `pin_design` (a `PIN_DESIGNS` key, `"p<pins>_d<OD>"`, or a dict) or `volume_fractions` |

- **Assembly kind comes from the universe.** A type is a driver when its universe is
  `u_inner_fuel` or `u_outer_fuel`, and a blanket when it is `u_internal_blanket` or
  `u_radial_blanket`. Every other universe is structural.

## 4. Model construction

### 4.1 Materials (`materials/tier1_homog.py`)

The inside of each fuel or blanket duct is **one smeared material**: fuel slug, sodium,
and clad/wire steel mixed by volume fraction, each at its theoretical density. The duct
wall and the gap between ducts are separate cells (§4.2), so the pin design's whole-cell
fractions are converted into fractions of the duct interior:

```
PIN_DESIGNS[name]  (whole lattice cell: fuel, bond, coolant, structure)
   └─ recipe_from_cell_fractions()  subtract duct steel + gap sodium, add bond Na
        └─ SmearRecipe(fuel, sodium, steel)   (interior fractions; remainder = void)
             └─ make_smeared_fuel(hm_vec, zr_frac, recipe)  → openmc.Material at T_INTERIOR_K
```

- **Heavy metal (HM).** `make_smeared_driver` combines `U_VECTORS` (blended by
  `resolve_u_vector`) and `PU_VECTORS` according to `pu_hm_frac`. That fraction is clamped
  at 0.35 and multiplied by `FISSILE_SCALE`. `make_smeared_blanket` makes U metal with
  no Zr.
- **The same function, `make_smeared_fuel`, builds every fuel material**: the startup
  drivers, the blankets, and (through `cycle_runner`) the fabricated reloads. A recycled
  assembly therefore uses the same density model as a startup one.
- **Structural materials** are sodium, HT9 (Fe/Cr), steel reflector and shield, B₄C, and
  sodium–steel mixes for the IHX annulus and the two plena. They are kept at the coolant
  temperature or, for the plena, at the inlet and outlet temperatures. Sodium density
  follows Fink & Leibowitz as a function of temperature.
- **`make_materials_from_loadout(asm_types, pin_level=False)`** returns
  `(openmc.Materials, mats_dict)`. It creates one zone-default material per driver or blanket
  universe (`fuel_driver_inner_homog`, and so on) plus the structural set. With
  `pin_level=True` the fuel materials are **slug only** (`FUEL_ONLY` recipe: HM + Zr at
  75 % smear), because the pin geometry supplies the bond, clad and coolant.
- **Absorbers.** `make_b4c` scales B₄C density with the B-10 fraction (2.52 g/cm³ at natural
  boron). `make_na_steel_void` fills the absorber pin plenum.

### 4.2 Geometry (`geometry/`)

**Assembly universe** (`UniverseFactory`): every lattice cell has three regions.

```
 ┌──── pitch 16.142 cm ────┐
 │ sodium (gap, 0.432 cm)  │   background cell  (+duct_outer)
 │  ┌───── HT9 duct ────┐  │   duct cell        (0.394 cm wall)
 │  │ interior material │  │   interior cell    "<name>_interior_region"
 │  └───────────────────┘  │
 └─────────────────────────┘
```

What fills the interior depends on the assembly kind:

| Universe | Interior |
|---|---|
| Fuel / blanket (smeared) | Smeared fuel material |
| Fuel / blanket (`--pins`) | Hexagonal pin bundle (§ below) |
| Fuel / blanket with axial zones | The interior is cut by `ZPlane`s into N cells, each filled with that zone's material (or a bundle of it) |
| Movable absorber (`u_absorber_<type>`) | Moving part, placed by `Cell.translation` (§ below) |
| Control (`u_control`, legacy) | Solid B₄C |
| Ultimate shutdown (legacy) | B₄C at higher density |
| `u_control_withdrawn`, GEM, source | Sodium |
| Reflector, shield | Steel |
| `u_empty` (corner notches) | Sodium only, with no duct |

The PRISM loadouts use `u_control_withdrawn` (rods out). `prism_cr072` puts the legacy
solid-B₄C absorbers in. The `*_rods` loadouts use the movable absorbers.

**Pin bundles** (`geometry/pins.py`, `UniverseFactory._pin_bundle`). A `PinLattice` holds the
pin count, pitch and radii (slug, clad inner and outer) and the steel fraction of the coolant
(wire wrap). The pitch is fitted to the duct as `p = (F_in + OD) / (√3 (R − 1) + 2)`, with the
wire gap `p − OD ≥ 0.05 cm`. Each pin is a slug, a bond-sodium gap, HT9 cladding and a
sodium/steel coolant. The `HexLattice` uses orientation `"x"`, so its flat-top envelope
matches the duct; orientation `"y"` clips the corner pins. Named ANL designs keep the smeared
model's HM loading exactly.

**Movable absorbers** (`geometry/absorbers.py`, `UniverseFactory._absorber_assy`):

```
fixed:   outer HT9 duct ─┐
moving:  interior cell, translation = (0, 0, tip_z),  tip_z = H/2 − insertion·H
           ├─ clearance Na · inner HT9 duct
           ├─ z < 0      : sodium follower
           ├─ 0 … L      : B4C pin bundle (AbsorberDesign: pins, OD, B-10, %TD)
           └─ z > L      : pin plenum (Na / steel / void)
```

Rod positions are fixed by the vessel-head actuators; only the absorber design and the
insertion vary. `control_37` and `shutdown_19` are assumed designs.

**Root geometry** (side view). The build has 9 cells inside vacuum boundaries:

```
 z ▲   ┌───────────── upper end plate (HT9) ─────────────┐ vacuum
   │   │ upper plenum (Na+15% steel)      │ vessel wall  │
   │   ├──────────────────────┬───────────┤   (HT9)      │
   │   │ active core:         │ IHX pool  │              │
   │   │ HexLattice (r ≤ 195) │ Na+30%    │ r 240–244 cm │ vacuum
   │   ├──────────────────────┴───────────┤              │
   │   │ lower plenum (Na+35% steel)      │              │
   │   └───────────── lower end plate (HT9) ─────────────┘ vacuum
```

Dimensions are in `VesselGeom` and `AssemblyGeom` (`geometry/params.py`). The active
height comes from the loadout.

### 4.3 Two model builders (`build_prism_core.py`)

| | `build_model(loadout, profile)` | `build_model_per_assembly(positions, per_asm_mats, base_mats, …)` |
|---|---|---|
| Used by | CLI, `loading_search`, `vf_sweep`, `rod_worth` | `cycle_runner` (cycles and reload searches), `mass_balance` |
| Geometry options | `axial` from the loadout, absorbers from `asm_types` | `axial` (zones), `pin_lattices` (per type, or `None` for smeared), `rods` (universe → `RodSpec`) |
| Fuel materials | One shared material per zone, with volume = count × assembly volume | One material per assembly, with volume = one assembly |
| Tally filters | `CellFilter` on zone interior cells | `MaterialFilter` on per-assembly materials |
| Extra tallies | Fission split by zone, blanket breeding, flux and leakage spectra | `fission_by_assembly` (power shape) |
| Shared tallies | CR production/destruction, TRU fission, leakage | Same |
| Side effects | Writes `core_*.png` and `core_assignment.csv` to the **current directory** | None |

Both builders use the same root cells, a fission source spread uniformly over the active
box, and a 9×9×6 Shannon-entropy mesh. The conversion ratio comes from two tallies:

    CR = (n,γ on U-238 + Pu-240) / (absorption in U-235 + Pu-239 + Pu-241)

Spectrum and leakage tallies use OpenMC's `ECCO-33` group structure (`SPECTRUM_GROUPS`). Run
statistics come from `RUN_PROFILES`. `cycle_runner` uses only the particle counts and builds its
own step list (5, 25, then steps of at most `--max-step-days`):

| Profile | Particles × batches (inactive) | Depletion steps (days) |
|---|---|---|
| `smoke` | 2 000 × 25 (10) | 30, 30 |
| `quick` | 10 000 × 60 (20) | 5, 25, 60, 90, 90, 90 |
| `cycle` | 5 000 × 60 (20) | 5, 25, 60, 90, 90, 90 |
| `burnup` | 100 000 × 100 (50) | 5, 25, 60, 90, 90, 90 |
| `standard` | 10 000 × 80 (20) | 36 × 30 |
| `production` | 5 000 000 × 600 (100) | 36 × 30 |

## 5. Pipelines

### 5.1 Single core: `build_prism_core.py`

```
loadout ─▶ build_model ─▶ export XML to runs/<tag>/ ─▶ write run_info.json
                                │
                 ┌──────────────┴───────────────┐
           (default)                       --deplete
        model.run() → statepoint.N.h5    CoupledOperator + CECMIntegrator
                                          at 840 MWth over the profile's steps
                                          → depletion_results.h5 (resumes if present)
```

`run_tag` is the loadout name, with `__<profile>` added for any profile other than
`standard`. `run_info.json` records the profile, temperatures, `fuel_params`, the
resolved volume fractions and the cross-section path. `postprocess.py` turns this into
`metadata.parquet`.

### 5.2 Fresh-core loading search: `fuel_cycle/loading_search.py`

The search finds one dimensionless **scale** on the driver fissile loading that gives a
target BOC k-eff:

- **Knob** (`search.loading_knob`). With Pu in the drivers, the knob is `tru`: it scales
  `pu_hm_frac` in every driver zone and keeps the inner/outer ratio. With U only, the knob
  is `u_fissile`: it scales the enriched parts of `u_vector`, and DU fills the rest.
- **Bounds** (`scale_bounds`). The upper bound is `Pu/HM ≤ 0.35`, or for uranium, an
  enriched share of the blend no greater than 1. A HALEU core therefore stops at 19.75 %
  U-235.
- **Root finder** (`secant_search`). The first step assumes a fissile worth
  `dk/k ≈ 0.6·dx/x`. Later steps are secants. A point is accepted when
  `|k − target| ≤ max(tol, 2σ)`. The finder returns `converged=False` when it is pinned
  at a bound or runs out of iterations.
- **Output.** `runs/<loadout>__search[__profile]/iter_NN/` holds the trial solves, and
  `search_result.json` holds the result. The searched loadout (the `*_k103.json` files)
  carries a `loading_search` provenance block.

### 5.3 Closed fuel cycle: `fuel_cycle/cycle_runner.py`

This is the Tier-2/3 loop. Each fuel and blanket assembly is its own depletable material (one
per axial zone), and the cycle state is saved to disk after every cycle, so the run can be
restarted. Geometry detail (`pin_level`, `axial_zones`) is fixed per run directory and
recorded in `model_detail.json`.

```mermaid
flowchart TD
    S0[load_or_initialize_state<br/>cycle 0: all fresh, ages dealt per<br/>120° symmetry group so 1/3 of each<br/>zone discharges per refuelling] --> M
    M[build per-assembly materials<br/>• cycle 0: copy of zone default<br/>• fresh: fabricated hm_vec<br/>• otherwise: previous cycle's EOC] --> B
    B[build_model_per_assembly → cycle_NNN/*.xml<br/>+ positions.json] --> D
    D[deplete: CECM, 5 + 25 d then ≤ max_step_days<br/>→ depletion_results.h5, resumable] --> X
    X[read BOEC/EOEC k, BOC/EOC HM,<br/>TRU, MA/TRU, time-weighted CR<br/>update FIMA per assembly, power per slot] --> BM
    BM[BatchManager.step<br/>age +1 · discharge at dwell limit → cooling queue<br/>release cooled → NFRC] --> N
    N[NFRC per released assembly<br/>decay over cooling time → electrorefine<br/>TRU 99.9 % → TRU stock · U 95 % → U stock · rest → waste<br/>haleu_once_through: → stored instead] --> SH
    SH[shuffle: plan_shuffle per strategy<br/>move symmetry groups within a zone<br/>→ shuffle.json] --> RS
    RS[reload search: secant on scale<br/>dry-run fabricate + transport of next core<br/>at search_profile; pin runs on a smeared copy,<br/>target − measured bias → reload_search.json] --> H{converged and<br/>k + bias − 2σ ≤ k_max?}
    H -- no --> HALT[RuntimeError: T7.4 halt]
    H -- yes --> F
    F[fabricate per vacant slot, by reload_mode<br/>tru: TRU/HM = startup × scale,<br/>  TRU stock first, then external feed<br/>haleu_*: HALEU share of U = startup × knob,<br/>  haleu_to_tru also takes all TRU stock<br/>U: recovered U, then DU makeup<br/>blankets: fresh makeup U] --> SAVE
    SAVE[load_fresh · append CycleRecord ·<br/>write cycle_state.json] --> EQ{equilibrium?<br/>3 cycles: ΔBOEC k under 100 pcm,<br/>ΔCR/CR, ΔTRU under 1 %, Δscale under 2 %}
    EQ -- no --> M
    EQ -- yes / max cycles --> END[burnup_map → burnup/<br/>incl. burnup_summary.json]
```

The main design decisions:

- **Unique assemblies, movable within a zone.** Each assembly is named after the slot it
  was loaded into plus its load cycle (`slot_cNNN`), so a fresh one can never inherit an old
  composition. The batch policy is FIFO by age within each zone (`BatchConfig`): drivers
  stay 3 cycles, blankets stay 4 (`--blanket-cycles`), and everything cools for 1 cycle.
- **Shuffling** (`shuffle.py`). At each refuelling the remaining drivers can be rearranged
  (`in_place`, `out_in`, `low_leakage`, `flatten`). A whole 120° symmetry group moves together
  and keeps its rotation, and moves never cross from inner to outer. An assembly's name
  keeps its loading slot. Where it sits in a given cycle is in `positions.json`, which
  `burnup_map` and `article_figures` read. Ranking uses `InCoreEntry.fima` and
  `CycleState.slot_power`, both updated after every depletion.
- **Axial zones.** Assemblies never move axially, so zone k always carries over to zone k.
- **What carries over between cycles.** An assembly enters the next cycle with exactly
  the composition it had at the end of the last one, read from `depletion_results.h5`
  (`Results.export_to_materials`) and including fission products. `cycle_state.json`
  holds no compositions. It holds only the bookkeeping needed to rebuild the next core.
- **Exact fabrication ledger.** A fresh assembly keeps its zone reference's Zr, Na and
  steel atom densities and its **total HM atom density**. Only the HM isotopic vector
  changes (`_fresh_material`), so grams fabricated equal grams loaded.
- **Pyroprocessing model** (`nfrc.py`). All TRU is recovered together, with no separate
  Pu stream. U is recovered separately. Out-of-core decay covers five single-step chains
  (Pu-241→Am-241, Cm-244→Pu-240, Pu-238→U-234, Np-239→Pu-239, Cm-242→Pu-238). External
  makeup uses `PU_VECTORS[--external-feed]`.
- **Reload search.** It starts from the previous reload's scale. Each trial builds the
  next core from copies of the stocks (`dry_run=True`) and then deletes the trial
  directories. The upper bound keeps the reload under 0.35 TRU/HM; for HALEU modes it is
  pure HALEU.
- **Smeared search model** (`smeared.py`, `--search-model smeared`, the default). Pin-level
  runs search on a smeared copy of the same core. Each zone's slug material is mixed with the
  bond Na, HT9 clad and wire/coolant by area fraction, so atoms are conserved. The heterogeneity
  bias (next cycle's pin BOEC k minus the smeared prediction, mean of the last 3) comes off the
  target. `_transport_keff(..., rods=...)` is the same entry point a rod-position search will use.
- **Reload modes** (`RELOAD_MODES`). `tru` is the Pu/TRU default. `haleu_once_through` uses
  HALEU + DU with no reprocessing: discharges go to the `stored` ledger entry.
  `haleu_to_tru` takes all recovered TRU and U, and HALEU tops up the U matrix. Its single
  knob x uses x of the TRU stock when x ≤ 1, and all of it plus HALEU (x − 1) × the startup
  fraction above 1.

**`CycleState`** (`fuel_cycle/state.py`, written to `cycle_state.json`):

```
CycleState
├─ loadout_name, current_cycle
├─ in_core: {material_id → InCoreEntry(q, r, type, cycle_loaded, cycles_in_core,
│                                       position_id, fresh_hm_vec, hm_loaded_g, fima)}
├─ cooling_queue: [CoolingEntry(material_id, type, cycles_remaining, source_cycle, hm_g)]
├─ cycle_records: [CycleRecord(k BOEC/EOEC ± σ, CR, TRU kg, MA/TRU, fissile BOC/EOC,
│                              fresh/external TRU, makeup U, enriched U, TRU stock,
│                              reload scale, predicted k + search_model, …)]
├─ tru_stock_g, u_stock_g          recovered material awaiting fabrication
├─ slot_power                      last cycle's relative power per driver slot
└─ ledger_g                        cumulative: initial_tru/u, external_tru, makeup_u,
                                   enriched_u, nfrc_in, decay_loss, waste, stored, fabricated
```

**Run directory**:

```
runs/<loadout>__cycles[__pins][__z<N>][__sh-<strategy>][__<profile>]/
├─ cycle_state.json
├─ run_config.json     settings of the latest launch (read by the dashboard)
├─ model_detail.json   pin_level, axial_zones (a run can't change them)
├─ cycle_000/  {materials,geometry,settings,tallies}.xml
│              positions.json              (assembly → slot this cycle)
│              openmc_simulation_n{i}.h5   (one per depletion step; CR source)
│              depletion_results.h5
│              shuffle.json                (refuelling: moves, fresh slots, discharges)
│              reload_search.json          (incl. search_target, bias, search_model)
├─ cycle_001/ …
├─ burnup/     burnup.parquet, burnup_zones.parquet, burnup_summary.json,
│              cycle_NNN_burnup.png, power/burnup charts
└─ shuffle/    cycle_NNN_shuffle.png

Restarting resumes at the last saved depletion step. OpenMC reuses that step's predictor
rates but re-runs its corrector transport, so a restart costs about one transport.
```

### 5.4 Pin-design sweep: `fuel_cycle/vf_sweep.py`

For each Till & Chang Table 14-3 design (`tc_d090`–`tc_d120`), the sweep runs a loading
search with only the volume fractions changed, then records the searched TRU fraction and
CR against the values in Triplett Table II. The output goes to `runs/vf_sweep/`, and
`summarize` writes `summary.csv` and `vf_sweep.png`.

## 6. Outputs and analysis

| Tool | Reads | Writes |
|---|---|---|
| `postprocess.py` | Each top-level `runs/<tag>/`: `depletion_results.h5`, the last `statepoint.*.h5`, `materials.xml`, `run_info.json` | `results/{keff,inventories,tallies,spectra,metadata}.parquet`, joined on `run_tag` |
| `fuel_cycle.burnup_map` | Every `cycle_NNN/` of a cycle run | Per-assembly (and per-zone) MWd/kg tables, `burnup_summary.json` (T2.1/T2.2), core maps |
| `fuel_cycle.power_burnup` | Burnup tables + `power_axial` / `fission_by_assembly` tallies | Power-vs-burnup scatter, one assembly's axial zones (estimated split for single-zone runs) |
| `fuel_cycle.shuffle_map` | `shuffle.json`, `positions.json`, loadout | Shuffle figure: EOC burnup, moves, assembly life paths, optional discharge-spread comparison |
| `fuel_cycle.rod_worth` | Loadout with absorber types | `worth.csv`, `worth.png` (integral worth per bank) |
| `status_dashboard.py` | `runs/*`, `missions.json`, `/proc`, `perf` | Live HTML: node load and bandwidth, jobs, run progress/ETA, T-test chips |
| `fuel_cycle.mass_balance` | `cycle_state.json` plus every cycle's results | Pass/fail on whole-system HM closure within 0.1 % (T4.3) |
| `visualize_geometry.py` | Loadout (OpenMC plot mode, no transport) | `figures/geometry/<loadout>/` |
| `notebooks/01–05` | `results/*.parquet` | Criticality, breeding, spectra, leakage, inventories |

Two details of how the analysis tools compute their numbers:

- **Burnup.** A fission removes one HM atom, so `burnup_map` shares each cycle's thermal
  energy among assemblies in proportion to their HM-atom loss, then divides by the HM
  mass each assembly was loaded with.
- **Mass balance.** The check is: initial + external + makeup = burned + in core +
  cooling + stocks + waste + decay loss.

## 7. Tests

`tests/` (pytest; most of it runs without OpenMC):

| File | Covers |
|---|---|
| `test_loader.py` | Every loadout loads and matches `expected_counts`; ring/override rules, `sym`, active height |
| `test_hexmap.py` | `axial_to_xy` and ring ordering agree with a real `openmc.HexLattice` (needs OpenMC) |
| `test_batch_manager.py` | Staggered startup, discharge timing, cooling-queue order |
| `test_nfrc.py` | Electrorefiner splits, decay, fabrication draws and shortfalls |
| `test_search.py` | Secant convergence, noise tolerance, bounds, loading knobs |
| `test_state.py` | JSON round trip of `CycleState` |
| `test_temperature.py` | Every material has a temperature; sodium density |
| `test_pins.py` | Pitch fit, ring counts, pin-level HM loading equals smeared, orientation |
| `test_absorbers.py` | Absorber designs fit, B₄C density, translation places the bundle |
| `test_reload_modes.py` | Enriched-U fabrication; HALEU once-through and HALEU → TRU knobs |
| `test_shuffle.py` | Symmetry groups, symmetric stagger, slot conservation and ordering per strategy, runner hook |
| `test_jobq.py` | Queue scheduling: free-node fill, hand-started containers, pinned nodes, dependencies, run-dir guard, pause/hold/cloud |
| `test_smeared.py` | Smeared copies conserve atoms; area fractions match the pin geometry |

## 8. Known gaps and sharp edges

- **The HALEU reload modes are untested in a full run.** They are unit-tested but haven't
  completed a cycle. The WG-U `fueltest_`/`matchedk_` loadouts have no mission.
- **`postprocess.py` only reads top-level run directories.** Cycle runs keep their
  results in `cycle_NNN/`, so they reach Parquet only through `burnup_map` and
  `cycle_state.json`.
- **`build_model` writes debug maps into the current directory.** That is why
  `core_loading_map.png`, `core_qr_labels.png`, `core_ring_index_map.png` and
  `core_assignment.csv` sit in the repo root and are overwritten on every run.
- **Two settings look configurable but aren't used.** `NFRCConfig.cooling_cycles` is
  never read; the cooling time comes from `BatchConfig`. `FISSILE_SCALE` scales only
  `pu_hm_frac`.
- **Physics assumptions.** The smeared interior temperature is assumed to be 900 K.
  Absorbers are withdrawn during depletion: there is no rod insertion programme yet, so k
  drifts above 1 and CR is slightly high. Absorber designs are assumed. The internal-blanket
  layout of the non-UNF cores is our own choice. Out-of-core decay uses only five chains.
  Results are provisional until the Triplett benchmarks (T6) pass.
- **Pin-level runs are slow.** At about 1,800 particles/s per node, a `burnup` profile transport
  takes about 70 min, so a 12-month UNF cycle takes about 15 h. Depletion tallies roughly double
  the cost of an active batch.
- **Older runs differ.** Runs made before 2026-12-04 used an asymmetric startup stagger, no
  `positions.json` (so `shuffle_map` can't draw them) and 7-group spectra.
- **Legacy code paths remain.** `core_maps/*_assignment.py` and
  `tier1_homog.make_materials()` are from before the JSON-loadout design. Only
  `_gen_qr_map.py` and an unused import in `build_prism_core.py` still reference them.
