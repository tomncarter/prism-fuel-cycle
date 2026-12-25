# notebooks/

Interactive analysis of the runs under `runs/` (plotly charts, ipywidgets selectors). They read
run directories directly (cycle state, depletion results, statepoints, burnup tables), so they
cover cycle runs, rod programmes, pin-level and GPU runs without `postprocess.py`.

| Notebook | Contents |
|----------|----------|
| `00_run_catalog.ipynb` | Every run: kind, profile, backends, pins/zones/rods/shuffle, progress, ETA of active cycle runs |
| `01_timing_and_cost.ipynb` | Hours per cycle split into phases, histories/s per backend and model, search transports, projected hours / kWh / $ per cycle for any profile |
| `02_cycle_trajectories.ipynb` | BOEC/EOEC k, CR, TRU, reload scale and feed vs cycle across runs; rod bank through each cycle; equilibrium (T7.1) check |
| `03_gpu_vs_cpu.ipynb` | Two runs of one core side by side: k per step (Δ in pcm and σ), inventory differences at EOC and through the cycle, the Np237 BOC check, all `rrtest_*` pairs |
| `04_burnup_and_power.ipynb` | Hex core map (burnup, power, FIMA) by cycle, power vs burnup, peak/mean by cycle, axial zone burnup and `power_axial` shapes |
| `05_inventories.ipynb` | Pu / MA / U / FP masses through a cycle by zone; Pu vector and MA/TRU cycle to cycle |
| `06_spectra_and_leakage.ipynb` | Driver-fuel spectrum per lethargy BOC vs EOC; radial/axial leakage per source neutron |
| `07_pin_level_runs.ipynb` | Pin-level (`__pins`) runs next to their smeared twins: pin − smeared search bias per cycle, k/CR/TRU/reload scale, axial burnup shape, axial peaking core map and local peak burnup, nuclides by axial zone, hours per cycle |
| `08_blanket_breeding.ipynb` | One run's blankets: net fissile change per cycle by zone (drivers vs blankets), hex map of fissile gain / Pu/HM / Pu240/Pu per blanket, fissile and Pu grade through a cycle, buildup with residence and the discharged blankets, Pu/HM by axial zone, blanket gain across runs |
| `09_assembly_tracker.ipynb` | One assembly from loading to discharge: path across the core map, power and burnup per step, fissile/Pu/MA masses and Pu vector, burnup by axial zone and cycle, decay heat against the 5 kW limit, the assemblies loaded with it |
| `10_axial_power_and_rods.ipynb` | Rod-programme (`__rods`) runs: animated axial power shape as the control bank withdraws, every step overlaid, height–time map with the absorber tip, axial offset and Fz against insertion for every cycle, drivers next to the rods vs away |
| `11_solid_core.ipynb` | Solid 3-D core (hex prisms at the run's real resolution): power, burnup, Pu, fissile change, MA at every depletion step, rods at height, cut-away wedge, slice, threshold, hover |
| `12_rod_placement_error.ipynb` | Rod-programme runs: k minus the rod target at every step against the ±200 pcm limit, split into search miss and model offset, the same error in cm of bank travel, pattern by cycle and step, all runs compared |

Shared code is in `../analysis/` (`runs`, `timing`, `compare`, `maps`, `style`, `pins`, `breeding`, `tracker`, `rods`, `solid`, `placement`); keep notebook
cells thin and put reusable loaders there.

## Editing

The notebooks are generated, with outputs cleared, by `_build.py`. Change a notebook there, then

```bash
./run_openmc.sh python notebooks/_build.py            # rewrite the .ipynb files
./run_openmc.sh python notebooks/_build.py --execute  # and execute each one as a smoke test
./run_openmc.sh python notebooks/_build.py --only 09  # one notebook; the others keep their saved outputs
```

Edits made in JupyterLab are overwritten by the next build, so copy any change worth keeping
back into `_build.py`.

## Running

JupyterLab runs permanently on port 8888 (`deploy/prism-jupyter.service`, the `prism-openmc`
image, repo mounted at `/work`). The image includes plotly and ipywidgets (added 2026-12-16);
restart the service after rebuilding the image.

Timing data: cycles run after 2026-12-16 write `cycle_NNN/timing.json` (exact phases, every
search transport); older cycles are estimated from the saved solves' run times and file times.

The tables from `postprocess.py` (`results/*.parquet`) are still written for the morning
processing and `article_figures.py`; these notebooks don't need them.
