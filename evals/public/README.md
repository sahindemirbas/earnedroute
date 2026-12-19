# Public benchmark (agent mode)

This harness runs a fixed sample of a public coding benchmark as earnedroute workspace jobs and
compares four strategies on the same tasks. It exists because the home-made suites in `evals/`
are small and do not separate the models. It is tooling only: this folder makes no performance
claim, and no live result is committed here yet.

## What it measures

The benchmark is the Python part of the Aider polyglot benchmark
(https://github.com/Aider-AI/polyglot-benchmark), pinned at commit
`7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f`. It holds 34 Exercism practice exercises. Each one has
a stub solution file, instructions and a unittest test file. `task_ids.txt` lists the 30 exercises
everybody runs. They were chosen by a seeded shuffle (`random.Random(20261218)` over the sorted
ids, first 30 kept), not by hand.

Each exercise becomes one workspace job. The goal is the instructions. The done criteria are that
`python3 -m pytest -q -p no:cacheprovider` exits 0 and the test file is unchanged. The reference
solution in `.meta/` is never copied into the workspace.

Each task runs under four strategies:

- `strongest`: every task on the strongest route, as a single model, without review or escalation.
- `cheapest`: every task on the cheapest route, as a single model, without review or escalation.
- `by_role`: normal earnedroute routing. The task goes to the roster default for coding, a route of
  a different model family reviews it and runs the tests itself, and a rejected result is
  escalated once to a stronger route.
- `cheap_first`: the first attempt is pinned to the cheapest usable route (input plus output price)
  that has a reviewer of another family. Review is on exactly as in `by_role`. On a rejection the
  orchestrator escalates up the roster's `escalate_to` chain, one step at a time (for example
  small, then medium, then large), until a route passes review, the chain ends or the job budget
  is spent. Review and escalation are the orchestrator's own; the harness only picks the first
  route and allows more than one escalation step. It works with any roster and needs no edit to it.

Route choice for the two single-model strategies uses the same `select_route` as `evals/run_eval.py`.
`cheap_first` exists only in this harness, so `evals/run_eval.py` keeps its three strategies.

What `cheap_first` shows: whether starting cheap and paying for a stronger route only after an
independent rejection keeps the solve rate of the strongest route at a lower cost, with this
roster's prices, chain and reviewer. What it does not show: whether the reviewer is right in
general (see false accepts and the check receipt column), how a learned ledger would route over
many runs (each run starts empty), or anything about another roster.

## How the reviewer decides

In agent mode the reviewer is an agent of another model family with the same tools as the
worker. It is told to run the done criteria itself in the working copy. Every command it runs is
stored as a check receipt with its exit code and the tree it ran on. The verdict is still the
reviewer model's JSON reply: the orchestrator reads a pass with a criterion marked not met as a
fail, and does not let a verdict grade the route when the reviewer tried commands and none ran
(blocked or not executed). With `review.require_receipt` on, which is the shipped policy and what
the harness uses, a pass counts only if the reviewer ran the done criterion command
(`python3 -m pytest ...`) and it passed on the files it reviewed. A reviewer that passes without
that is asked once more to run it; if it still has not, the run is unreviewed (review status
`no_receipt`) and the worker's route is not graded. The report also counts, per strategy, the accepted runs whose last passing check receipt was
taken on exactly the final files. An accepted run without one rests on the reviewer's word.

Grading is independent of the agent and the reviewer. After a run the harness copies the final
workspace, restores the original test file, removes any pytest configuration file the agent added
(`conftest.py`, `pytest.ini` and similar) and runs pytest with a timeout. Only this decides
whether the task is solved. When the agent changed or deleted the test file, that is recorded
separately.

## Licence of the exercises

The exercises are Exercism content from the Python track (https://github.com/exercism/python),
which is MIT licensed (https://github.com/exercism/python/blob/main/LICENSE). The polyglot
benchmark repository has no licence file of its own and points to Exercism. This repository does
not include the exercises: it commits only the pinned commit, the archive checksum
(`benchmark.json`) and the task list. The fetch script downloads them into a git-ignored cache.

## Fetch

```
python evals/public/fetch_benchmark.py
```

This downloads the GitHub archive at the pinned commit with httpx, checks its sha256 against
`benchmark.json`, unpacks only `python/exercises/practice/` into `evals/public/.cache/` and checks
that every id in `task_ids.txt` is present. A second call uses the cache. If GitHub ever builds
the archive differently the checksum check fails: inspect the content, then update the checksum.
`--write-task-list` regenerates `task_ids.txt` from the seeded shuffle (for maintainers only).

## Mock run

```
PYTHONPATH=src python evals/public/run_public.py --mock
```

This needs no network, no keys and no download. It runs scripted mock agents on four synthetic
toy exercises in `fixtures/`, which have the same folder layout as the benchmark. The model turns
are scripted, but the file edits, test runs and grading are real. The scripts cover every path:
one task is solved by the cheap route at once; in one the reviewer rejects the cheap route's work
and the escalated route solves it; in one the agent weakens the test file and claims success, the
reviewer runs the weakened tests and accepts, and the independent grading fails (a false accept);
in one the reviewer runs nothing and trusts the agent's claim, twice, so the run ends unreviewed
(`no_receipt`) instead of as a false accept with no check receipt. The mock roster's default for coding is already its cheapest route, so `by_role` and
`cheap_first` take the same path in the mock. The report carries a banner: the numbers are simulated and prove only that the
pipeline runs.

## Live run

A live run costs money. It is the repository owner's decision. Fill in the routes in a roster
(for example `evals/roster_live.yaml`), set the provider keys in the environment, fetch, then:

```
python evals/public/fetch_benchmark.py
PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml --repeats 1 --max-cost 5.00
```

Rough call count, not a price: 30 tasks x 4 strategies x 1 repeat = 120 runs. A single-model run
makes up to `agent.max_steps` model calls (20 with the default policy), often fewer. A `by_role`
run adds a reviewer agent with the same step limit, and on rejection one fix round, one
escalated attempt and their reviews, so in the worst case about six times as many calls. A
`cheap_first` run adds about four times the step limit for every route it climbs. Expect
a few hundred to a few thousand calls for the whole run. `--max-cost` is a hard stop checked
before every run; the report is still written and marked partial. `--task-budget` (default
0.50 USD) is the budget of each job.

Other options: `--strategies cheapest,by_role`, `--limit N` (first N tasks), `--repeats N`,
`--out-dir`, `--grade-timeout` (seconds, default 120) and `--fresh`.

To run only one strategy, name it. For example, to add `cheap_first` to an output folder that
already holds the other three:

```
PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml --strategies cheap_first --max-cost 7.00
```

Finished runs are not repeated, and the report then covers every strategy in the results file.
`--max-cost` counts the cost of all runs in the file, earlier sessions included, so set it above
what is already spent.

Results are appended to `OUT_DIR/results.jsonl`, one line per finished task, strategy and repeat.
A rerun with the same output folder skips what is already there, so an interrupted or capped run
can be resumed by running the same command again. `--fresh` starts over. Commands outside the
policy's allow list are refused without asking, because the run is unattended. Output goes to
`evals/public/output/mock/` or `evals/public/output/live/` (git-ignored), so simulated and live
numbers never share a file. With `--hidden-tests` the folders are `output/mock-hidden/` and
`output/live-hidden/`.

## Hidden acceptance tests

```
PYTHONPATH=src python evals/public/run_public.py --mock --hidden-tests
PYTHONPATH=src python evals/public/run_public.py --roster evals/roster_live.yaml --hidden-tests \
    --strategies cheap_first,cheapest,strongest --max-cost 7.00
```

In the live run of 2026-12-18 the cheap model alone solved 21 of 22 tasks, because the worker can
read and run the exercise's test file. It fixes its own failures before any review, so review and
escalation never fire. `--hidden-tests` changes that one thing:

- the test file is not in the worker's workspace. The worker gets the stub and the instructions,
  and its brief says the acceptance tests are held by the reviewer. It may write and run its own
  tests, in a file with another name.
- the test file is a reviewer-only file of the subtask (see
  [Reviewer-only files](../../docs/receipts-and-resume.md#reviewer-only-files)). It is written into
  the reviewer's throwaway copy only, and the done criterion is the test command on that file. If
  the worker created a file at the same path, the reviewer's copy replaces it there.
- the second criterion is no longer "the test file is unchanged", since the worker cannot edit it,
  but that the tests are the reviewer's copy and no pytest configuration file the worker added
  changes how they run.
- grading is unchanged: the harness restores the original test file into a copy of the final
  workspace and runs pytest. Test changed now counts runs where the worker created a file at the
  test file's path; grading replaces it all the same.

This mode gives the review strategies information that the single-model strategies lack.
`cheapest` and `strongest` run with no reviewer, so they work from the instructions alone and
nothing runs the acceptance tests before grading. That asymmetry is the point: the mode measures
what a checker holding tests the worker cannot see adds, the way CI holds tests a developer may
not have run. It is not a like-for-like comparison of the models, and the report says so.

In the mock the hidden tests reject the cheap route twice on `clamp-range` and `initials` (on
`initials` the worker's own test at the hidden path passes on a partial solution), and earnedroute
escalates to the route that solves them. Those numbers are simulated.

Live results: the 2026-12-18 run is recorded in
[results/2026-12-18-hidden](results/2026-12-18-hidden/README.md), and the three-repeat run that
extends it in [results/2026-12-19-hidden-3x](results/2026-12-19-hidden-3x/README.md), which the main
README summarises.

## Reading the report

`report.md` and `report.json` hold, per strategy:

- solved runs out of all runs, the solve rate and its Wilson 95% interval
- total cost, cost per run and mean latency per run
- escalations and reviewer rejections (failed verdicts)
- the route each run ended on, the reviewer's share of the cost and the cost per solved task
- accepted runs and how many of them had a passing check receipt on the final files (rows
  written before this column existed are shown as not recorded)
- false accepts: the final review passed but the independent grading failed
- false rejects: the final review failed but the grading passed. A rejected result is usually
  escalated and replaced, so this is only observable when the final attempt was rejected.
- how many runs changed or deleted the test file, and how many ended in an error

False accepts and rejects are n/a for the single-model strategies, which have no reviewer.

The paired comparison counts, for each pair of strategies, the runs of the same task and repeat
that both solved, only one solved or neither solved. The p-value is an exact two-sided sign test
(exact McNemar) on the discordant pairs. With 30 tasks only large differences can reach a small
p-value. A difference without paired support should be read as no difference. A short "Reading
the result" paragraph is generated from the numbers only: the best solve rate, the strategies
whose interval overlaps it, the cheapest of those, and any paired difference with p < 0.05. An
overlap of intervals is a rough guide, not a test. The report also
states the sample size, repeats, routes, pinned commit and date, and a fixed paragraph on what
the numbers do and do not show.

## Limitations

- 30 exercises from one benchmark, Python only. That is a small sample with wide intervals.
- The exercises are public and may be in the training data of the models. That can raise the
  solve rate of every strategy, and it can hide differences between them.
- Exercism exercises are short, self-contained puzzles with a complete test file. They say little
  about work on a large codebase or tasks without tests.
- `by_role` measures the roster defaults of the operator, and `cheap_first` one start-cheap
  policy with this roster's chain and reviewer; neither measures routing in general. Every run
  starts with an empty ledger, so the ledger's learning across runs is not measured.
- Results depend on model versions and prices on the day of the run.
- Safety: model-written code is executed in a subprocess with a timeout, both by the agents and by
  the grading step. That is not a security sandbox, the same as the existing coding eval. Run it
  on a machine or in a container you are willing to expose to that code.
