# Evaluation report (mock mode, simulated)

SIMULATED. The mock provider passes or fails each task from a hash at the same rate for every route, so these numbers do not compare strategies. They show that the harness runs.

Repeats: 1.

## Summary

| Strategy   | Runs | Passed | Failed | Truncated | Pass rate (scored) | Total cost USD | Total latency s |
|------------|------|--------|--------|-----------|--------------------|----------------|-----------------|
| cheapest   |   17 |     10 |      7 |         0 |                59% |       0.001642 |            9.71 |
| strongest  |   17 |     16 |      1 |         0 |                94% |       0.025872 |           10.60 |
| by_role    |   17 |     12 |      5 |         0 |                71% |       0.007126 |            9.93 |

## Per task

| Task | Task type | cheapest | strongest | by_role |
|---|---|---|---|---|
| cod_duplicate_invoices | coding | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 0/1 |
| cod_expiry_days | coding | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| cod_line_total | coding | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 0/1 |
| cod_parse_sku | coding | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 0/1 |
| cod_vat_split | coding | mock-small-a 0/1 | mock-large-a 1/1 | mock-small-a 0/1 |
| drf_dispute_email | drafting | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| drf_one_line_summary | drafting | mock-small-a 0/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| drf_shift_note | drafting | mock-small-a 0/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| ext_allergens | extraction | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| ext_dates | extraction | mock-small-a 0/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| ext_delivery_lines | extraction | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| ext_invoice_header | extraction | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-a 1/1 |
| rev_wrong_total | review | mock-small-a 1/1 | mock-large-a 1/1 | mock-small-b 1/1 |
| rsn_duplicates | reasoning | mock-small-a 0/1 | mock-large-a 1/1 | mock-large-b 1/1 |
| rsn_margin | reasoning | mock-small-a 0/1 | mock-large-a 1/1 | mock-large-b 0/1 |
| rsn_price_check | reasoning | mock-small-a 1/1 | mock-large-a 0/1 | mock-large-b 1/1 |
| rsn_qty_mismatch | reasoning | mock-small-a 0/1 | mock-large-a 1/1 | mock-large-b 1/1 |

## Method

- cheapest and strongest send every task to one fixed route (lowest input plus output price; highest tier).
- by_role sends each task to the roster default for its task type, the deterministic choice the orchestrator falls back to.
- Each run is one model call scored by programmatic checks. Coding tasks run the returned function against test cases in a subprocess; that is not a security sandbox.
- A reply cut off at the task's max_tokens is counted as truncated, not as a failure, and is left out of the pass rate; it means the output limit was too small.
- This small task set checks the pipeline end to end. It does not separate the models, so it supports no claim about which strategy is better.
- Regenerate with `python evals/run_eval.py --mock`.
