# Evaluation harness

`run_eval.py` runs a fixed task set under three routing strategies:

- `cheapest`: every task goes to the enabled route with the lowest input plus output price
- `strongest`: every task goes to the enabled route with the highest tier
- `by_role`: every task goes to the roster default for its task type (the deterministic choice
  the orchestrator falls back to)

## Suites

- `smoke` (the default, `tasks/`, 17 tasks): a pipeline check. It does not separate the models.
- `hard` (`tasks_hard/`, 24 tasks: coding 8, reasoning 6, extraction 5, drafting 2, review 3): tasks
  meant to separate weaker from stronger models. The difficulty comes from the problem: functions with
  several interacting rules and edge cases (FEFO allocation, delivery window merging, tiered pricing,
  invoice reconciliation, unit conversion chains, shelf-life dates over month ends, a messy delivery
  note format, reorder quantities), multi-step quantitative problems with distractor data, long
  documents where later messages supersede earlier values, constraint-heavy drafts, and documents or
  code with planted defects.
- `all`: both.

Every hard task stores a reference answer (a reference solution for coding) and a `naive` answer: a
plausible wrong answer, for coding a simple implementation that ignores the hard edge cases. Tests run
both through the same checker: every reference must pass and every naive answer must fail, so each
task demonstrably discriminates. The naive answers are never given to any provider, including the mock.

Each task is one model call scored by programmatic checks: expected JSON fields, expected flagged
items, required phrases (`contains_all`), one of several accepted phrasings (`contains_any`, so a
correct answer is not failed for its wording), forbidden phrases (`not_contains`), word limits, records
matched field by field (`json_records`), planted defects matched by line number and any-of keywords
(`defects`, where extra findings cost nothing but a finding on a line marked clean is a false alarm),
or, for coding tasks, running the returned Python function against test cases. JSON is parsed from the first object in the reply, also when it is
wrapped in a markdown code fence. Tests make sure every reference answer passes its own checks.

Besides pass or fail every run gets a score from 0 to 1: the fraction of test cases passed for
coding, of fields or records matched for extraction, of planted defects found and clean lines left
alone for review, and of checks passed for the other types. The report shows the pass rate and the
mean score per strategy and per task type, with the number of runs behind every cell.

```
python evals/run_eval.py --mock                     # smoke: writes evals/report.md and evals/results.json
python evals/run_eval.py --mock --suite hard        # report_hard.md (gitignored, simulated)
python evals/run_eval.py --roster evals/roster_live.yaml --repeats 3 --max-cost 2.00
                                                    # live smoke: report_live.md and results_live.json
python evals/run_eval.py --roster evals/roster_live.yaml --suite hard --limit 3 --strategies cheapest
                                                    # cheap trial: 3 tasks, one strategy, 3 calls
python evals/run_eval.py --roster evals/roster_live.yaml --suite hard --repeats 3 --max-cost 6.00
                                                    # live hard: report_hard_live.md, results_hard_live.json
```

`--strategies` takes a comma separated subset of `cheapest,strongest,by_role`; `--limit N` runs only
the first N tasks of the suite.

**Cost warning for the hard suite.** At `--repeats 3` the live hard run makes 24 x 3 x 3 = 216 calls.
Coding tasks allow 3000 output tokens and the rest 1500 to 2000. With the roster prices of
`roster_live.yaml` and every reply at its full limit, the upper bound is roughly 0.1 USD for always
cheapest, 3.3 USD for always strongest and below 6 USD for the whole run; real replies are usually
shorter. Check the prices first and keep `--max-cost`.

`--repeats N` runs every task under every strategy N times (default 1; use 3 for a live run,
since single runs of a model are noisy). `--max-cost USD` stops the run when the spend reaches the
limit and still writes a report marked partial. Raw model outputs are saved under `evals/output/`,
which is gitignored. The number of planned calls is printed before the run starts: tasks times
strategies times repeats (17 x 3 x 3 = 153 for the live smoke command above).

Each task sets its own `max_tokens` (smoke: 1500 for coding, 800 to 1000 for the rest; hard: 3000
for coding, 1500 to 2000 for the rest, all under the policy cap `max_output_tokens`), with room for
models that count reasoning tokens against the limit. A reply cut off at that limit is recorded as
`truncated: true`, shown in its own column and left out of the pass rate; it says the limit was too
small, not that the answer was wrong.

## Coding tasks execute model-written code

The `python_function` check writes the model's code to a temporary directory and runs it in a
separate Python process with a timeout. **This executes model-written code with your user's
permissions. It is not a security sandbox.** Run live evaluations in a container or a throwaway
account if that matters to you.

## Read this before quoting any number

The smoke suite checks the pipeline end to end: routing, calls, scoring, cost and the report. It
does not separate the models: in the live run below the cheapest route passed every task. So it
supports no claim about which strategy or which model is better.

The hard suite was written by the repository owner with model assistance. It is small, and any
result describes these tasks, these prompts and these model versions on the day of the run. With
three runs per task and strategy, differences between cells are indicative only; the report prints
the counts next to every rate. The `by_role` strategy uses the operator's roster defaults, which are
assumptions, so the comparison tests those assumptions rather than proving them. A single trial on
2026-12-18 ran only the cheapest route once over the hard suite (24 calls): it passed 23 of 24, so
the hard suite does not separate the models either. No full live run of the hard suite was made.

In mock mode the simulated provider returns the reference answer or a wrong answer from a hash of
the task alone, so every route and every repeat gets the same outcome and the strategies differ only
in cost. The committed `report.md` therefore shows only that the harness
runs and reports; it says nothing about any real model or about which strategy is better.

A live run from 2026-12-18 is committed as `report_live.md` and `results_live.json`: every
strategy passed 51 of 51 runs, so on this task set it shows a cost difference and nothing about
quality. A live run uses the enabled routes whose key is set;
costs come from the roster prices, which must be checked first. Seventeen tasks are not a
benchmark, and the results would only describe these tasks, these prompts and these model
versions on that day.
