# Testing requirements review (2026-12-17)

`PRISM_Simulation_Testing_Requirements.md` was written for one study: the paper's transition
(startup U-Zr core → EG23 U-Pu-Zr equilibrium → EG24 U-TRU-Zr), 12-month cycles, a 5×10⁶-particle
baseline, 30-day steps, and no explicit control-rod model. The project has moved on:

* seven missions (`missions.json`) with Triplett Table II cycle lengths: 12 months (UNF recycle,
  reactor-Pu), **23 months** (breakeven, breeder, HALEU), **26 months** (weapons-Pu);
* a rod programme that moves a pinned control bank (assumed absorber design) to hold k = 1,
  with reload searches targeting 1.03 **bank out**;
* pin-level bundles, axial zones, shuffling, GPU depletion.

This review asks, test by test, whether the requirement still measures what we want, and what a
change to fuel loading (higher reload target, swing-aware target, shorter startup cycle) would
do to it. It is a proposal: nothing in the requirements file or the dashboard has been changed.

## What the runs show (rod-programme and plain cycle runs, smeared unless noted)

| Run | Cycles | Bank-out EOC k < 1 in | Reload TRU/HM | CR |
|---|---|---|---|---|
| breakeven rods (`cycle` profile) | 0–4 | c0 (0.978), c1 (0.996) | 23.2–25.7% | 1.14–1.22 |
| breakeven rods, GPU (`rodtest_gpu`) | 0–2 | c0 (0.979), c1 (0.994) | 23.6–25.4% | 1.15–1.22 |
| breakeven rods, pins + GPU (#35) | 0 | c0 (0.973) | 25.8% | 1.22 |
| breakeven, no rods (`cycle`) | 0–7 | c0 (0.981), c1 (0.993); ≥1.006 from c2 | 23.3–25.1% | 1.13–1.22 |
| breeder rods | 0–4 | c0 (0.994) | 19.2–21.1% | 1.19–1.28 |
| weapons-Pu rods | 0–4 | c0 (0.979), c1 (0.993) | 18.6–20.6% | 1.07–1.12 |
| UNF recycle rods | 0–4 | none (bank still in at every EOC) | 19.4–24.0% | 0.78–0.80 |

* The shortfall is a **startup-transient** of the long-cycle missions: cycles 0–1 of breakeven,
  breeder and weapons-Pu. From cycle 2 the bank still has reserve at EOC.
* Startup-core swing (breakeven, 700 d, bank out): ≈ 5,000–5,500 pcm. The control bank is worth
  ≈ 5,000 pcm (`rod_worth`, k 1.029 out / 0.979 in), so it can hold a bank-out BOC k of at most
  ≈ 1.05 at k = 1, and `k_max` is 1.04. **No reload target fixes cycle 0 at 700 d** with this bank.
* **Breakeven fails its own benchmark**: Triplett gives TRU 21.1 wt% and CR 1.06; we load 23–26%
  TRU and get CR 1.13–1.14 at equilibrium. Loading more TRU to cover the swing moves T2.3 further off.
  The swing and the benchmark gap probably share a cause in the model (internal-blanket map is a
  project choice; absorber design assumed; leakage), which is worth finding before tuning loadings.

`fuel_cycle.loading_check` (new) measures, per startup core: bank worth, bank-out k(t) through the
cycle, swing, the longest cycle ending at k ≥ 1 + margin, the BOC k a full-length cycle needs, and
whether the bank can hold it.

## Test by test

| Test | Today (dashboard) | Problem | Loading relevance | Proposal |
|---|---|---|---|---|
| **T1.1** BOC k in band | Rod runs: BOEC (rods in) within ±200 pcm of the rod target | With rods, BOEC ≈ 1.000 **by construction**: it tests the rod search, not the loading | High: the loading question is the bank-out excess, which T1.1 does not see | Split: **T1.1a** rods-in BOEC within ±200 pcm of the rod target (control check); **T1.1b** bank-out BOC k ≥ the k a full cycle needs (swing + margin) and ≤ what the bank holds minus a shutdown margin |
| **T1.2** EOC k ≥ 1 | Lowest EOEC + 2σ ≥ 1 over the **last 3** cycles | (1) "12-month cycle" for all cores, but Triplett uses 12/23/26 months; (2) startup/transition cycles drop out after 3 cycles, which is where every failure is; (3) with rods still in at EOC, EOEC ≈ 1 ± noise "fails" although the bank has reserve | Direct | "Each cycle reaches its design length (Triplett Table II per mission)": pass if the bank still has insertion at EOC, else bank-out EOC k + 2σ ≥ 1. Apply to **every** cycle; decide whether startup may use a shorter design length **Done 2026-12-23, stricter**: always bank-out EOC k − 2σ ≥ 1.002, plus each step critical within ±200 pcm; startup judged at its shortened length |
| **T1.3** swing stable < 50 pcm | not checked | At ~30 pcm per k (burnup/GPU) a swing has σ ≈ 45 pcm: unmeetable without production statistics | A swing-aware target changes the loading each cycle, which can itself move the swing | Run on production-statistics equilibrium cycles only, or state it as < 50 pcm **or** < 2σ |
| **T1.4** CR vs Triplett ±5% | mean of last 3 | Breakeven 1.13–1.14 vs 1.06 (+7%) fails today | Raising TRU loading lowers CR: a loading fix could "pass" T1.4 for the wrong reason | Keep as the primary benchmark; evaluate together with T2.3 |
| **T2.1/T2.2** discharge burnup | last 3 burnup entries | Startup batches have staggered ages and, if adopted, a shorter first cycle | A shorter startup cycle changes early discharges only | Equilibrium discharges only (as the dashboard already does); say so in the text |
| **T2.3** fresh TRU wt% ±1 | not checked | Breakeven 23–26% vs 21.1% fails | **Defines** the loading: with T2.3 the loading is a benchmark output, not a free knob | Add the check. Decide: is the loading **constrained** to Triplett's (and cycle length/k become the result) or **searched** (and T2.3 reports the deviation)? |
| **T2.4** cooling ≥ 12 months | not checked | "one full irradiation cycle (12 months)": a cycle is 23–26 months for half the missions | none | State it in time: ≥ 12 months after discharge |
| **T3.x** safety coefficients | not implemented | — | Doppler, void worth and β_eff depend on TRU content: they must be computed on whatever loading we settle on | Schedule after the loading decision |
| **T4.x** isotopics, mass balance | partly (MA/TRU tracked) | — | Pu vector and MA/TRU follow the loading | No change |
| **T5.1** k σ ≤ 15 pcm | last BOEC σ | Written for "each transport": searches run at ~55–100 pcm, burnup depletion ~30 pcm; nothing passes | Searches set the loading, so their σ bounds how precisely T1.1b can be met | Apply to the reported BOEC/EOEC k of reference (production) runs; searches justified by the T1.1 band (≤ 100 pcm) |
| **T5.2** rate σ < 0.5% | not checked | (n,2n) core totals sit at 0.4–0.8% σ even at 5M active histories (np237_boc_check) | none | Check on reference runs, with enough active batches for an honest σ (see below) |
| **T6.3** independent depletion | not done | — | none | GPU vs CPU depletion (`rrtest_*`) is a partial substitute, not the ORIGEN/Serpent check asked for |
| **T7.1/T7.3** equilibrium | 3-cycle window | — | A swing-aware target must be damped, or it can prevent equilibrium | Keep; require the target controller to converge |
| **T7.4** BOEC ≤ 1.010 | max BOEC vs the run's **k_max (1.04)** | Mixes a rods-in limit (1.010) with a bank-out search bound (1.04) | Direct | Rods-in BOEC ≤ 1.010 (control); bank-out BOC ≤ bank capacity − shutdown margin (with the USS) |

## Side finding: the GPU (n,2n) "bias" was statistics

np237_boc_check showed every GPU (n,2n) rate 0.8–1.2% low at BOC (−1 to −2σ each). Those five
rates share the same > 5 MeV flux, so they were one correlated ~2σ fluctuation, and `gpu_burnup`'s
10 active batches give only a rough σ. `bench/n2n_check.py` (2026-12-17: same BOC core, ~10⁸
active histories per code, energy-resolved core totals) finds GPU − CPU (n,2n) = +0.03 ± 0.28%
(U235), +0.04 ± 0.16% (U238), −0.02 ± 0.13% (Pu239), −0.03 ± 0.19% (Pu240); flux above 5 / 8 MeV
+0.04 ± 0.08% / −0.08 ± 0.22%; effective (n,2n) cross section flat in energy (no threshold effect).
No fix needed. Lesson for T5.2: judge GPU tallies on more than 10 active batches.

## Decisions needed

1. **Scope**: which missions does each test apply to? The requirements name four configurations
   (startup U-Zr, EG23, EG24 + one); we run seven missions.
2. **Startup cycles**: must cycles 0–1 reach the full design length (T1.2), or may the startup
   cycle be shorter, as real startup cores often are?
3. **Loading as input or output**: constrain fresh TRU to Triplett (T2.3) and report the cycle
   length / k that results, or search the loading and report the T2.3 deviation?
4. **Statistics**: T5.1's 15 pcm for reference runs only?
