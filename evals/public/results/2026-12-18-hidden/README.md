# Live public benchmark, hidden acceptance tests, 2026-12-18

A record of one live run of the public benchmark harness in hidden acceptance tests mode, kept as
measured.

- Date: 2026-12-18.
- Code: commit `fa6fbae` (the commit that added the mode). Later commits up to the one that added
  this record split the orchestrator into modules without a behaviour change.
- Benchmark: Aider-AI/polyglot-benchmark at commit `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f`,
  Python exercises, the same 22 tasks as the visible-mode run in `../2026-12-18/`.
- Mode: the exercise's test file is not in the worker's workspace. Only the reviewer's throwaway
  copy has it, and the reviewer runs it as the done criterion. Single-model strategies therefore
  work from the instructions alone, with no tests and no reviewer.
- Repeats: 1.
- Roster: `evals/roster_live.yaml`. Worker routes `claude-haiku-5-5` (cheapest), escalating to
  `claude-sonnet-5-5`, and `claude-opus-5-5` (strongest). The cross-family reviewer was
  `gemini-4-hydrogen` on Vertex AI. `review.require_receipt` was on.
- Per-run budget: 0.30 USD. Overall cap: 5.00 USD (not reached).
- Total spend of the whole run: 3.45 USD, of which 0.96 USD was the reviewer.

## Command

The provider keys were set in the environment and the benchmark was fetched first
(`python evals/public/fetch_benchmark.py`). Then, from the repository root:

```bash
PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml --hidden-tests \
  --strategies cheapest,cheap_first,strongest --limit 22 --repeats 1 --task-budget 0.30 --max-cost 5.00
```

It wrote to the default `evals/public/output/live-hidden/`. `results.jsonl`, `report.md` and
`report.json` here are copies of that output, unchanged.

## Notes on single runs

- 11 tasks were rejected once by the reviewer on the cheap route. On 10 of them the cheap route
  revised the work and passed the second review, with no escalation.
- bowling escalated from the cheap route to `claude-sonnet-5-5` with no recorded rejection and was
  solved there. The result row does not record why it escalated; in this harness that happens when
  the cheap worker's reply is cut off at the output limit (`agent.escalate_on_truncation`), but this
  record cannot confirm it.
- paasio is the one `cheap_first` miss: rejected twice on the cheap route, escalated to
  `claude-sonnet-5-5`, and the run budget of 0.30 USD ran out before a review on that route, so it
  ended unreviewed. It never reached `claude-opus-5-5`.
- No accepted run lacked a passing check receipt, and grading found no false accepts.
