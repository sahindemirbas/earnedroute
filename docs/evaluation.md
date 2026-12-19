# Evaluation suites

The single-call evaluation in `evals/run_eval.py`. The public agent benchmark is described in [evals/public/README.md](../evals/public/README.md), and its live record is in [evals/public/results/2026-12-18](../evals/public/results/2026-12-18/README.md).

`evals/run_eval.py` runs a fixed task set under three strategies: always the cheapest route, always
the strongest route, and by role (the roster default for each task type). There are two suites:
`smoke` (17 small tasks, the default) checks the pipeline, and `hard` (24 tasks: coding 8, reasoning
6, extraction 5, drafting 2, review 3) is meant to separate weaker from stronger models. Each run gets
a pass or fail and a partial score. It supports `--suite`, `--repeats`, `--strategies`, `--limit` and
a `--max-cost` hard stop that still writes a partial report. Details are in
[evals/README.md](../evals/README.md).

The eval suites exercise single-call mode only, so agent mode has no measured results.

The public agent benchmark has a hidden acceptance tests mode (`run_public.py --hidden-tests`):
the exercise's test file is kept out of the worker's workspace and given only to the reviewer,
which runs it as the done criterion. It exists because in the visible mode the cheap model alone
solved 21 of 22 tasks on 2026-12-18, so review and escalation never fired. In this mode the
review strategies have information the single-model strategies lack, and that is what it
measures: what a checker holding tests the worker cannot see adds, as CI does. It is not a
comparison of the models on equal terms. The first live run (2026-12-18) is in
[evals/public/results/2026-12-18-hidden](../evals/public/results/2026-12-18-hidden/README.md), and
the three-repeat run that extends it is in
[evals/public/results/2026-12-19-hidden-3x](../evals/public/results/2026-12-19-hidden-3x/README.md). See
[evals/public/README.md](../evals/public/README.md#hidden-acceptance-tests).

The smoke suite does not separate the models (in the live run below the cheapest route passed every
task), so it supports no claim about which strategy is better. The hard suite did not separate them
either: in a single trial on 2026-12-18 the cheapest route alone passed 23 of 24 hard tasks (24
calls, one repeat, the other strategies not run). So the eval here is a pipeline check, and this
repository makes no claim that routing by role gives better results than one model. The hard tasks
were written by the repository owner with model assistance; any result describes those tasks,
prompts and model versions on that day, and `by role` tests the operator's roster defaults, which
are assumptions. A reply cut off at its output limit is
counted as truncated, not as a wrong answer.

The table below is from mock mode. **It is simulated**: the mock passes or fails each task at the
same rate for every route, so it shows that the harness runs and says nothing about which strategy
is better.

A live run on 2026-12-18 (the four routes then in `evals/roster_live.yaml`, with
`gemini-3.5-flash-lite` as the reviewer, 3 repeats, 153 calls) is in
[evals/report_live.md](../evals/report_live.md). Every strategy passed 51 of 51 runs, so the only
difference it shows is cost on these tasks: 0.0034 USD always cheapest, 0.0820 USD by role,
0.1573 USD always strongest. That confirms the smoke set is too easy to say anything about quality.

<!-- output:eval-table:start -->
```text
| Strategy   | Runs | Truncated | Passed/scored (rate) | Mean score (n) | Total cost USD | Total latency s |
|------------|------|-----------|----------------------|----------------|----------------|-----------------|
| cheapest   |   17 |         0 |          12/17 (71%) |      0.71 (17) |       0.001642 |            9.71 |
| strongest  |   17 |         0 |          12/17 (71%) |      0.71 (17) |       0.025872 |           10.60 |
| by_role    |   17 |         0 |          12/17 (71%) |      0.71 (17) |       0.007126 |            9.93 |
```
<!-- output:eval-table:end -->
