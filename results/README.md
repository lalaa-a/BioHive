# Member 1 evaluation results

The tables in this folder were produced by `bash results/run_member1_eval.sh`. It runs on evaluation seeds 1000–1029; tuning seeds 100–109 are used only where stated. Each cell is the mean ± 95 % CI over 30 seeds. "p" is a Mann-Whitney U test on mean order time against full BIO-HIVE. **No run had an invariant violation.**

These tables were regenerated after movement slot reservations (D29) were switched on by default: a narrow aisle now takes two movers at a time, and the others wait. Every controller and variant pays that cost; `no_movement_reservations` shows the system without it. The previous tables are in the git history (commit `dbb6d74` and earlier).

| File | What it compares |
| --- | --- |
| `baseline_day1.txt`, `baseline_day1_ablations.txt` | The system **before** Member 1's work (5 seeds), kept for comparison |
| `controllers.txt` | BIO-HIVE vs B1 greedy, B2 Hungarian, B3 no cooperation |
| `ablations.txt` | BIO-HIVE with one mechanism switched off at a time, on 8 scenarios |
| `tuned-v1_tuning_seeds.txt`, `tuned-v1_eval_seeds.txt` | Tuning objective, default vs the Optuna profile |
| `tuned-v1_controllers.txt` | Full KPI table with the tuned profile |
| `tuning/` | Optuna study (`tuned-v1.db`) and its log; the profile itself is `config/profiles/tuned-v1.json` |

The same warning as in the main README applies. This is a toy world: 16 resources, 4 zones, and handling times of 20 s ± 20 %. The numbers compare mechanisms with each other; they say nothing about real warehouses.

## 1. Controllers (`controllers.txt`)

| Scenario | BIO-HIVE | B1 greedy | B2 Hungarian | B3 no coop | BIO-HIVE without reservations |
| --- | --- | --- | --- | --- | --- |
| workload-spike, mean order time | **61.8 ± 0.8 s**, on time 0.96 | 67.8 ± 0.3 (p<0.001), on time 0.94 | 66.7 ± 0.3 (p<0.001) | 67.7 ± 0.5, on time 0.93 | 59.8 |
| random-load | **48.2 ± 3.4 s** | 71.8 ± 8.0 | 63.9 ± 4.8 | 48.2 (identical) | 47.6 |
| coordinator-failure | 75.3 ± 0.4 s | 76.0 ± 0.3 | **72.6 ± 0.3** (p<0.001) | 75.3 (identical) | 75.3 |

- In the zone-C spike, BIO-HIVE is **faster than both central baselines**, and the gap grew with reservations (about 5 s, was 3.5 s): B1 and B2 send more movers into the same narrow aisle (aisle waiting 62 and 53 s per run, against 30 s). BIO-HIVE also travels far less per unit picked: 31 m vs 85 m. Batching and the self-protecting contract net account for most of this (see the ablations).
- The cost of reservations in the spike: +2.0 s mean, p95 84 → 99 s, 4 % of orders late, ETA error 3.4 → 5.4 s.
- In coordinator-failure, B2 (an optimal assignment with the same cost function) is still 3.6 % faster. BIO-HIVE's batching hurts in this scenario (see §2). No narrow aisle fills there.
- B3 is identical to BIO-HIVE wherever no zone advertises: random-load, coordinator-failure, and most scenarios below. Light load creates no reason to cooperate.

## 2. Ablations (`ablations.txt`): what each mechanism buys

| Mechanism switched off | Where it matters | Effect of switching it **off** (vs full) |
| --- | --- | --- |
| Movement reservations (D29) | predictable-wave | order time 82.6 → **75.8 s** (p<0.001); p95 170 → 125 s; on time 0.955 → 0.999; aisle waiting 1,119 s → 0 per run |
| | congestion-loops | 47.2 → **43.6 s** (p<0.001) |
| | workload-spike | 61.8 → 59.8 s (p<0.001); on time 0.96 → 1.0 |
| | random-load, random-load-multiline | 48.2 → 47.6 s, 114.8 → 112.0 s (both n.s.) |
| Batching (A2) | workload-spike | order time 61.8 → **67.8 s** (p<0.001); travel per unit 31 → 64 m; ads per task 0.4 → 1.5; aisle waiting 30 → 62 s |
| | random-load-multiline | 114.8 → 123.1 s (p=0.12, n.s.); travel per unit 10.9 → 13.8 m; zone-C wait 32 → 50 s |
| | coordinator-failure | **75.3 → 73.1 s: batching hurts here** (p<0.001) |
| Look-ahead / queued reservations (A1) | congestion-loops | 47.2 → **59.3 s** (p<0.001); p95 60 → 114 s |
| | random-load | 48.2 → 52.4 s (p=0.01) |
| | random-load-multiline | URGENT order 65 → 104 s; on time 1.0 → 0.988 |
| URGENT pre-emption (Z3) | urgent-preemption | URGENT order 41 → **87 s**, on-time rate 1.0 → 0.83 |
| | random-load-multiline | URGENT order 65 → 90 s |
| Pre-emptive loans (L6) | predictable-wave | 82.6 → **84.9 s** (p<0.001); ads per task 3.19 → 3.53; travel per unit 52 → 56 m |
| Online margin bandit (A4) | workload-spike | 61.8 → 60.9 s (p=0.13, n.s.): **no longer a gain** (it was −1.1 s, p=0.007, before reservations) |
| Expected-gain advertising (A3) and margin, `no_prediction` | random-load-multiline | ads per task 0.65 → **2.48**; messages per task 25.5 → 29.5; order time 114.8 → 119.9 s (n.s.) |
| | predictable-wave | 82.6 → 84.5 s (p<0.001) |
| Field signals vs naive threshold (S6) | noisy-congestion | congestion activations 1.7 → **129**; messages per task 35.6 → 53.6; same order time |
| Cooperation (B3) | workload-spike / predictable-wave | 61.8 → 67.7 s / 82.6 → 91.9 s; on time 0.96 → 0.93 / 0.955 → 0.963 |
| Load-spreading term (`lambda_load = 0`) | all | no significant effect (best p=0.38) |
| Congestion routing (`congestion_edge_penalty = 0`) | congestion-loops | **47.2 → 42.6 s: routing around congestion hurts** (p<0.001), more than before (0.9 s then, 4.6 s now) |

### Findings reported as they are (spec §16.7)

1. **Congestion routing does not pay off in this world.** In the simulator, a congested aisle costs a mover only one `yield_wait_s` pause (2 s) when it enters. The detour through the cross-aisles is longer than that. Avoiding the aisle can only help once the world model slows movers in a crowded aisle (an M2 change). The signal itself still works: one activation per congestion episode, and no flapping under noise.
2. **Batching hurts in coordinator-failure.** The likely reason (not yet traced run by run): with the coordinator down, there is a backlog that the zones' own workers could clear in parallel. Batching gives several of those tasks to one worker, so the last order in the batch waits longer. Without batching, the zones advertise a little (0.13 ads per task) and finish 2.2 s sooner. The `ceil(waiting / idle)` cap limits the damage but does not remove it. Batching only when the route gain exceeds the extra lateness of the last stop would be the next step.
3. **Pre-emptive loans give a small but significant gain.** Over 3 seeds during development the effect looked like zero; over 30 seeds it is −2.3 s (p<0.001; −0.8 s before reservations), with fewer advertisements and less travel. The reactive contract net already brings help within one bid window (2 s), so a loan sent ahead of time can save little more than that.
4. **Several mechanisms are never triggered in some scenarios**, and those rows are identical to full BIO-HIVE. Examples are pre-emption without URGENT orders, loans without a forecast peak, and every congestion mechanism on the star layout. This is expected, not a wiring fault. Each mechanism has at least one scenario where switching it off changes the result.
5. **The load-spreading term does nothing measurable.** Probably because look-ahead puts a busy worker's remaining work into `t_queue`, which already makes that worker cost more, so `lambda_load` adds only a small second penalty on top.
6. **Movement reservations cost the most where a wave of work lands in one narrow aisle.** A narrow aisle is a dead end that holds a quarter of its zone's stock, and two movers fit at once; in predictable-wave, about 1,100 s per run is spent waiting at its entrance. Nothing in allocation or batching knows about the slot yet, apart from the expected wait in the cost model (which every candidate pays alike, since the stock is where it is). Two next steps would help: batching several picks in one narrow aisle onto one mover, and serving waiting movers in order (today whoever asks first after a release gets the slot). In the congestion scenario (four picks in C-04 at once), mean order time is 101 s with reservations against 63 s without (default column of `tuned-v1_eval_seeds.txt`, before and after).
7. **Congestion routing now hurts more** (4.6 s in congestion-loops). Likely reason, not traced run by run: its detours through the cross-aisles pass through more aisles, each of which must now be reserved.
8. **The margin bandit no longer helps in the spike** (n.s.). Likely reason, not traced: its reward counts on-time orders, which aisle waits now make noisier.

## 3. Tuned profile (`tuned-v1_*.txt`)

Optuna TPE ran 60 trials on tuning seeds 100–109, over the scenarios workload-spike, random-load and congestion, with the bandit off.

Tuned values: `lambda_late` 2.73, `lambda_load` 2.24, `lambda_cap` 2.27, `lambda_batt` 4.72, `advertise_min_gain_s` 34.1, `lookahead_s` 50.8, `advertise_margin_s` 54.7.

| Objective (lower is better) | Default (bandit off) | tuned-v1 | Change | p |
| --- | --- | --- | --- | --- |
| Tuning seeds 100–109, all three scenarios | 70.05 | 71.64 | +2.3 % | 0.51 |
| **Evaluation seeds 1000–1029**, all three | 69.78 | 71.46 | +2.4 % | 0.19 |
| – workload-spike | 60.86 | 66.53 | **+9.3 %** | <0.001 |
| – random-load | 48.17 | 47.54 | −1.3 % | 0.71 |
| – congestion | 100.31 | 100.31 | 0 % | 1.0 |

- **tuned-v1 is out of date.** It was fitted before movement reservations, when it gave −1.6 % on the evaluation seeds (−3.9 % in the spike, p<0.001). With reservations it makes the spike 9 % slower. The likely reason (not traced): its larger advertise margin and look-ahead send more movers towards zone C's narrow aisle at once. It needs a new tuning run with reservations on before it is used (`tune.py`); until then, use the default profile.
- The congestion objective rose from 62.9 to 100.3 for both profiles: see finding 6.
- coordinator-failure does not change with the tuned profile (it was not a tuning scenario, and nothing is advertised there).

## 4. Forecast and ETA quality

- **Queue forecast vs the v2.0 linear formula:** MAE of `load_60` is lower for the queue model in both scenarios the test checks, random-load and predictable-wave (e.g. 0.04 vs 0.09 on predictable-wave, seed 1; `test_queue_forecast_beats_the_linear_formula`).
- **Warm start (L1):** with estimators loaded from a previous run, the ETA error of the first five tasks drops in every seed tried during development (e.g. 3.45 → 2.33 s; `test_warm_start_lowers_eta_error`).
- **ETA MAE over a whole run:** 2.9–5.4 s (`eta_mae_s` in `controllers.txt`; 2.9–3.4 s before movement reservations). Waits for a narrow aisle that fills after a task is assigned are the main new error; the cost model adds the expected wait for movers already in, waiting at or heading to the aisle.
