# Evaluation report (mock mode, simulated)

SIMULATED. The mock provider passes or fails each task from a hash at the same rate for every route, so these numbers do not compare strategies. They show that the harness runs.

Suite: smoke. Tasks: 17. Repeats: 1.

## Summary

| Strategy   | Runs | Truncated | Passed/scored (rate) | Mean score (n) | Total cost USD | Total latency s |
|------------|------|-----------|----------------------|----------------|----------------|-----------------|
| cheapest   |   17 |         0 |          12/17 (71%) |      0.71 (17) |       0.001642 |            9.71 |
| strongest  |   17 |         0 |          12/17 (71%) |      0.71 (17) |       0.025872 |           10.60 |
| by_role    |   17 |         0 |          12/17 (71%) |      0.71 (17) |       0.007126 |            9.93 |

## By task type

### Pass rate (passed/scored)

| Task type | Tasks | cheapest | strongest | by_role |
|---|---|---|---|---|
| coding | 5 | 3/5 (60%) | 3/5 (60%) | 3/5 (60%) |
| drafting | 3 | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) |
| extraction | 4 | 3/4 (75%) | 3/4 (75%) | 3/4 (75%) |
| reasoning | 4 | 2/4 (50%) | 2/4 (50%) | 2/4 (50%) |
| review | 1 | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |

### Mean score (scored runs)

| Task type | Tasks | cheapest | strongest | by_role |
|---|---|---|---|---|
| coding | 5 | 0.60 (n=5) | 0.60 (n=5) | 0.60 (n=5) |
| drafting | 3 | 1.00 (n=3) | 1.00 (n=3) | 1.00 (n=3) |
| extraction | 4 | 0.75 (n=4) | 0.75 (n=4) | 0.75 (n=4) |
| reasoning | 4 | 0.50 (n=4) | 0.50 (n=4) | 0.50 (n=4) |
| review | 1 | 1.00 (n=1) | 1.00 (n=1) | 1.00 (n=1) |

## Per task

Each cell: route, passed/runs, mean score.

| Task | Task type | cheapest | strongest | by_role |
|---|---|---|---|---|
| cod_duplicate_invoices | coding | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| cod_expiry_days | coding | mock-small-a 0/1 0.00 | mock-large-a 0/1 0.00 | mock-small-a 0/1 0.00 |
| cod_line_total | coding | mock-small-a 0/1 0.00 | mock-large-a 0/1 0.00 | mock-small-a 0/1 0.00 |
| cod_parse_sku | coding | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| cod_vat_split | coding | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| drf_dispute_email | drafting | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| drf_one_line_summary | drafting | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| drf_shift_note | drafting | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| ext_allergens | extraction | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| ext_dates | extraction | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| ext_delivery_lines | extraction | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-a 1/1 1.00 |
| ext_invoice_header | extraction | mock-small-a 0/1 0.00 | mock-large-a 0/1 0.00 | mock-small-a 0/1 0.00 |
| rev_wrong_total | review | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-small-b 1/1 1.00 |
| rsn_duplicates | reasoning | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-large-b 1/1 1.00 |
| rsn_margin | reasoning | mock-small-a 0/1 0.00 | mock-large-a 0/1 0.00 | mock-large-b 0/1 0.00 |
| rsn_price_check | reasoning | mock-small-a 1/1 1.00 | mock-large-a 1/1 1.00 | mock-large-b 1/1 1.00 |
| rsn_qty_mismatch | reasoning | mock-small-a 0/1 0.00 | mock-large-a 0/1 0.00 | mock-large-b 0/1 0.00 |

## Method

- cheapest and strongest send every task to one fixed route (lowest input plus output price; highest tier).
- by_role sends each task to the roster default for its task type, the deterministic choice the orchestrator falls back to.
- Each run is one model call scored by programmatic checks. Coding tasks run the returned function against test cases in a subprocess; that is not a security sandbox.
- Pass means every check passed. The score is the fraction matched: test cases for coding, fields for extraction, planted defects and clean items for review, checks for the other types.
- A reply cut off at the task's max_tokens is counted as truncated, not as a failure, and is left out of the pass rate and the mean score; it means the output limit was too small.
- The smoke suite checks the pipeline end to end. It does not separate the models, so it supports no claim about which strategy is better.
- The task set was written by the repository owner with model assistance. It is small, and the results describe these tasks, these prompts and these model versions on the day of the run, nothing more.
- Each cell rests on few runs (the count is printed next to every rate), so differences between strategies are indicative only and no strategy is shown to be better.
- by_role uses the operator's roster defaults, which are assumptions; the comparison tests those assumptions, it does not prove them.
- Regenerate with `python evals/run_eval.py --mock`.
