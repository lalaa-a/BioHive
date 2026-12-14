● I wrote the Section 06 tests. Each scenario runs our system (BIO-HIVE) and a simple baseline on exactly the same orders and records the Input,
  Baseline, Result and Metric fields the brief asks for. All 20 tests pass, in about 2 minutes. Nothing is committed yet.

  The two scenarios
  - 01 Normal: 30 random orders, one every 6 s on average, 1 to 3 lines each, with a normal mix of priorities.
  - 02 Stress:
    - 30 % more orders in the same time window (39 orders).
    - Aisle B-02 blocked from 30 s to 150 s.
    - The stock records for both racks holding SKU-310 claim 3 more units than are really there. The system only finds out when a picker arrives.
  - Baseline: B1 greedy, where a central controller sends each task to the nearest free worker. The central optimizer (B2) is also in the report for
    context. The orders come from their own random generator, so every controller gets identical orders at identical times; a test checks this.

  Results over 10 seeds (mean ± 95 % confidence interval; in results/section06.md)

  ┌────────────────────────────────────┬────────────────┬────────────────┬─────────────────────┐
  │                                    │    BIO-HIVE    │   B1 greedy    │     Difference      │
  ├────────────────────────────────────┼────────────────┼────────────────┼─────────────────────┤
  │ Normal: order cycle time           │ 74.3 ± 12.3 s  │ 107.0 ± 23.1 s │ −30.5 % (p = 0.021) │
  ├────────────────────────────────────┼────────────────┼────────────────┼─────────────────────┤
  │ Normal: travel per unit picked     │ 13.1 m         │ 28.3 m         │ −53.5 %             │
  ├────────────────────────────────────┼────────────────┼────────────────┼─────────────────────┤
  │ Stress: order cycle time           │ 109.4 ± 10.9 s │ 174.0 ± 18.1 s │ −37.1 % (p < 0.001) │
  ├────────────────────────────────────┼────────────────┼────────────────┼─────────────────────┤
  │ Stress: 95th-percentile cycle time │ 225.8 s        │ 321.6 s        │ −29.8 %             │
  └────────────────────────────────────┴────────────────┴────────────────┴─────────────────────┘

  - In both scenarios every order completed, with no invariant violations and no message errors.
  - In the stress runs, every wrong stock record was found and corrected, and no mover passed through the blocked aisle.

  What the tests check
  - Both controllers get the same input, and a run gives the same results again from its seed.
  - The stress input really has 30 % more orders in the same window.
  - Every order completes safely in both scenarios.
  - In the stress runs, the wrong stock records are found and corrected, and nobody passes through the blocked aisle.
  - Cycle time, the slowest 5 % of orders and travel per unit are better than B1. Each speed claim must hold on the average and on at least 4 of 5 seeds,
    so one lucky seed can't carry it.
  - The report contains all four required fields for both scenarios.

  Things to know before you use these numbers
  - On-time rate: it is close to 100 % for every controller (0.990 against 0.993 in normal conditions). It doesn't tell them apart, so the test only
    checks that BIO-HIVE is no more than 2 points worse, and the report says so.
  - The blocked aisle is closed only to through traffic: a picker whose task is in that aisle still goes in (13 times over the 10 seeds). The code was
    already written to work this way before my changes. A full closure is the separate aisle safety stop. If your write-up says "blocked", you may want
    to word it that way.
  - These numbers include the movement and packing changes from the previous step, which are also not committed yet.

  Files
  - section06.py defines the scenarios and writes the report: run python section06.py --seeds 10.
  - tests/test_section06.py holds the tests.
  - results/section06.md is the generated report.
  - README.md gets a new row in its test table.