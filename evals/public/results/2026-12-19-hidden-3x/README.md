# Live public benchmark, hidden acceptance tests, three repeats

A record of the hidden acceptance tests run with three repeats, kept as measured. Repeat 1 is the
run of 2026-12-18 in `../2026-12-18-hidden/`, carried over unchanged; repeats 2 and 3 were added
on 2026-12-19 by resuming the same output folder.

- Dates: repeat 1 on 2026-12-18, repeats 2 and 3 on 2026-12-19. The report header shows the date
  of the last write.
- Code: repeat 1 at commit `fa6fbae`. Repeats 2 and 3 at commit `8bd7e1a`; the commits in between
  split the orchestrator into modules and added subscription providers, neither of which changes
  how these routes run. `b8e1b80` only reformatted the code.
- Benchmark: Aider-AI/polyglot-benchmark at commit `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f`,
  Python exercises, the same 22 tasks as the earlier runs.
- Roster: `evals/roster_live.yaml`. Worker routes `claude-haiku-5-5` (cheapest), escalating to
  `claude-sonnet-5-5`, and `claude-opus-5-5` (strongest). The cross-family reviewer was
  `gemini-4-hydrogen` on Vertex AI. `review.require_receipt` was on.
- Per-run budget: 0.30 USD. Overall cap: 11.00 USD (not reached).
- Total spend over the three repeats: 10.22 USD (repeat 1: 3.45 USD, repeats 2 and 3: 6.76 USD),
  of which 2.83 USD was the reviewer.

## Command

The provider keys were set in the environment, the benchmark was fetched
(`python evals/public/fetch_benchmark.py`), and the repeat 1 `results.jsonl` was copied into the
default output folder `evals/public/output/live-hidden/`. Then, from the repository root:

```bash
PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml --hidden-tests \
  --strategies cheapest,cheap_first,strongest --limit 22 --repeats 3 --task-budget 0.30 --max-cost 11.00
```

The harness skipped the 66 runs already in `results.jsonl` and ran the other 132. `results.jsonl`,
`report.md` and `report.json` here are copies of that output, unchanged.

## Per repeat

| Strategy | Repeat 1 | Repeat 2 | Repeat 3 |
|---|---|---|---|
| cheapest | 12/22 | 10/22 | 9/22 |
| strongest | 22/22 | 22/22 | 22/22 |
| cheap_first | 21/22 | 22/22 | 22/22 |

## Notes on single runs

- 37 of the 66 `cheap_first` runs had at least one rejection (41 rejections in all). In 34 of them
  the cheap route revised its work and passed review without escalating.
- 6 runs escalated to `claude-sonnet-5-5`. list-ops (repeat 2) and phone-number (repeat 3) escalated
  after rejections and were solved there. bowling (repeats 1 and 2) and sgf-parsing (repeat 2)
  escalated with no recorded rejection and were solved; the result rows do not record why, and in
  this harness that happens when the cheap worker's reply is cut off at the output limit.
- The one `cheap_first` miss is still paasio in repeat 1 (see `../2026-12-18-hidden/`). paasio
  passed in repeats 2 and 3.
- Every accepted run had a passing check receipt on the final files, and grading found no false
  accepts and no false rejects.
- The one error under `cheapest` is bowling, a reply cut off at the output limit.
