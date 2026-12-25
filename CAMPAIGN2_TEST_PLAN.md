# Campaign 2 test plan (draft, 2026-12-24)

What campaign 2 has to demonstrate, the runs that demonstrate it, and what counts as a pass. Decisions and evidence are in
`CAMPAIGN2_PLAN.md`; the full test definitions are in `PRISM_Simulation_Testing_Requirements.md`. Nothing here has been queued.

## Questions to answer

1. **Benchmark:** does the model reproduce Triplett's four cores at Triplett's enrichments (conversion ratio, burnup, cycle length)?
2. **Transition:** can each startup fuel reach EG24, with reloads made only of recovered TRU and uranium?
3. **Makeup:** how much external fissile material does each startup fuel need, and in which reloads?
4. **Operability:** does every cycle stay critical on the control bank, and shut down with one rod stuck?

HALEU once-through sits outside question 2. It is the comparison point for Kemmerer Unit 1.

## Runs

All are pin-level with 5 axial zones, rod programme, `low_leakage` shuffle and strict GPU mode. Enrichment is fixed.

**Benchmarks:** follow the published pattern. External makeup is allowed and reported.

| Run | Fuel and makeup | Layout | Fresh fuel | Design cycle | Benchmark CR |
|---|---|---|---|---|---|
| B1 UNF burner | LWR UNF TRU, Triplett's fissile share | UNF burner | 18.9 % inner / 22.7 % outer TRU | 365 d | 0.72 |
| B2 Breakeven | Pu, Triplett's fissile share | Breakeven | 21.1 % TRU | 700 d | 1.06 |
| B3 Breeder | Pu, Triplett's fissile share | Breeder | 20.9 % TRU | 700 d | 1.23 |
| B4 Weapons-Pu consumption | Weapons-grade Pu | Breakeven | 18.3 % TRU | 790 d | 1.00 |
| B5 HALEU once-through | HALEU | Current HALEU layout | 16.5 % U-235 | Result | — |

**Startup fuels → EG24:** our tests. Each must reach reloads made only of recovered TRU and uranium.

| Run | Startup fuel | Layout | Fresh fuel | Design cycle |
|---|---|---|---|---|
| E1 LWR UNF → EG24 | LWR UNF TRU | Breakeven | 21.1 % TRU, to confirm in stage 2 | 700 d |
| E2 Reactor-Pu → EG24 | Reactor-grade Pu | Breakeven | 21.1 % TRU, to confirm in stage 2 | 700 d |
| E3 Weapons-Pu → EG24 | Weapons-grade Pu | Breakeven | 18.3 % TRU, to confirm in stage 2 | 790 d |
| E4 HALEU → EG24 | HALEU | Set in stage 2 | Set in stage 2, U-235 ≤ 19.75 % | Result |

**Length:** up to 12 cycles, ending early once T7.3 and T7.5 pass. Campaign 1's 8 cycles were not always enough: the UNF conversion
ratio was still changing by 1.9 % over its last three cycles, against the 1 % allowed.

## Stage 0: settle the model

| ID | Check | Method | Exit criterion |
|---|---|---|---|
| S0.1 | Basis of Triplett's percentages | Read Table II in the paper | **Decided 2026-12-24: per alloy.** The paper only says "wt%"; per heavy metal, UNF, breakeven and weapons-Pu can't reach their cycle length (table in `CAMPAIGN2_PLAN.md`). The two differ by 11 % in TRU and 6,400–6,900 pcm in startup k |
| S0.2 | Pin/search offset | One UNF BOC core, 8 transports: pin and smeared × bank in and out × GPU and CPU | **Cause found 2026-12-24:** a missing reset in the GPU code. The patched build agrees with the CPU. True pin − smeared offset is about +260 to +290 pcm |
| S0.5 | GPU build gate (new) | For every new GPU build or geometry feature: CPU and GPU k for pins + movable rods (bank in and out), pins alone, smeared + rods, and one depleted core with reaction rates | Every k within 3σ, with σ of the difference ≤ 35 pcm; no pin run starts on a build that hasn't passed. **2026-12-24, patched build:** depleted breeder core (pins, 5 zones, 3 seeds per code) CPU − GPU = +15 ± 28 pcm, core-wide fission rates within about 0.1 %, assembly-power scatter the same between codes as between seeds. Fresh UNF with the bank in agrees (−61 pcm, GPU − CPU) but the GPU σ alone is 43 pcm, so it needs more histories to meet the 35 pcm limit |
| S0.3 | Driver heavy-metal loading | Compare each pin design with Triplett's burnup, power and cycle length | T2.1 is expected to pass, or its deviation is accepted in writing |
| S0.4 | GPU run profiles | Finish jobq #73, then repeat the chosen settings with 3 seeds | Spread between seeds agrees with the quoted σ; trimmed − full k within 50 pcm; inactive batches tested after a rod move |

**S0.3 is new.** Drivers discharged in cycles 3 onwards show that all four of campaign 1's benchmark cores miss Triplett's burnup:

| Core | Pin design | HM per driver | Mean discharge burnup | Triplett | T2.1 (±5) |
|---|---|---|---|---|---|
| UNF burner | `anl_abr_driver` | 62.5 kg | 77 MWd/kg | 87.5 | Fails low |
| Breakeven | `anl_sprism_driver` | 98.0 kg | 131 | 106.3 | Fails high |
| Weapons-Pu | `anl_sprism_driver` | 98.0 kg | 140 | 106.3 | Fails high |
| Breeder | `anl_hcr_driver` | 118.8 kg | 109 | 103.2 | Fails high (5.8; the target was wrongly 106.3 until 2026-12-24) |

Burnup follows directly from power, time and driver mass, so a new enrichment won't fix it. The likely levers are the pin design
and Triplett's capacity factor (we run at 100 %). Heavier drivers would lower breakeven burnup but probably raise its CR, which is
already too high, so T1.4 and T2.1 have to be judged together.

**Found 2026-12-24: the UNF core runs the wrong batch scheme.** `BatchConfig.prism_unf_recycle` replaces a third of the drivers per cycle;
Triplett's Table II says 0.25. Three 365-day batches give 76.7 MWd/kg, which is campaign 1's 77. Four give 102 at full power, and
Triplett's 87.5 at a capacity factor of about 86 % with our 62.5 kg drivers (or at 100 % with about 73 kg). The paper gives neither
number. Applying 86 % to every core would bring breakeven to about 112, weapons-Pu 120 and breeder 94, so it doesn't fix all four.

**S0.4 so far.** 1M particles per batch gives the best GPU throughput for searches, but a search needs few histories:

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

| Use | Proposed | σ(k) | Status |
|---|---|---|---|
| Rod search, warm | 500k × (4 + 6) | ~49 pcm | Inactive count untested after a rod move |
| Depletion solve, warm | 500k × (3 + 10) | ~38 pcm | Agreed 2026-12-24; about 10 % faster than today |
| First solve of a cycle, cold | 500k × (20 + 65) | ~15 pcm | More precision requested 2026-12-24; about 47 min against 14.5 |
| Search model at that same rod position, warm | 500k × (4 + 65) | ~15 pcm | Agreed 2026-12-24; needed for the offset, see below |
| Final k values (T5.1) | 1M × (20 + 35) | ~14 pcm | Large batches pay off here |

Still to test: a rod search starts from the source of a *different* rod position, which these solves don't cover. Compare 2, 4 and 8 inactive
batches after a large bank move, 3 seeds each.

**Seeds.** Every campaign 1 transport used OpenMC's default seed, so part of the batch noise was common to all of them (about 25 of the 121 pcm).
Campaign 2 gives each transport a new seed and records it in `<run>/seeds.jsonl` (`fuel_cycle/seeds.py`).

## Stage 1: runner changes

Each change needs a unit test, plus the check below on a short smeared run.

| ID | Change | Check |
|---|---|---|
| S1.1 | Reload at fixed enrichment, no k search (built 2026-12-24 with unit tests, `fixed_reload`; also `driver_cycles`, 4 for the UNF benchmark; smeared run still to do) | Every fresh driver is within 0.05 percentage points of its set value; T4.3 closes to 0.1 % |
| S1.2 | End the cycle when bank-out k − 2σ reaches 1.002 | The chosen end point, checked on the pin model, is ≥ 1.002 and within 100 pcm of it |
| S1.3 | Release fuel by decay heat, turnaround and plant throughput | Release days match `bench/decay_heat_check.py`: 260 d for the UNF batch, 230 d for breakeven |
| S1.4 | Correct the pin/search offset at every step, from cycle 0 | Every step's BOS k is within ±200 pcm of the rod target |
| S1.5 | Makeup report for each reload | External + recovered + stock change = fabricated, to 0.1 % |
| S1.6 | New random seed for every transport (built 2026-12-24) | `seeds.jsonl` has one unique seed per transport, continued after a restart |
| S1.7 | Restart | A run stopped mid-cycle and resumed gives the same inventories and k as an uninterrupted one, within 2σ |

## Stage 2: loading checks

One `loading_check` per run on its all-fresh startup core, with 90 % B-10 rods. All four must pass:

- Bank-out BOC k is no higher than the bank can hold with one rod stuck (`k_stuck_rod_max`).
- Stuck-rod margin is at least 1,000 pcm.
- The longest cycle ending at bank-out k ≥ 1.002 is at least 200 days. Cycle 0 may be short.
- U-235 is at most 19.75 % (HALEU runs).

HALEU at 16.5 % needs this most. With natural-boron rods it lasted 680 days but failed the stuck-rod check (−554 pcm).

## Stage 3: rehearsals

E1–E4 run smeared and without axial zones through 6 cycles. That covers the first reload, the first recovered
TRU and the first zero-makeup reload. Pass if:

- cycle 1 onwards lasts at least 260 days, so recovered fuel is ready after one cycle;
- external makeup is falling, and is zero by the third reload (E4 may take longer: report its trend);
- T1.2, T3.6 and T4.3 pass in every cycle.

## Stage 4: pin-level campaign

- **Wave 1:** B1 and E2. Between them they cover both layouts, reprocessing, a benchmark and a transition.
- **Wave 2:** the other seven, once wave 1 has finished cycle 2 with T1.2 and T3.6 passing. Campaign 1's failures showed up by then.

### Pass criteria

| Test | Criterion | B1–B4 Triplett | B5 HALEU once-through | E1–E4 startup → EG24 |
|---|---|---|---|---|
| **T1.2a** Critical on the bank | Every step's BOS k within ±200 pcm of 1.000 | ✔ | ✔ | ✔ |
| **T1.2b** Bank to spare | Bank-out EOC k − 2σ ≥ 1.002, every cycle | ✔ | ✔ | ✔ |
| **T1.4** Conversion ratio | Within 5 % of Triplett at equilibrium | ✔ | Report | Report |
| **T1.5** Cycle length (new) | At least 90 % of design at equilibrium; cycle 1 onwards ≥ 260 d where fuel is recycled | ✔ | Report | ≥ 260 d only |
| **T2.1** Mean discharge burnup | Within 5 MWd/kg of Triplett at equilibrium | ✔ | Report | Report |
| **T2.2** Peak discharge burnup | At most 5 % above Triplett | ✔ | Report | Report |
| **T2.3** Fresh fuel enrichment | At its fixed value, on the basis found in S0.1 | ✔ | ✔ | ✔ |
| **T2.4** Cooling (changed) | No assembly reprocessed above 5 kW; reload no earlier than cooling + 45 d + plant time | ✔ | — | ✔ |
| **T3.6** Stuck rod | Shutdown margin ≥ 1,000 pcm at 2σ, every BOC; end-of-life margin reported | ✔ | ✔ | ✔ |
| **T4.2** Minor actinides | MA/TRU stable at equilibrium; E runs below B1 | ✔ | — | ✔ |
| **T4.3** Mass balance | Closes to 0.1 % every cycle | ✔ | ✔ | ✔ |
| **T7.3** Equilibrium (changed) | Over 3 cycles: CR varies < 1 %, bank-out BOC k < 100 pcm, cycle length < 5 % | ✔ | ✔ | ✔ |
| **T7.4** Excursion | Rods-in BOC k ≤ 1.010; bank-out BOC k ≤ `k_stuck_rod_max` | ✔ | ✔ | ✔ |
| **T7.5** Zero makeup (new) | External fissile is zero in 3 consecutive reloads and stays zero | Report | — | ✔ |

T7.5 is the main transition result. For each run, report external fissile by reload, the total before zero, and the reload where it
reaches zero.

### Where campaign 1 stood on the benchmark CR (withdrawn 2026-12-24: faulty GPU build)

| Core | Latest finished CR | Pass band | Trend |
|---|---|---|---|
| UNF burner | 0.796 | 0.684–0.756 | Rising |
| Breakeven | 1.121 | 1.007–1.113 | Falling |
| Weapons-Pu | 1.072 | 0.950–1.050 | Level |
| Breeder | 1.175 | 1.169–1.292 | Falling, close to the lower limit |

Fixed enrichments will change these. A CR still outside its band at equilibrium is a benchmark finding to report, not something to tune away.

### Hold and stop rules

| Event | Action |
|---|---|
| T3.6 fails at any BOC | Stop the run and review its loading |
| T4.3 fails | Stop the run: its inventories can't be trusted |
| T1.2a fails in two consecutive steps | Hold the run and recheck the pin/search offset |
| A cycle from cycle 1 onwards can't reach 260 d | Hold the run: recovered fuel won't be ready in time |
| T1.4, T2.1 or T2.2 fails | Keep running and report |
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

## Time

Campaign 1 cycles took 6–7 h (365 d) and 9–12 h (700–790 d) with five to seven runs sharing four GPUs. At those rates 12 cycles is
about 3 days for B1 and 5 days for each longer run: roughly 1,000–1,100 run-hours for all nine, or about 9 days with five runs at a time. Cheaper searches should
shorten that. Waiting for wave 1's gate adds about a day. Stages 1–3 have not been timed.

## Choices to confirm

These are the values used above. Each changes a pass criterion or the scope.

1. **Enrichment against cycle length:** enrichment stays fixed and the cycle gets shorter, down to the 260-day floor. Below that the run is
   held for a decision.
2. **T1.5:** 90 % of Triplett's cycle length counts as a pass.
3. **T2.4:** 5 kW per assembly plus turnaround replaces the old "at least 12 months" rule.
4. **T7.1 is dropped:** it requires an EG23 equilibrium before EG24, but these runs start the transition from the first core.
5. **T7.3:** adds cycle length, and uses bank-out k, because rods-in k is held at 1.000 by the search.
