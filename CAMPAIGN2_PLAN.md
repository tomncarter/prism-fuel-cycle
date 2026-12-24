# Campaign 2 plan (draft, 2026-12-23)

Campaign 1 = jobq #65–71 (`camp_*`): seven missions, pins, five axial zones, GPU depletion, 8 cycles. Five are still
running, so the numbers below cover finished cycles only (4–6 for most missions, 3 for the breeder, 0 for HALEU).
Nothing here has been applied to a loadout or a running job. Tests and pass criteria: `CAMPAIGN2_TEST_PLAN.md`.

## What campaign 1 showed

| # | Issue | Evidence | Status |
|---|---|---|---|
| 1 | **Reload targets are too low for the transition cycles.** The bank comes out before the end of the cycle and the core finishes subcritical | Bank out at day 439 and 498 of 790 (weapons-Pu cycles 1, 2), 421 and 532 of 700 (breakeven 1, 2), 309 of 365 (UNF 1, 2; reactor-Pu 1). EOC k as low as 0.979. Shortfall shrinks in later cycles | Cause clear |
| 2 | **HALEU reloads hit the 19.75 % enrichment cap** | Best k 1.0534 against 1.055 (once-through), 1.0519 against 1.060 (EG24); both runs stopped after cycle 0 | Cause clear |
| 3 | **The pin model and the search model disagree, by mission and through the cycle** | BOC pin − search: −490 to −880 pcm (UNF, reactor-Pu), about −390 (HALEU), within about ±260 (breakeven, breeder, weapons-Pu). It drifts, e.g. −93 to −346 within weapons-Pu cycle 1. Cycle 0 has no correction, so UNF and reactor-Pu ran 500–900 pcm subcritical | **Cause unknown** |
| 4 | **That offset changed sign.** The December CPU run of UNF, rods out, read +180 to +430 pcm | Trimming is unlikely to be the cause: breakeven without it read −150 to −200, about the same as with it. GPU vs CPU, rods in vs out and 90 % B-10 all changed together | **Cause unknown** |
| 5 | **Conversion ratio is above Triplett** (T1.4 allows ±5 %) | Latest finished cycle: UNF 0.78 vs 0.72, breakeven 1.137 vs 1.06, weapons-Pu 1.065 vs 1.00; breeder 1.204 vs 1.23 passes. Still falling in some missions | Not studied |

Working: the stuck-rod margin (T3.6) is 2,700–4,700 pcm in every finished cycle against 1,000 required, so there is
shutdown margin available to pay for higher reload targets.

## Decisions (user, 2026-12-23)

1. HALEU cycles may be shorter than 700 days.
2. Enrichments are fixed to Triplett's values; the loading is no longer searched for k. Cycle length becomes a result.
3. Early cycles may be shortened too.
4. Every startup fissile source except HALEU once-through transitions to EG24. External fissile makeup is limited to the
   early cycles, while the first discharges cool and are reprocessed; recovered TRU is used as soon as it is available.
   Later reloads are recovered TRU + U only. The makeup needed per early cycle is a primary result.

5. (2026-12-24) Cooling ends when an assembly's decay heat is below 5 kW; cooling plus reprocessing is expected to take
   6–12 months.
6. (2026-12-24) Keep the UNF burner core as the Triplett benchmark. Campaign 2 = that benchmark + every startup fuel (LWR UNF
   TRU, HALEU, reactor-Pu, weapons-Pu) with on-site reprocessing.
7. (2026-12-24) Trim the search transports too, and size the run profiles for the GPUs (about 1M particles per batch).
8. (2026-12-24) Reprocessing happens in a shared 100 t/year plant. HALEU once-through is fixed at 16.5 % U-235.
9. (2026-12-24) The limit is 5 kW per assembly. Turnaround basis: *Plentiful Energy* on the EBR-II Fuel Cycle Facility, 1964–69: 45 days
   on average from receipt to return to the reactor, some fuel within 30; 100 kg a month on average, 245 at peak. The book also shows
   a 100 t/year plant.
10. (2026-12-24) HALEU once-through stays, as the guidepost for Kemmerer Unit 1; the breeder stays, as part of the Triplett benchmark.
11. (2026-12-24) Two separate groups. The **benchmarks** (Triplett's four cores and HALEU once-through) follow their own published pattern.
   **Our tests** are the startup fuels, each on its way to EG24. A benchmark no longer doubles as a startup-fuel run.
12. (2026-12-24) Benchmark cores match Triplett's fissile-Pu share as well as his TRU content; both readings of "wt%" are tested.
13. (2026-12-24) Campaign 1's running jobs were stopped and its physics results withdrawn: the GPU code tracked neutrons wrongly in
   pin models with movable rods (k 300–1,000 pcm low, so the bank came out too early). Files are kept. **Every campaign 1 k, burnup,
   conversion ratio, makeup and swing quoted below is provisional.**

## What the decisions imply

**The equilibrium core has to breed its own fissile.** External TRU per reload, campaign 1 pin runs (kg):

| Core | CR (latest cycle) | 1st reload | 2nd | Later reloads |
|---|---|---|---|---|
| Breakeven (reactor-Pu startup) | 1.14 | 862 | 83 | 0 |
| Breeder (reactor-Pu startup) | 1.20 | 885 | 24 | 0 |
| Weapons-Pu | 1.07 | 686 | 42 | 0 |
| UNF recycle (burner core) | 0.78 | 901 | 77 | 87–160, every reload |
| Reactor-Pu (burner core) | 0.76 | 781 | 107 | 114–161, every reload |
| HALEU→EG24 (5-cycle non-pin run) | 0.81 | 4,449 HALEU | 1,872 HALEU | recovered TRU reached only 361–367 kg per reload |

- The breakeven, breeder and weapons-Pu cores already reach zero makeup from the third reload.
- The UNF and reactor-Pu burner cores never will (CR < 1). They need the breakeven layout with internal blankets.
- Reactor-Pu → EG24 uses the breakeven layout but our reactor-grade mix; the breakeven benchmark uses Triplett's fissile share (decision 11).
- HALEU also needs internal blankets, but they take driver slots, and HALEU is already near its 19.75 % cap without
  them. It may have to start in today's layout and change over; the runner can't change layout mid-run.
- The first reload is always one full external batch, because nothing has been reprocessed yet: about 700–900 kg, against
  1,900–2,500 kg in the startup core. Only the second reload is "small". Cooling plus reprocessing is modelled as one cycle,
  whatever its length, so shortening early cycles also shortens it. It should be set in days.

**Read from the paper, 2026-12-24 (Table II, p. 192).** Contents are "wt%", driver fuel only; neither the table nor the text says
whether that is of heavy metal or of the U-TRU-Zr alloy. The user confirmed "by weight"; the denominator is still open. The table also
gives fissile Pu (Pu-239 + Pu-241), which tests our isotope mixes whatever the denominator (`bench/triplett_basis.py`):

| Core | Fissile Pu / TRU, Triplett | Our feed | Fissile Pu / TRU, ours |
|---|---|---|---|
| UNF recycle | 0.595–0.598 | `lwr_sf_tru` | 0.558 |
| Breakeven, breeder | 0.746–0.749 | `reactor_grade` | 0.669 |
| Weapons-Pu | 0.940 | `weapons_grade` | 0.939 |

So at Triplett's TRU content our breakeven and breeder drivers hold about 11 % less fissile Pu than Triplett's, and the UNF drivers about 6 %
less. Breakeven's ratio may describe recycled equilibrium fuel rather than startup fuel; the paper doesn't say. Also from Table II: cycle
lengths 12 / 23 / 23 / 26 months (UNF / breakeven / breeder / weapons-Pu); breeder burnup 103.2 average, 144.0 peak (we had 106.3 and 147).

**Triplett's percentages need their denominator confirmed.** We treat them as TRU per heavy metal. If the paper means per fuel
alloy (10 % Zr included), the TRU/HM is 11 % higher. Estimated bank-out BOC k (search slopes from campaign 1; ±several hundred
pcm, and subject to issue 3):

| Core | Triplett | TRU/HM used now | k if per heavy metal | k if per alloy |
|---|---|---|---|---|
| UNF recycle (inner) | 18.9 % | 20.2 % | 1.015 | 1.039 |
| Breakeven | 21.1 % | 23.7 % | 1.006 | 1.028 |
| Breeder | 20.9 % | 20.1 % | 1.040 | 1.068 |
| Weapons-Pu | 18.3 % | 19.6 % | 1.012 | 1.040 |

Equilibrium swings are about 1,700 pcm over 700 days (breakeven) and 2,650 pcm over 365 days (UNF). Per heavy metal, neither
reaches its design length with bank to spare; per alloy, both roughly do.

## Cooling time from decay heat

`bench/decay_heat_check.py`, campaign 1 assemblies discharged in cycles 3–5, decay-only from their full inventories. The limit is
5 kW per assembly.

| Core | Mean driver at 180 d | Below 5 kW, mean driver | Below 5 kW, hottest driver | Hottest blanket |
|---|---|---|---|---|
| UNF recycle | 4.9 kW | 170 d | **202 d** | — |
| Breakeven | 4.1 kW | 124 d | 159 d | 103 d |
| Breeder | 4.3 kW | 132 d | 157 d | 90 d |
| Weapons-Pu | 3.0 kW | 63 d | 101 d | 124 d |

- So 5 kW takes about 3.5–7 months, which fits the 6–12 month figure once processing is added.
- UNF is slowest because heavy metals (Cm, Am, Pu-238) supply over half of its heat; weapons-Pu has little of them.

### Total delay, discharge to reload

Hottest assembly's cooling + 45 days' turnaround + time to work through the batch in a 100 t/year plant:

| Core | Batch (drivers + blankets) | Cooling | Turnaround | Batch at 100 t/yr | Total |
|---|---|---|---|---|---|
| UNF recycle | 3.6 t HM | 202 d | 45 d | 13 d | **260 d** |
| Breeder | 7.9 t HM | 157 d | 45 d | 29 d | 231 d |
| Breakeven | 7.2 t HM | 159 d | 45 d | 26 d | 230 d |
| Weapons-Pu | 7.1 t HM | 124 d (blanket) | 45 d | 26 d | 195 d |

- **One cycle of delay is right as long as the cycle after each discharge lasts at least about 260 days.** Only then does the first
  reload alone need a full external batch. Cycle 0 can be shorter: its own length doesn't matter, cycle 1's does.
- **Plant size matters for on-site reprocessing.** 100 t/year would serve about 27 of these reactors (each discharges 3.6–4.1 t/year).
  To keep a one-cycle delay, one reactor needs about 11 t/year of capacity on 365-day UNF cycles and about 5 t/year on 700-day
  breakeven cycles. EBR-II's average rate (1.2 t/year) would take six years over one breakeven batch.
- The EBR-II campaign used melt refining on low-burnup fuel, not electrorefining, so 45 days is a target for our process, not a
  demonstrated time.
- Runner rule: compute each assembly's 5 kW day at discharge, add turnaround and plant throughput, and release its TRU at the first refuelling
  after that.

## Campaign 2 missions

**Benchmarks** follow the published pattern: fixed content, and whatever external makeup it takes to hold that content.

| # | Mission | Compared with | Startup and makeup fuel | Reloads |
|---|---|---|---|---|
| B1 | UNF burner | Triplett, CR 0.72 | LWR UNF TRU, fissile share matched | Recovered TRU + UNF TRU, every reload |
| B2 | Breakeven | Triplett, CR 1.06 | Pu, fissile share matched | Recovered TRU + U; makeup only if the content needs it |
| B3 | Breeder | Triplett, CR 1.23 | Pu, fissile share matched | Recovered TRU + U; surplus TRU tracked |
| B4 | Weapons-Pu consumption | Triplett, CR 1.00 | Weapons-grade Pu | Recovered TRU + weapons-grade Pu as needed |
| B5 | HALEU once-through | Kemmerer Unit 1 guidepost | HALEU, 16.5 % U-235 | HALEU, no reprocessing |

**Startup fuels → EG24** are our tests: external makeup in the early reloads only, then recovered TRU + U.

| # | Mission | Startup | Early reloads |
|---|---|---|---|
| E1 | LWR UNF → EG24 | LWR UNF TRU, breakeven layout | Recovered TRU + UNF TRU |
| E2 | Reactor-Pu → EG24 | Reactor-grade Pu, breakeven layout | Recovered TRU + reactor-grade Pu |
| E3 | Weapons-Pu → EG24 | Weapons-grade Pu, breakeven layout | Recovered TRU + weapons-grade Pu |
| E4 | HALEU → EG24 | HALEU, layout to be settled | Recovered TRU + HALEU |

HALEU once-through: campaign 1 used a searched 15.7 %. With enrichments now fixed, the natural value is Natrium's published 16.5 %, which
`prism_haleu.json` / `prism_haleu165_rods.json` already use. It is still a PRISM core at 840 MWth, so it is a comparison with Kemmerer, not
a model of it.

## Work before launch, in order

1. **Settle the denominator of Triplett's Table II percentages.** The paper doesn't say; `loading_check` runs on both readings are under way.
2. **Done: cause of the pin/search offset** (issues 3, 4). The GPU code didn't clear old position data on surface crossings. A patched build
   agrees with the CPU (UNF startup core: +14 ± 31 pcm bank out, −61 ± 50 pcm bank in). Still to do: install it on both hosts.
3. **Loading checks** of each startup source in the breakeven layout at the fixed enrichment, HALEU included.
4. **Runner changes:** fixed-enrichment reloads; end a cycle when the bank-out k reaches 1.002 instead of at a fixed length;
   the 5 kW cooling rule above; for HALEU, a fixed reload enrichment and possibly a mid-run layout change.
5. **Correct the pin/search offset at every depletion step** (T1.2a), measured before the first rod search.
6. **Makeup report and test:** per reload, external fissile by source, TRU recovered, cooling and in stock; pass when external
   fissile is zero for every reload after the transition.
7. **Rehearse** every mission non-pin through the transition, then launch the pin runs that meet T1.2 and T3.6.

## Still open

- E1–E3 content: Triplett's TRU percentages were set for his fissile share. With our mixes, E1 and E2 carry less fissile, so the same percentage may
  not reach a full cycle. The loading checks decide.
- If a fixed enrichment can't sustain a useful cycle, does the enrichment or the cycle length give way?

## Possible future experiments (not scheduled, 2026-12-24)

Neither is needed for the campaign 2 launch, and nothing is built. Both change the geometry, so use new run dirs and don't
apply them to a run in progress.

**A. Fine axial power from the GPU solve, replacing the CPU axial companion.**

- *Change:* split each axial zone's interior cell (`UniverseFactory._fuel_assy`) into 4, giving 20 cells of ~5 cm per
  assembly that keep the zone's bundle and material, so depletion is unchanged. Tally `kappa-fission` with a `CellFilter`
  on them (192 assemblies × 20 = 3,840 bins in the breeder). The fork's `CellFilter` checks every coordinate level.
- *Why not `DistribcellFilter`:* slugs are z-infinite and cut only by the zone cells, so its instances are pins, not axial
  segments. It also takes one cell per filter.
- *Gain:* no companion (~12–14 min of background CPU per step) and 5M active histories instead of 2.5M: median error per
  bin about 1.9 % (scaled) against 2.6 % (breeder cycle 4, step 3). Little wall time, since the GPU rarely waits for it.
- *Test:* one pin-level GPU solve with the split against the same core without it and its companion. Compare k, the
  axial shapes and seconds per solve (extra surface crossings).
- *Then:* teach `plot_axial_power.py`, `power_burnup.py` and `postprocess.py` the cell tally; keep reading old runs.

**B. Specific test pins.**

- *Idea:* pick a few pins in chosen assemblies (e.g. centre, edge and corner of the hottest driver) and follow each one.
  Today every pin in an assembly zone shares one material, so pin-to-pin power and burnup differences aren't resolved.
- *Power only:* a `DistribcellFilter` on the assembly's slug cells gives every pin's power with no geometry change, one
  tally per zone. The fork has the filter, but we haven't tested it.
- *Burnup too:* give each test pin its own universe and depletable material per axial zone in `_pin_bundle`, with its own
  volume, and take that volume off the rest of the bundle. Each pin adds 5 materials to about 960, so a few cost little.
  The reload, shuffle and mass-balance code must still count them as part of their assembly.
- *To decide:* which pins and assemblies, and whether test pins only track the normal fuel or may carry a different
  composition (lead test pins).
- *Statistics:* one pin in a 271-pin bundle gets far fewer scores than its assembly, so check the error before trusting it.

## Run time

Searches take 37–43 % of a campaign 1 cycle: about 21–32 rod-search transports (30–33 %), then the stuck-rod check and reload
search. Three savings:

- **Trim them:** `--gpu-trim-searches` (off by default) leaves out the nuclides the last depletion solve dropped. Benchmark:
  `bench/gpu_batch_search.py`.
- **Fewer of them:** fixed enrichments remove the reload search (4–5 %); a rod search that starts from the previous step's
  slope should need fewer trials than today's roughly two per step.
- **GPU-sized batches:** same benchmark, 250k to 2M particles per batch, search and pin models.

Search model (jobq #73, UNF cycle 7 EOC, one B60). Particles/s is total histories
over wall time, startup included; with 4–8 active batches the quoted σ is itself uncertain.

| Case | Batches (inactive + active) | k | Time | Particles/s |
|---|---|---|---|---|
| Full, 250k | 5 + 6 | 1.00456 ± 0.00054 | 257 s | 11k |
| Trimmed, 250k | 5 + 6 | 1.00322 ± 0.00060 | 91 s | 30k |
| Trimmed, 500k | 4 + 6 | 1.00513 ± 0.00026 | 136 s | 37k |
| Full, 1M | 4 + 8 | 1.00478 ± 0.00024 | 809 s | 15k |
| Trimmed, 1M | 4 + 8 | 1.00511 ± 0.00038 | 258 s | 46k |
| Trimmed, 2M | 2 + 4 | 1.00435 ± 0.00063 | 248 s | 48k |

Trimming is about 3× faster and shifts k by 33 ± 45 pcm at 1M. Throughput levels off at 1M, but a search doesn't need that many
histories: 500k × (4 + 6) takes 136 s. Proposed settings are in `CAMPAIGN2_TEST_PLAN.md` (S0.4).

## Cost

Campaign 1 took about 6–7 h per 365-day cycle and 9–11 h per 700–790-day cycle with five to seven missions sharing the
four GPUs. Eight cycles is therefore roughly 2–4 days of wall time at similar loading.
