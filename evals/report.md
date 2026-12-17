# Evaluation report (mock mode, simulated)

These numbers come from the simulator's designed behaviour. In mock mode a model answers correctly with a probability derived from the example capability scores in the model matrix, and costs and latencies are simulated. They demonstrate that the harness runs and reports; they are not evidence about any real model. Live results are pending.

Every number below is simulated.

## Summary

| Strategy        | Tasks | Passed | Success rate | Total cost USD | Total latency s |
|-----------------|-------|--------|--------------|----------------|-----------------|
| most_expensive  |    12 |     11 |          92% |       0.014637 |            7.12 |
| cheapest        |    12 |      9 |          75% |       0.001226 |            6.64 |
| routed          |    12 |     10 |          83% |       0.008862 |            6.99 |

## Per task

| Task | Capability | Difficulty | most_expensive | cheapest | routed |
|---|---|---|---|---|---|
| drf_dispute_email | drafting | medium | mock-alpha-large pass | mock-alpha-small pass | mock-beta-large pass |
| drf_one_line_summary | drafting | low | mock-alpha-large pass | mock-alpha-small fail | mock-alpha-small fail |
| drf_shift_note | drafting | high | mock-alpha-large pass | mock-alpha-small fail | mock-beta-large pass |
| ext_allergens | extraction | medium | mock-alpha-large pass | mock-alpha-small pass | mock-alpha-small pass |
| ext_dates | extraction | low | mock-alpha-large pass | mock-alpha-small pass | mock-alpha-small pass |
| ext_delivery_lines | extraction | medium | mock-alpha-large pass | mock-alpha-small pass | mock-alpha-small pass |
| ext_invoice_header | extraction | low | mock-alpha-large pass | mock-alpha-small pass | mock-alpha-small pass |
| rev_wrong_total | review | medium | mock-alpha-large pass | mock-alpha-small pass | mock-beta-large pass |
| rsn_duplicates | reasoning | high | mock-alpha-large pass | mock-alpha-small pass | mock-beta-large pass |
| rsn_margin | reasoning | high | mock-alpha-large fail | mock-alpha-small pass | mock-beta-large pass |
| rsn_price_check | reasoning | medium | mock-alpha-large pass | mock-alpha-small fail | mock-beta-large fail |
| rsn_qty_mismatch | reasoning | medium | mock-alpha-large pass | mock-alpha-small pass | mock-beta-large pass |

## Method

- most_expensive and cheapest use one fixed model for every task, chosen by list price (input plus output price per million tokens) among enabled models.
- routed uses the router: the cheapest model whose capability score clears the task's difficulty threshold, with failover along its chain on provider errors.
- Each task is scored by programmatic checks (expected JSON fields, expected flagged items, required phrases, word limits). There is no cross-family review step in the eval.
- Regenerate with `python evals/run_eval.py --mock`.
