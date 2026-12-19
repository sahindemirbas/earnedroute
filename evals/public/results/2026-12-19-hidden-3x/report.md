# Public benchmark report (live), hidden acceptance tests

- Benchmark: Aider-AI/polyglot-benchmark at 7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f, Python exercises
- Mode: hidden acceptance tests: the test file is not in the worker's workspace; only the reviewer's throwaway copy has it
- Date: 2026-12-19
- Sample size: 22 tasks (22 with at least one finished run)
- Repeats: 3
- Strategies: cheapest, strongest, cheap_first
- Routes used by cheapest: claude-haiku-5-5 (anthropic/claude-haiku-5-5)
- Routes used by strongest: claude-opus-5-5 (anthropic/claude-opus-5-5)
- Routes used by cheap_first: claude-haiku-5-5 (anthropic/claude-haiku-5-5), claude-sonnet-5-5 (anthropic/claude-sonnet-5-5)

In this mode the review strategies have information the single-model strategies lack: the reviewer holds acceptance tests the worker cannot see, as a CI server holds tests a developer may not have run. The single-model strategies (cheapest, strongest) run without a reviewer, so they work from the instructions alone and nothing runs the acceptance tests until grading. That asymmetry is what this mode measures: what a checker holding tests the worker cannot see adds. It is not a like-for-like comparison of the models.

## Summary

| Strategy | Solved/runs | Rate | Wilson 95% | Cost USD | USD/run | Mean s/run | Escalations | Rejections | False accepts | False rejects | Test changed | Errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| cheapest | 31/66 | 47% | 0.35-0.59 | 0.2450 | 0.0037 | 19.31 | 0 | 0 | n/a | n/a | 0 | 1 |
| strongest | 66/66 | 100% | 0.94-1.00 | 6.3032 | 0.0955 | 19.38 | 0 | 0 | n/a | n/a | 0 | 0 |
| cheap_first | 65/66 | 98% | 0.92-1.00 | 3.6668 | 0.0556 | 59.28 | 6 | 41 | 0 | 0 | 0 | 0 |

Solved means the original tests passed in the harness's own run. Rejections count failed reviewer verdicts. A false accept is a run whose final review passed but whose grading failed; a false reject is a run whose final review failed but whose grading passed. Both are n/a for the single-model strategies, which run without review. Test changed counts runs where the agent created a file at the hidden test file's path; grading always uses the original file. Errors counts runs that ended with an error message (a crash, or a reply cut off at the output limit), graded or not.

## Review, escalation and check receipts

| Strategy | Escalations | Rejections | False accepts | False rejects | Final route (runs) | Reviewer cost share | USD per solved task | Accepted runs | Accepted with a passing check receipt |
|---|---|---|---|---|---|---|---|---|---|
| cheapest | 0 | 0 | n/a | n/a | claude-haiku-5-5 66 | 0% | 0.0079 | n/a | n/a |
| strongest | 0 | 0 | n/a | n/a | claude-opus-5-5 66 | 0% | 0.0955 | n/a | n/a |
| cheap_first | 6 | 41 | 0 | 0 | claude-haiku-5-5 60, claude-sonnet-5-5 6 | 77% | 0.0564 | 65 | 65 |

Final route is the route the subtask ended on. Reviewer cost share is the part of the cost spent on reviewer agents. An accepted run is one whose final review passed. The last column counts accepted runs whose last passing check receipt (a command the reviewer ran that exited 0) was taken on exactly the final files. The verdict itself is the reviewer model's reply; the receipts show whether a passing check stands behind it.

## Reading the result

The highest solve rate was 100% (strongest 66/66). Strategies whose 95% interval overlaps the best one: cheap_first. An overlap is a rough guide, not a test. Among the best and those that overlap it, the lowest cost per run was cheap_first (0.0556 USD); the highest was strongest (0.0955 USD, 1.7 times as much). Paired differences with p < 0.05: cheapest vs strongest (0 against 35, p = 0.0000); cheapest vs cheap_first (0 against 34, p = 0.0000). cheap_first over 66 runs: escalations 6, rejections 41, false accepts 0, false rejects 0. 1 run(s) ended with an error, and the harness graded the files as they were left: cheapest bowling (agent reply cut off at the output limit on claude-haiku-5-5).

## Paired comparison

Pairs are runs of the same task and repeat. The p-value is an exact two-sided sign test (exact McNemar) on the pairs where only one strategy solved the task.

| A | B | Pairs | Both | Only A | Only B | Neither | p |
|---|---|---|---|---|---|---|---|
| cheapest | strongest | 66 | 31 | 0 | 35 | 0 | 0.0000 |
| cheapest | cheap_first | 66 | 31 | 0 | 34 | 1 | 0.0000 |
| strongest | cheap_first | 66 | 65 | 1 | 0 | 0 | 1.0000 |

## Per task

| Task | cheapest | strongest | cheap_first |
|---|---|---|---|
| beer-song | 3/3 | 3/3 | 3/3 |
| book-store | 1/3 | 3/3 | 3/3 |
| bottle-song | 3/3 | 3/3 | 3/3 |
| bowling | 2/3 | 3/3 | 3/3 |
| connect | 2/3 | 3/3 | 3/3 |
| dominoes | 3/3 | 3/3 | 3/3 |
| dot-dsl | 0/3 | 3/3 | 3/3 |
| forth | 0/3 | 3/3 | 3/3 |
| go-counting | 0/3 | 3/3 | 3/3 |
| grade-school | 0/3 | 3/3 | 3/3 |
| grep | 2/3 | 3/3 | 3/3 |
| hangman | 0/3 | 3/3 | 3/3 |
| list-ops | 1/3 | 3/3 | 3/3 |
| paasio | 0/3 | 3/3 | 2/3 |
| phone-number | 2/3 | 3/3 | 3/3 |
| poker | 3/3 | 3/3 | 3/3 |
| pov | 0/3 | 3/3 | 3/3 |
| proverb | 3/3 | 3/3 | 3/3 |
| react | 2/3 | 3/3 | 3/3 |
| rest-api | 1/3 | 3/3 | 3/3 |
| robot-name | 3/3 | 3/3 | 3/3 |
| sgf-parsing | 0/3 | 3/3 | 3/3 |

## Method

- cheapest: every task on the cheapest route (single model, no review, no escalation).
- strongest: every task on the strongest route (single model, no review, no escalation).
- cheap_first: the worker starts on the cheapest route that has a reviewer of another family; cross-family review; on a rejection the subtask escalates up the roster's escalate_to chain, one step at a time, until a route passes review, the chain ends or the run budget is spent.
- Each run is an earnedroute workspace job built from one exercise. The workspace holds the stub and the instructions but not the test file; the test file is a reviewer-only file of the subtask, written into the reviewer's throwaway copy only. The done criteria are that the test command on that file exits 0 and that the run used the reviewer's copy with no pytest configuration file added by the worker. Test changed counts runs where the worker created a file at the test file's path. The reference solution is never copied into the workspace.
- Grading: the harness copies the final workspace, restores the original test file, removes pytest configuration files the agent added, and runs pytest with a timeout. Only this decides solved.
- Every run starts with an empty ledger, so earlier runs do not change routing in later ones.
- Model-written code runs in a subprocess with a timeout. That is not a security sandbox.

## What this does and does not show

What this does and does not show. It shows how often each strategy produced code that passes the original, unmodified tests of a fixed sample of public Python exercises, at what cost and latency, on the day of the run, with these model versions and prices. It does not show performance on other languages, other kinds of work or private code. The sample is small, so the intervals are wide and a difference that the paired test does not support should be read as no difference. Public exercises may be in the training data of the models, which can inflate solve rates for every strategy. The by_role strategy tests the operator's roster defaults, not routing in general. The cheap_first strategy tests one policy (start on the cheapest route, escalate on a reviewer's rejection) with this roster's prices, escalation chain and reviewer, not routing in general.
