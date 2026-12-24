# Campaign 2 plan (draft, 2026-12-23)

Campaign 1 = jobq #65–71 (`camp_*`): seven missions, pins, five axial zones, GPU depletion, 8 cycles. Five are still
running, so the numbers below cover finished cycles only (4–6 for most missions, 3 for the breeder, 0 for HALEU).
Nothing here has been applied to a loadout or a running job.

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
- Reactor-Pu in the breakeven layout is the breakeven mission, so those two merge.
- HALEU also needs internal blankets, but they take driver slots, and HALEU is already near its 19.75 % cap without
  them. It may have to start in today's layout and change over; the runner can't change layout mid-run.
- The first reload is always one full external batch, because nothing has been reprocessed yet: about 700–900 kg, against
  1,900–2,500 kg in the startup core. Only the second reload is "small". Cooling plus reprocessing is modelled as one cycle,
  whatever its length, so shortening early cycles also shortens it. It should be set in days.

**Triplett's percentages need their basis confirmed.** We treat them as TRU per heavy metal. If the paper means per fuel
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

## Proposed missions

| Mission | Startup | Reloads 1–2 | Later |
|---|---|---|---|
| RG-Pu → EG24 (breakeven; replaces reactor-Pu) | Reactor-grade Pu | Recovered TRU + RG-Pu makeup | Recovered TRU + U |
| UNF TRU → EG24 | LWR spent-fuel TRU, breakeven layout | Recovered TRU + UNF TRU makeup | Recovered TRU + U |
| WG-Pu → EG24 | Weapons-grade Pu | Recovered TRU + WG-Pu makeup | Recovered TRU + U |
| HALEU → EG24 | HALEU, layout to be settled | Recovered TRU + HALEU makeup, probably more than two reloads | Recovered TRU + U |
| HALEU once-through | HALEU | HALEU | HALEU |
| Breeder (optional) | Reactor-grade Pu | Recovered TRU + RG-Pu makeup | Recovered TRU + U, surplus TRU tracked |

## Work before launch, in order

1. **Confirm the basis of Triplett's Table II percentages** (paper).
2. **Find the cause of the pin/search offset** (issues 3, 4): one UNF BOC core, pin and smeared, bank in and out, GPU and CPU.
3. **Loading checks** of each startup source in the breakeven layout at the fixed enrichment, HALEU included.
4. **Runner changes:** fixed-enrichment reloads; end a cycle when the bank-out k reaches 1.002 instead of at a fixed length;
   cooling + reprocessing time in days; for HALEU, a fixed reload enrichment and possibly a mid-run layout change.
5. **Correct the pin/search offset at every depletion step** (T1.2a), measured before the first rod search.
6. **Makeup report and test:** per reload, external fissile by source, TRU recovered, cooling and in stock; pass when external
   fissile is zero for every reload after the transition.
7. **Rehearse** every mission non-pin through the transition, then launch the pin runs that meet T1.2 and T3.6.

## Still open

- Cooling + reprocessing time, in days.
- If a fixed enrichment can't sustain a useful cycle, does the enrichment or the cycle length give way?
- Keep a burner (CR < 1) case as a separate EG23 benchmark against Triplett's UNF core, or drop it?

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

## Cost

Campaign 1 took about 6–7 h per 365-day cycle and 9–11 h per 700–790-day cycle with five to seven missions sharing the
four GPUs. Eight cycles is therefore roughly 2–4 days of wall time at similar loading.
