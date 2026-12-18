# Live public benchmark, 2026-12-18

A record of one live run of the public benchmark harness (`evals/public/`), kept as measured.

- Date: 2026-12-18.
- Benchmark: Aider-AI/polyglot-benchmark at commit `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f`, Python exercises (see `evals/public/benchmark.json`).
- Tasks: 22. `evals/public/task_ids.txt` lists 30 of the 34 Python exercises, in the order given by `random.Random(20261218).shuffle` of the sorted ids. `--limit 22` keeps the first 22 of that list.
- Repeats: 1.
- Roster: `evals/roster_live.yaml`. The worker routes were `claude-haiku-5-5` (cheapest) and `claude-opus-5-5` (strongest, and the roster default for coding). The cross-family reviewer was `gemini-4-hydrogen`. Routes whose key was not set were skipped.
- Per-run budget: 0.30 USD (`--task-budget 0.30`).
- Total spend of the whole run: about 4.47 USD.

## Commands

The provider keys were set in the environment and the benchmark was fetched first (`python evals/public/fetch_benchmark.py`). Then, from the repository root:

```bash
PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml \
  --strategies cheapest,strongest,by_role --limit 22 --repeats 1 --task-budget 0.30

PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml \
  --strategies cheap_first --limit 22 --repeats 1 --task-budget 0.30
```

Both wrote to the default `evals/public/output/live/`. The second invocation appended its rows to the same `results.jsonl` and rewrote the report over all four strategies. Each invocation also had an overall `--max-cost` cap; it did not stop either run and its value is not part of this record.

The code changed between the two invocations: `cheap_first`, the reviewer cost column and the check receipt columns were added after the first three strategies had run. The `by_role` rows therefore carry no receipt fields, which is why the report shows "22 not recorded" for them.

## Files

- `results.jsonl`: one row per run (88 rows), exactly as written by the harness.
- `report.md`, `report.json`: the report. They were regenerated from `results.jsonl` without model calls, with

  ```bash
  PYTHONPATH=src python evals/public/run_public.py --report-only --roster evals/roster_live.yaml \
    --limit 22 --date 2026-12-18 --out-dir evals/public/results/2026-12-18
  ```

  after a fix to the Errors column. The original report counted only crashed runs as errors and showed 0. It now counts runs that ended with an error message, which shows the two replies cut off at the output limit (cheapest on paasio, cheap_first on bowling). No other number changed.

## Later changes not reflected here

After this run, `agent.escalate_on_truncation` was added and the harness turns it on for `cheap_first`: a worker reply cut off at the output limit now moves to the next route instead of ending the run. In this record the bowling run under `cheap_first` stopped on the cheap route without review and was not escalated. The run was not repeated with the fix.
