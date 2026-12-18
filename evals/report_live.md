# Evaluation report (live)

Live run against the enabled routes in the roster. Costs are computed from the roster prices, which the operator must verify. A small fixed task set is not a general benchmark.

Repeats: 3.

## Summary

| Strategy   | Runs | Passed | Failed | Truncated | Pass rate (scored) | Total cost USD | Total latency s |
|------------|------|--------|--------|-----------|--------------------|----------------|-----------------|
| cheapest   |   51 |     51 |      0 |         0 |               100% |       0.003417 |           46.07 |
| strongest  |   51 |     51 |      0 |         0 |               100% |       0.157312 |           81.60 |
| by_role    |   51 |     51 |      0 |         0 |               100% |       0.082044 |           70.92 |

## Per task

| Task | Task type | cheapest | strongest | by_role |
|---|---|---|---|---|
| cod_duplicate_invoices | coding | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-opus-5-5 3/3 |
| cod_expiry_days | coding | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-opus-5-5 3/3 |
| cod_line_total | coding | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-opus-5-5 3/3 |
| cod_parse_sku | coding | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-opus-5-5 3/3 |
| cod_vat_split | coding | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-opus-5-5 3/3 |
| drf_dispute_email | drafting | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| drf_one_line_summary | drafting | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| drf_shift_note | drafting | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| ext_allergens | extraction | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| ext_dates | extraction | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| ext_delivery_lines | extraction | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| ext_invoice_header | extraction | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-haiku-5-5 3/3 |
| rev_wrong_total | review | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | gemini-3.5-flash-lite 3/3 |
| rsn_duplicates | reasoning | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-sonnet-5-5 3/3 |
| rsn_margin | reasoning | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-sonnet-5-5 3/3 |
| rsn_price_check | reasoning | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-sonnet-5-5 3/3 |
| rsn_qty_mismatch | reasoning | claude-haiku-5-5 3/3 | claude-opus-5-5 3/3 | claude-sonnet-5-5 3/3 |

## Method

- cheapest and strongest send every task to one fixed route (lowest input plus output price; highest tier).
- by_role sends each task to the roster default for its task type, the deterministic choice the orchestrator falls back to.
- Each run is one model call scored by programmatic checks. Coding tasks run the returned function against test cases in a subprocess; that is not a security sandbox.
- A reply cut off at the task's max_tokens is counted as truncated, not as a failure, and is left out of the pass rate; it means the output limit was too small.
- This small task set checks the pipeline end to end. It does not separate the models, so it supports no claim about which strategy is better.
- Regenerate with `python evals/run_eval.py --mock`.
