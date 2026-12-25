# Campaign 2 test plan (draft, updated 2026-12-24)

What campaign 2 has to demonstrate, the runs that demonstrate it, and what counts as a pass. Decisions and evidence are in
`CAMPAIGN2_PLAN.md`; the full test definitions are in `PRISM_Simulation_Testing_Requirements.md`. No campaign run has been queued.

## Status

| Item | State | Evidence or next step |
|---|---|---|
| GPU code | **Fixed on both hosts,** agrees with the CPU; gate closed | S0.5 |
| Triplett's percentages | **Decided:** wt% of fuel alloy | S0.1 |
| Batch settings | **Agreed** and in the loadouts; searches use 8 inactive batches after the rod-move test | S0.4 |
| Driver pins and mass | **Decided 2026-12-25:** `anl_abr_driver` for B1, `anl_sprism_driver` for the rest; shorter cycles accepted | S0.3 |
| Startup cores | **Contents set 2026-12-25**; loading checks running (`c2load_*`) | S0.6, stage 2 |
| Equilibrium shutdown margin, UNF and breeder | **Decided 2026-12-25:** 37 × 2.10 cm rod pins everywhere, B1 TRU cut by 0.35 wt%; the breeder's standard pin brings it within the limit | S0.6 |
| Runner changes | All built and unit-tested; low-statistics trial running, GPU checks to do | Stage 1 |
| Loading checks, rehearsals | Not started | Stages 2 and 3 |

**Order of work:** S0.3 pins → S0.6 startup content → stage 1 runner changes → stage 2 loading checks → stage 3 rehearsals → wave 1.
Runner changes don't depend on the pin results and are built; their GPU checks come next.

## Questions to answer

1. **Benchmark:** does the model reproduce Triplett's four cores at Triplett's fuel content (conversion ratio, burnup, cycle length)?
2. **Transition:** can each startup fuel reach EG24, with reloads made only of recovered TRU and uranium?
3. **Makeup:** how much external fissile material does each startup fuel need, and in which reloads?
4. **Operability:** does every cycle stay critical on the control bank, and shut down with one rod stuck?

HALEU once-through sits outside question 2. It is the comparison point for Kemmerer Unit 1.

## Runs

All are pin-level with 5 axial zones, rod programme, `low_leakage` shuffle and strict GPU mode. Reload content is fixed; startup content is lower
where S0.6 requires it. Every transport gets a new recorded seed.

**Benchmarks:** follow the published pattern. External makeup is allowed and reported.

| Run | Fuel and makeup | Layout | Reload TRU, wt% of alloy | Same, wt% of heavy metal | Driver batches | Design cycle | Benchmark CR |
|---|---|---|---|---|---|---|---|
| B1 UNF burner | LWR UNF TRU, Triplett's fissile share | UNF burner | 18.55 inner / 22.35 outer (Triplett 18.9 / 22.7) | 20.6 / 24.8 | 4 | 365 d | 0.72 |
| B2 Breakeven | Pu, Triplett's fissile share | Breakeven | 21.1 | 23.4 | 3 | 700 d | 1.06 |
| B3 Breeder | Pu, Triplett's fissile share | Breeder | 20.9 | 23.2 | 3 | 700 d | 1.23 |
| B4 Weapons-Pu consumption | Weapons-grade Pu | Breakeven | 18.3 | 20.3 | 3 | 790 d | 1.00 |
| B5 HALEU once-through | HALEU | Current HALEU layout | 16.5 % U-235 in uranium | — | 3 | Result | — |

Loadouts: `prism_c2_*.json` (`bench/make_campaign2_loadouts.py`). B4 and E3 are the same simulation, so one run
(`prism_c2_b4_weapons_pu`) counts for both (user, 2026-12-25): eight runs in all.
**B2 and B3 are nearly the same input today** (same layout and pin, 0.2 wt% apart). Triplett lists the same assembly counts for both. They stay separate
runs, each modified on its own during its campaign (decision 24); until then expect the same conversion ratio from both.

**Startup fuels → EG24:** our tests. Each must reach reloads made only of recovered TRU and uranium.

| Run | Startup fuel | Layout | Fuel content to try first (wt% of alloy) | Design cycle |
|---|---|---|---|---|
| E1 LWR UNF → EG24 | LWR UNF TRU | Breakeven | Startup: S0.6 search. Reloads: recovered TRU first, content searched for bank-out k = 1.04 | 700 d |
| E2 Reactor-Pu → EG24 | Reactor-grade Pu | Breakeven | As E1 | 700 d |
| E3 Weapons-Pu → EG24 (B4's run) | Weapons-grade Pu | Breakeven | 18.3 % TRU | 790 d |
| E4 HALEU → EG24 | HALEU | Current HALEU layout, no internal blankets | 16.5 % U-235 startup; reloads: recovered TRU, plus HALEU to bank-out k = 1.05, U-235 ≤ 19.75 % | Result |

E1 and E2 use our own fuel mixes, which hold less fissile Pu than Triplett's (0.558 and 0.669 of TRU, against about 0.597 and 0.748). The same
percentage is therefore a weaker core, so their reload content is searched instead of fixed (user, 2026-12-25; decision 23).

**Length:** up to 12 cycles, ending early once T7.3 and T7.5 pass. A weaker startup core may lengthen the approach to equilibrium.

## Stage 0: settle the model

| ID | Check | Exit criterion | Status |
|---|---|---|---|
| S0.1 | Basis of Triplett's percentages | One basis chosen | **Closed:** per alloy (user, 2026-12-24) |
| S0.2 | Pin/search offset | Cause known, CPU and GPU agree | **Closed:** GPU code bug, fixed |
| S0.3 | Driver pin and heavy-metal mass | A pin chosen for each core; T2.1 expected to pass, or its deviation accepted in writing | **Decided 2026-12-25;** jobq #87–89 still finishing |
| S0.4 | GPU run profiles | Seed-to-seed spread agrees with the quoted σ; trimmed − full k within 50 pcm; inactive batches tested after a rod move | **Mostly done** |
| S0.5 | GPU build gate, for every new GPU build or geometry feature | CPU and GPU k within 3σ, with σ of the difference ≤ 35 pcm, for the five cases below | **Closed 2026-12-25 (jobq #101):** GPU − CPU −22 ± 24, −4 ± 33, −4 ± 26, −18 ± 32 pcm |
| S0.6 | Startup content (new) | Each core's startup content passes stage 2, and its equilibrium BOC k is within the stuck-rod limit | **Contents set;** loading checks running |

### S0.1: weight basis

The paper only says "wt%". Per heavy metal, UNF, breakeven and weapons-Pu can't reach their cycle length. Per alloy, UNF can, and breakeven and
weapons-Pu come within 600–800 pcm. The full table is in `CAMPAIGN2_PLAN.md`.

### S0.2 and S0.5: GPU build

The GPU code kept old position data when a neutron crossed certain surfaces, so models with pins and movable rods read 300–1,000 pcm low. That
explains campaign 1's changing pin/search offset. The true offset (pin − smeared) is about +260 to +290 pcm in the UNF startup core.

| Case (patched build) | GPU − CPU | σ limit met? |
|---|---|---|
| Fresh UNF, pins + rods, bank out | +14 ± 31 pcm | Yes |
| Fresh UNF, pins + rods, bank in | −61 ± 50 pcm | **No, needs a longer run** |
| Fresh UNF, smeared + rods, bank out | −51 ± 38 pcm | **Just misses; needs a longer run** |
| Pins without movable rods | Not rerun: the bug doesn't affect this case | **To run once** |
| Depleted breeder, pins + 5 zones, 3 seeds per code | −15 ± 28 pcm | Yes |

In the depleted core, core-wide fission rates agree within about 0.1 %. Assembly power differs by 1.4 % between codes, the same as between two seeds of
one code (1.3–1.5 %). So one solve carries about 1 % noise in each assembly's power, and single-step peaks shouldn't be read more finely.

### S0.3: driver pin and heavy-metal mass

Burnup depends almost entirely on power, time and driver mass, so fuel content can't fix it. Campaign 1 missed Triplett in all four cores. Expected
burnups for the other pin are scaled by driver mass, at full power:

| Core | Pin now | HM per driver | Burnup | Pin under test | HM per driver | Expected burnup | Triplett (T2.1 ± 5) |
|---|---|---|---|---|---|---|---|
| B1 UNF burner | `anl_abr_driver` | 62.5 kg | 77 with 3 batches, 102 with 4 | `anl_hcr_driver` | 73 kg | 87 | 87.5 |
| B2 Breakeven | `anl_sprism_driver` | 98.0 kg | 131 | `anl_hcr_driver` | 119 kg | 108 | 106.3 |
| B3 Breeder | `anl_hcr_driver` | 118.8 kg | 109 | `anl_sprism_driver` | 98 kg | 132 | 103.2 |
| B4 Weapons-Pu | `anl_sprism_driver` | 98.0 kg | 140 | `anl_hcr_driver` | 119 kg | 115 | 106.3 |

**Startup results so far** (smeared, all-fresh, per alloy; depletion still running):

| Core | k, pin now | k, pin under test | Stuck-rod margin now | Stuck-rod margin, pin under test |
|---|---|---|---|---|
| B1 UNF burner | 1.137 | 1.211 | −6,202 pcm | −12,511 pcm |
| B2 Breakeven | 1.102 | 1.200 | −3,140 | −11,913 |
| B3 Breeder | 1.194 | 1.092 | −11,381 | −2,564 |
| B4 Weapons-Pu | 1.096 | 1.197 | −2,693 | −11,642 |

- The heavier pin adds about 10,000 pcm to breakeven and weapons-Pu, which need only 600–800. **It fixes burnup but probably leaves too much reactivity
  to shut down safely, even at equilibrium.** An in-between pin looks more likely.
- **B1's heavier pin is ruled out (jobq #90 finished 2026-12-24).** Estimated equilibrium BOC k is 1.147, bank out, against a stuck-rod limit of 1.041 with
  today's rods: about 8,900 pcm too much, and the larger rod pins recover only about 1,000. B1 keeps `anl_abr_driver`, and its burnup miss is reported.
- On the standard pin, the breeder's startup k is about the same as breakeven's.
- **Capacity factor is not a lever: runs use 100 % between refuellings (user, 2026-12-24).** Thermal storage or batteries follow the grid, so the
  reactor stays at full power. Only driver mass is left to match burnup at Triplett's cycle length and batch count.
- Driver mass that would match Triplett's mean burnup at full power: B1 about 73 kg, B2 121 kg, B3 125 kg, B4 129 kg. For B1 and B2 that is about
  the `anl_hcr_driver` loading; B3 and B4 need slightly more.
- **Decided 2026-12-25: the lighter pins.** Interim estimates from jobq #87–89: with `anl_hcr_driver`, equilibrium BOC k is 1.121 (breakeven) and 1.119
  (weapons-Pu) against stuck-rod limits of 1.039. With `anl_sprism_driver` the breeder's is 1.021 against 1.052. Estimated equilibrium cycles, smeared model:
  554 d (breakeven), 512 d (breeder), 633 d (weapons-Pu), or 73–80 % of design, so T1.5 is expected to fail. Burnups scaled to those lengths: 104, 97 and 112 MWd/kg.
- Heavier drivers probably raise the CR as well, so T1.4 and T2.1 have to be judged together.

### S0.6: startup content

At Triplett's content, every all-fresh core stays above k = 1 with the whole bank in. Startup cores need less TRU, and reloads then move
to Triplett's content. Equilibrium has to pass too. These estimates use k at the average fuel age, at full power, with today's pins:

| Core | Estimated equilibrium BOC k, bank out | Highest k that keeps the stuck-rod margin | Result |
|---|---|---|---|
| B1 UNF burner | 1.069 | 1.051 | **Too high by about 1,800 pcm** |
| B2 Breakeven | 1.027 | 1.054 | Fits |
| B3 Breeder | 1.115 | 1.040 | **Too high by about 7,500 pcm** |
| B4 Weapons-Pu | 1.024 | 1.053 | Fits |

A weaker startup core doesn't help B1 and B3 at equilibrium. The options are a lighter pin, or stronger control rods (our rod design is assumed;
positions are fixed). Redo this table with each chosen pin.

**Larger control-rod pins (tested 2026-12-24, jobq #91–93, `bench/rod_pins.py`).** Smeared, all-fresh alloy cores, 90 % B-10, 5M-history GPU
transports. Worth is Δk/k between rods out and in; the statistical error on each is about 50–100 pcm. The limit is a point estimate for the
1,000 pcm margin, without 2σ, the pin/search offset, or end-of-life boron loss.

| Rod pins | B4C share of the rod | Bank worth less the stuck rod, UNF / breakeven / breeder (pcm) | Highest bank-out k, UNF / breakeven / breeder |
|---|---|---|---|
| 37 × 1.85 cm (today) | 38 % | 5,794 / 5,867 / 4,801 | 1.050 / 1.051 / 1.040 |
| 37 × 2.10 cm | 50 % | 6,750 / 6,522 / 5,306 | 1.061 / 1.059 / 1.045 |
| 19 × 2.95 cm | 53 % | 6,739 / 6,583 / 5,262 | 1.061 / 1.059 / 1.045 |

About 30–38 % more boron gives 10–16 % more worth. The two larger designs perform the same, so 37 × 2.10 cm is preferred: its thinner pins
run cooler. In reactivity, the equilibrium gap falls from 1,670 to about 700 pcm for UNF and from 6,510 to about 6,010 pcm for the breeder.
Both cores also end the cycle with reactivity to spare. By the linear estimate, running to bank-out k = 1.002 stretches the UNF cycle by about 29 %
and lowers its BOC k by about 1,570 pcm, which closes the gap; the breeder's 65 % longer cycle gives about 2,860 pcm, which does not. But the longer UNF cycle would take burnup from
about 102 to 130 MWd/kg, further from Triplett's 87.5. **Alternative for UNF:** keep 365 days and cut TRU by about 0.3–0.4 percentage points (from 18.9/22.7 wt%;
scaled from the difference between the per-HM and per-alloy cores), which departs slightly from the fixed content. Not decided.
Weapons-Pu was not run (it already fits).

**Startup contents (2026-12-25, `bench/startup_content.py`, jobq #94–108), written into the loadouts.** Fresh core, smeared, 37 × 2.10 cm rods. The last column takes
off 280 pcm for the pin/search offset and 2σ; T3.6 needs 1,000 pcm. Boron loss with age (1,500 pcm assumed) is not included and would leave every core but HALEU short.

| Core | Startup TRU, atom fraction of heavy metal | Against the reload content | Bank-out k | Highest k that keeps the margin | Margin left |
|---|---|---|---|---|---|
| B1 | 0.184 / 0.221 | 89.7 % | 1.061 | 1.069 | 1,319 pcm |
| B2 | 0.216 | 92.5 % | 1.052 | 1.061 | 1,236 |
| B3 | 0.216 | 93.6 % | 1.052 | 1.061 | 1,343 |
| B4 | 0.189 | 93.5 % | 1.054 | 1.060 | 1,191 |
| B5, E4 | 16.5 % U-235 | same | 1.053 | 1.079 | 2,878 |
| E1 | 0.275 | reloads searched | 1.047 | 1.052 | 1,104 |
| E2 | 0.235 | reloads searched | 1.051 | 1.058 | 1,281 |

### S0.4: run profiles

1M particles per batch gives the best GPU throughput for searches, but a search needs few histories:

| Trimmed search | Active histories | Time | Against an untrimmed 250k search (257 s) |
|---|---|---|---|
| 250k × (5 + 6) | 1.5M | 91 s | 2.8× faster |
| **500k × (4 + 6)** | 3M | 136 s | **1.9× faster, twice the active histories** |
| 1M × (4 + 8) | 8M | 258 s | Same time, five times the active histories |

**Batch counts.** `bench/batch_convergence.py` pooled the per-batch k and source entropy of 364 warm-started and 36 cold-started
campaign 1 depletion solves (pin model, 500k particles per batch):

- *Inactive, warm start:* k is 80 ± 7 pcm off in the first batch and within noise (about 25 pcm) from the second. Entropy settles by about
  the seventh, but its remaining drift is under 0.0004, against 0.2 at a cold start. **3 inactive is enough; we use 5.**
- *Inactive, cold start:* k settles after 12 batches and entropy after about 20. **Keep 20.**
- *Active:* batches scatter by 121 pcm at 500k, with no correlation between neighbours, so σ(k) ≈ 121 pcm / √(active histories / 500k).
  5M histories give about 38 pcm, 10M about 27, and 15 pcm (T5.1) needs about 33M.
- *How many active batches:* the quoted σ is itself uncertain by about 1/√(2(n − 1)): 41 % with 4 batches, 32 % with 6, 24 % with 10, 16 % with 20.
  Below 4, OpenMC gives no combined k, which is why the 2M × (2 + 2) benchmark case failed. **Use at least 6, and 10 or more for a result.**

**First solve of a cycle.** It gives the BOC k that T5.1, T7.3 and the pin/search offset use, so it runs to 15 pcm. That adds about 32 min per
cycle, or 6–7 h over 12 cycles. For the offset it only pays off if the search model is run as precisely at the same rod position: against a
49 pcm search point the offset is still uncertain by 51 pcm, against a 15 pcm one by 21. Settings: `fuel_cycle.gpu_first_active: 65`,
`fuel_cycle.gpu_deplete_warm_inactive: 3` (built 2026-12-24, off by default). `gpu_first_active` also turns on the matching
search solve, which the runner then uses for the offset. S1.4 still has to apply that offset within the same cycle.

A larger batch also makes each inactive batch cost more. For depletion that cancels its throughput gain: at 5M active histories, 500k × (3 + 10)
and 1M × (3 + 5) both take about 455 s, against 506 s today.

| Use | Setting | σ(k) | Status |
|---|---|---|---|
| Rod search, warm | 500k × (8 + 6), `gpu_search_500k` | ~49 pcm | In the loadouts since 2026-12-25. 8 inactive, not 4: after a full bank movement k reads −159 ± 32 pcm with 4 and −71 ± 32 with 8 (jobq #101) |
| Depletion solve, warm | 500k × (3 + 10) | ~38 pcm | Agreed 2026-12-24; about 10 % faster than today |
| First solve of a cycle, cold | 500k × (20 + 65) | ~15 pcm | Agreed 2026-12-24; about 47 min against 14.5 |
| Search model at that same rod position, warm | 500k × (4 + 65) | ~15 pcm | Agreed 2026-12-24; needed for the offset, see above |
| Final k values (T5.1) | 1M × (20 + 35) | ~14 pcm | Large batches pay off here |

Still to test: a rod search starts from the source of a *different* rod position, which these solves don't cover. Compare 2, 4 and 8 inactive
batches after a large bank move, 3 seeds each.

**Seeds.** Every campaign 1 transport used OpenMC's default seed, so part of the batch noise was common to all of them (about 25 of the 121 pcm).
Campaign 2 gives each transport a new seed and records it in `<run>/seeds.jsonl` (`fuel_cycle/seeds.py`).

## Stage 1: runner changes

Each change needs a unit test, plus the check below on a short smeared run.

| ID | Change | Check | Status |
|---|---|---|---|
| S1.1 | Reload at fixed content, no k search (`fixed_reload`), and `driver_cycles` (4 for B1) | Every fresh driver is within 0.05 percentage points of its set value; T4.3 closes to 0.1 % | Built, unit-tested; smeared run to do |
| S1.2 | End the cycle when bank-out k − 2σ reaches 1.002, or at the design length if that comes first (`end_on_k`, `min_cycle_days`) | The chosen end point, checked on the pin model, is ≥ 1.002, and within 100 pcm of it if k ended the cycle | Built, unit-tested; GPU check to do |
| S1.3 | Release fuel by decay heat, turnaround and plant throughput (`cooling_heat_kw`) | Release days match `bench/decay_heat_check.py`: 260 d for the UNF batch, 230 d for breakeven | Built, unit-tested; release and reuse work in the CPU trial (`runs/bench_c2smoke`); GPU check to do |
| S1.4 | Correct the pin/search offset at every step, from cycle 0 (`step_bias`, on by default) | Every step's BOS k is within ±200 pcm of the rod target | Built, unit-tested; GPU check to do |
| S1.5 | Makeup report for each reload (`makeup.json`) | External + recovered + stock change = fabricated, to 0.1 % | Built, unit-tested; closes on three CPU trial reloads; GPU check to do |
| S1.6 | New random seed for every transport | `seeds.jsonl` has one unique seed per transport, continued after a restart | Built, unit-tested; 79 of 79 seeds unique in the CPU trial, across two restarts |
| S1.7 | Restart | A run stopped mid-cycle and resumed gives the same inventories and k as an uninterrupted one, within 2σ | Smeared-search CPU trial resumed mid-cycle (2026-12-24); comparison with an uninterrupted run on the patched build to do |
| S1.9 | Reload at the HALEU cap: accepted with `end_on_k` if BOC k is above the end-of-cycle limit (`capped` in `reload_search.json`); it used to stop the run | E4's rehearsal gets past any capped reload | Built 2026-12-25, unit-tested |
| S1.8 | Separate startup and reload content (`reload_tru_frac`); the loadout's own content is then the startup core's | Cycle 0 holds the startup content; every fresh driver after it holds the reload content | Built, unit-tested; GPU check to do |

## Stage 2: loading checks

One `loading_check` per run on its startup core, with 90 % B-10 rods. All must pass:

- Bank-out BOC k is no higher than the bank can hold with one rod stuck (`k_stuck_rod_max`).
- Stuck-rod margin is at least 1,000 pcm.
- The longest cycle ending at bank-out k ≥ 1.002 is at least 200 days. Cycle 0 may be short.
- U-235 is at most 19.75 % (HALEU runs).
- The estimated equilibrium BOC k at the reload content is also within `k_stuck_rod_max` (new, from S0.6).

HALEU at 16.5 % needs this most. With natural-boron rods it lasted 680 days but failed the stuck-rod check (−554 pcm).

## Stage 3: rehearsals

E1–E4 and B1 run smeared and without axial zones through 6 cycles. That covers the first reload, the first recovered
TRU, the first zero-makeup reload, and the change from startup to reload content. Pass if:

- cycle 1 onwards lasts at least 260 days, so recovered fuel is ready after one cycle;
- external makeup is falling, and is zero by the third reload (E runs; E4 may take longer: report its trend);
- T1.2, T3.6 and T4.3 pass in every cycle.

One pin-level cycle on the patched build then has to finish, including a stop and restart (S1.7), before wave 1.

## Stage 4: pin-level campaign

- **Wave 1:** B1 and E2. Between them they cover both layouts, reprocessing, a benchmark and a transition.
- **Wave 2:** the other six, once wave 1 has finished cycle 2 with T1.2 and T3.6 passing. Campaign 1's failures showed up by then.

If B1's pin or rods aren't settled in time (S0.6), start wave 1 with B2 and E2 instead. That leaves the burner layout untested until wave 2.

### Pass criteria

| Test | Criterion | B1–B4 Triplett | B5 HALEU once-through | E1–E4 startup → EG24 |
|---|---|---|---|---|
| **T1.2a** Critical on the bank | Every step's BOS k within ±200 pcm of 1.000 | ✔ | ✔ | ✔ |
| **T1.2b** Bank to spare | Bank-out EOC k − 2σ ≥ 1.002, every cycle | ✔ | ✔ | ✔ |
| **T1.4** Conversion ratio | Within 5 % of Triplett at equilibrium | ✔ | Report | Report |
| **T1.5** Cycle length (new) | At least 90 % of design at equilibrium; cycle 1 onwards ≥ 260 d where fuel is recycled | ✔ | Report | ≥ 260 d only |
| **T2.1** Mean discharge burnup | Within 5 MWd/kg of Triplett at equilibrium | ✔ | Report | Report |
| **T2.2** Peak discharge burnup | At most 5 % above Triplett | ✔ | Report | Report |
| **T2.3** Fresh fuel enrichment | At its fixed value in wt% of alloy, from the first reload; startup core at its S0.6 value | ✔ | ✔ | ✔ |
| **T2.4** Cooling (changed) | No assembly reprocessed above 5 kW; reload no earlier than cooling + 45 d + plant time | ✔ | — | ✔ |
| **T3.6** Stuck rod | Shutdown margin ≥ 1,000 pcm at 2σ, every BOC; end-of-life margin reported | ✔ | ✔ | ✔ |
| **T4.2** Minor actinides | MA/TRU stable at equilibrium; E runs below B1 | ✔ | — | ✔ |
| **T4.5** Plutonium no longer weapon-grade (new) | Pu-240/Pu-239 > 0.10 by weight in every discharged driver; blankets and the whole batch reported | ✔ | ✔, against Natrium's 0.11 | ✔ |
| **T4.3** Mass balance | Closes to 0.1 % every cycle | ✔ | ✔ | ✔ |
| **T7.3** Equilibrium (changed) | Over 3 cycles: CR varies < 1 %, bank-out BOC k < 100 pcm, cycle length < 5 % | ✔ | ✔ | ✔ |
| **T7.4** Excursion | Rods-in BOC k ≤ 1.010; bank-out BOC k ≤ `k_stuck_rod_max` | ✔ | ✔ | ✔ |
| **T7.5** Zero makeup (new) | External fissile is zero in 3 consecutive reloads and stays zero | Report | — | ✔ |

T7.5 is the main transition result. For each run, report external fissile by reload, the total before zero, and the reload where it
reaches zero.

**T4.5 notes.** It matters most for the runs that start on weapons-grade Pu (B4, E3; Pu-240/Pu-239 about 0.06) and for B5, whose Pu is all bred.
The others start on reactor-type Pu, far above the line. Campaign 1 inventories give a first look (indicative only; faulty GPU build):

| Weapons-Pu core, discharged after | Drivers: lowest / batch | Blankets: lowest / batch | Everything together |
|---|---|---|---|
| Cycle 0 (one cycle in core) | **0.084** / 0.093 | 0.009 / 0.013 | 0.088 |
| Cycle 1 (two cycles) | 0.140 / 0.151 | 0.033 / 0.042 | 0.128 |
| Cycle 4 (three cycles) | 0.249 / 0.267 | 0.078 / 0.100 | 0.203 |

- **Drivers discharged after the first, short stay may fail.** B4 and E3 should expect that, and cycle 0 may be shorter still in campaign 2.
- **Blanket Pu stays at or below the line in every core with blankets.** Reprocessed with the drivers, the mix passes from the second discharge on.
- **The agreement itself is stricter than this test.** The Russian reactors it names must run with a breeding ratio below one or without the radial blanket,
  and spent plutonium fuel may not be reprocessed until a country's disposition is complete. B4 and E3 have blankets and reprocess, so passing
  T4.5 doesn't mean they would comply.
- Tool: `python -m fuel_cycle.disposition runs/<run>`; the runner writes `cycle_NNN/disposition.json`.

### Hold and stop rules

| Event | Action |
|---|---|
| T3.6 fails at any BOC | Stop the run and review its loading |
| T4.3 fails | Stop the run: its inventories can't be trusted |
| T1.2a fails in two consecutive steps | Hold the run and recheck the pin/search offset |
| The GPU build changes | Repeat S0.5 before any further pin-level transport |
| A cycle from cycle 1 onwards can't reach 260 d | Hold the run: recovered fuel won't be ready in time |
| T1.4, T2.1, T2.2 or T4.5 fails | Keep running and report |
| Same failure in both wave 1 runs | Don't start wave 2 |

## Stage 5: equilibrium checks

These run on saved cores from the finished campaign, so they don't delay it.

| Test | Cores | Status |
|---|---|---|
| T5.1 k to ≤ 15 pcm | Equilibrium EOC of every run (BOC comes from each cycle's first solve) | Can run now |
| T5.2 Reaction rates to < 0.5 % | Same solves | Can run now |
| T5.3 Half-length timesteps | One B1 equilibrium cycle | Can run now |
| T3.1 Doppler, T3.3 sodium void, T3.4 β_eff | Startup, first zero-makeup and equilibrium cores | Scripts to be written |

**Not covered by campaign 2:** T3.2 and T3.5 (power coefficient, neutron lifetime), T4.1, T4.4, T5.4, and T6 (EBR-II, OECD/NEA and
independent depletion checks). The last group matters most for publication and needs its own plan.

## Time and computing

- Campaign 1 cycles took 6–7 h (365 d) and 9–12 h (700–790 d) with five to seven runs sharing four GPUs. At those rates, nine runs (now eight)
  take about 1,000–1,100 run-hours, or roughly 9 days with five at a time.
- The precise first solve adds about 32 min per cycle, and its matching search solve roughly 15 min more. Trimmed searches should save more than that.
- Waiting for wave 1's gate adds about a day. Stages 1–3 have not been timed.
- **Noise comes first (user, 2026-12-24): transports stay on the GPUs,** even though a compute2 processor with the same methods is slightly
  faster per solve (366–398 s against 459–474 s). One CPU transport remains, the axial-shape companion in each depletion step (12–14 min).
- Both GPU queue workers run the 2026-12-24 fix for two hosts claiming the same job.

## Choices to confirm

These are the values used above. Each changes a pass criterion or the scope.

1. **Fuel content against cycle length:** content stays fixed and the cycle gets shorter, down to the 260-day floor. Below that the run is
   held for a decision.
2. **T1.5:** 90 % of Triplett's cycle length counts as a pass.
3. **T2.4:** 5 kW per assembly plus turnaround replaces the old "at least 12 months" rule.
4. **T7.1 is dropped:** it requires an EG23 equilibrium before EG24, but these runs start the transition from the first core.
5. **T7.3:** adds cycle length, and uses bank-out k, because rods-in k is held at 1.000 by the search.
6. **Capacity factor: decided 2026-12-24.** 100 % between refuellings and shuffles; storage covers grid demand.
7. **Burnup against shutdown margin: decided 2026-12-24.** The stuck-rod margin is kept, and any burnup miss is reported.
8. **Axial companion: decided 2026-12-24.** Keep it. Short CPU runs are fine; days of full CPU load are not, because the fans get loud.

## Withdrawn campaign 1 results

Campaign 1's physics results came from the faulty GPU build and are not used as evidence. For reference, its last conversion ratios were UNF 0.796,
breakeven 1.121, weapons-Pu 1.072 and breeder 1.175. The bug explains only about 0.4 % of the difference from Triplett. The burnups in S0.3 are
kept because they barely depend on k. A CR still outside its band at equilibrium is a benchmark finding to report, not something to tune away.
