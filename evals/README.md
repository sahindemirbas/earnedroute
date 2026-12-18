# Evaluation harness

`run_eval.py` runs the fixed tasks in `tasks/` under three routing strategies:

- `cheapest`: every task goes to the enabled route with the lowest input plus output price
- `strongest`: every task goes to the enabled route with the highest tier
- `by_role`: every task goes to the roster default for its task type (the deterministic choice
  the orchestrator falls back to)

Each task is one model call scored by programmatic checks: expected JSON fields, expected flagged
items, required phrases (`contains_all`), one of several accepted phrasings (`contains_any`, so a
correct answer is not failed for its wording), word limits, or, for the five coding tasks, running
the returned Python function against test cases. JSON is parsed from the first object in the reply, also when it is
wrapped in a markdown code fence. Tests make sure every reference answer passes its own checks.

```
python evals/run_eval.py --mock                     # writes evals/report.md and evals/results.json
python evals/run_eval.py --roster evals/roster_live.yaml --repeats 3 --max-cost 2.00
                                                    # live: report_live.md and results_live.json
```

`--repeats N` runs every task under every strategy N times (default 1; use 3 for a live run,
since single runs of a model are noisy). `--max-cost USD` stops the run when the spend reaches the
limit and still writes a report marked partial. Raw model outputs are saved under `evals/output/`,
which is gitignored. The number of planned calls is printed before the run starts: tasks times
strategies times repeats (17 x 3 x 3 = 153 for the live command above).

Each task sets its own `max_tokens` (1500 for coding, 800 to 1000 for the rest), with room for
models that count reasoning tokens against the limit. A reply cut off at that limit is recorded as
`truncated: true`, shown in its own column and left out of the pass rate; it says the limit was too
small, not that the answer was wrong.

## Coding tasks execute model-written code

The `python_function` check writes the model's code to a temporary directory and runs it in a
separate Python process with a timeout. **This executes model-written code with your user's
permissions. It is not a security sandbox.** Run live evaluations in a container or a throwaway
account if that matters to you.

## Read this before quoting any number

This harness checks the pipeline end to end: routing, calls, scoring, cost and the report. The
task set does not separate the models: in a first live run the cheapest route passed almost every
task. So it supports no claim about which strategy or which model is better. Separating them would
take harder tasks, and that has not been done.

In mock mode the simulated provider returns the reference answer or a wrong answer from a hash,
at the same rate for every route. The committed `report.md` therefore shows only that the harness
runs and reports; it says nothing about any real model or about which strategy is better.

A live run from 2026-12-18 is committed as `report_live.md` and `results_live.json`: every
strategy passed 51 of 51 runs, so on this task set it shows a cost difference and nothing about
quality. A live run uses the enabled routes whose key is set;
costs come from the roster prices, which must be checked first. Seventeen tasks are not a
benchmark, and the results would only describe these tasks, these prompts and these model
versions on that day.
