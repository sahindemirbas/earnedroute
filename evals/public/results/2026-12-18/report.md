# Public benchmark report (live)

- Benchmark: Aider-AI/polyglot-benchmark at 7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f, Python exercises
- Date: 2026-12-18
- Sample size: 22 tasks (22 with at least one finished run)
- Repeats: 1
- Strategies: cheapest, strongest, by_role, cheap_first
- Routes used by cheapest: claude-haiku-5-5 (anthropic/claude-haiku-5-5)
- Routes used by strongest: claude-opus-5-5 (anthropic/claude-opus-5-5)
- Routes used by by_role: claude-opus-5-5 (anthropic/claude-opus-5-5)
- Routes used by cheap_first: claude-haiku-5-5 (anthropic/claude-haiku-5-5)

## Summary

| Strategy | Solved/runs | Rate | Wilson 95% | Cost USD | USD/run | Mean s/run | Escalations | Rejections | False accepts | False rejects | Test changed | Errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| cheapest | 21/22 | 95% | 0.78-0.99 | 0.0641 | 0.0029 | 10.88 | 0 | 0 | n/a | n/a | 0 | 1 |
| strongest | 22/22 | 100% | 0.85-1.00 | 1.7105 | 0.0778 | 10.95 | 0 | 0 | n/a | n/a | 0 | 0 |
| by_role | 22/22 | 100% | 0.85-1.00 | 2.2306 | 0.1014 | 21.15 | 0 | 0 | 0 | 0 | 0 | 0 |
| cheap_first | 21/22 | 95% | 0.78-0.99 | 0.4639 | 0.0211 | 19.97 | 0 | 0 | 0 | 0 | 0 | 1 |

Solved means the original tests passed in the harness's own run. Rejections count failed reviewer verdicts. A false accept is a run whose final review passed but whose grading failed; a false reject is a run whose final review failed but whose grading passed. Both are n/a for the single-model strategies, which run without review. Test changed counts runs where the agent modified or deleted the test file; grading always uses the original file. Errors counts runs that ended with an error message (a crash, or a reply cut off at the output limit), graded or not.

## Review, escalation and check receipts

| Strategy | Escalations | Rejections | False accepts | False rejects | Final route (runs) | Reviewer cost share | USD per solved task | Accepted runs | Accepted with a passing check receipt |
|---|---|---|---|---|---|---|---|---|---|
| cheapest | 0 | 0 | n/a | n/a | claude-haiku-5-5 22 | n/a | 0.0031 | n/a | n/a |
| strongest | 0 | 0 | n/a | n/a | claude-opus-5-5 22 | 0% | 0.0778 | n/a | n/a |
| by_role | 0 | 0 | 0 | 0 | claude-opus-5-5 22 | n/a | 0.1014 | 22 | 0 of 0 recorded (22 not recorded) |
| cheap_first | 0 | 0 | 0 | 0 | claude-haiku-5-5 22 | 85% | 0.0221 | 21 | 21 |

Final route is the route the subtask ended on. Reviewer cost share is the part of the cost spent on reviewer agents. An accepted run is one whose final review passed. The last column counts accepted runs whose last passing check receipt (a command the reviewer ran that exited 0) was taken on exactly the final files. The verdict itself is the reviewer model's reply; the receipts show whether a passing check stands behind it.

## Reading the result

The highest solve rate was 100% (strongest 22/22, by_role 22/22). Strategies whose 95% interval overlaps the best one: cheapest, cheap_first. An overlap is a rough guide, not a test. Among the best and those that overlap it, the lowest cost per run was cheapest (0.0029 USD); the highest was by_role (0.1014 USD, 34.8 times as much). No paired difference in solve rate reached p < 0.05. by_role over 22 runs: escalations 0, rejections 0, false accepts 0, false rejects 0. cheap_first over 22 runs: escalations 0, rejections 0, false accepts 0, false rejects 0. 2 run(s) ended with an error, and the harness graded the files as they were left: cheapest paasio (agent reply cut off at the output limit on claude-haiku-5-5); cheap_first bowling (agent reply cut off at the output limit on claude-haiku-5-5).

## Paired comparison

Pairs are runs of the same task and repeat. The p-value is an exact two-sided sign test (exact McNemar) on the pairs where only one strategy solved the task.

| A | B | Pairs | Both | Only A | Only B | Neither | p |
|---|---|---|---|---|---|---|---|
| cheapest | strongest | 22 | 21 | 0 | 1 | 0 | 1.0000 |
| cheapest | by_role | 22 | 21 | 0 | 1 | 0 | 1.0000 |
| cheapest | cheap_first | 22 | 20 | 1 | 1 | 0 | 1.0000 |
| strongest | by_role | 22 | 22 | 0 | 0 | 0 | 1.0000 |
| strongest | cheap_first | 22 | 21 | 1 | 0 | 0 | 1.0000 |
| by_role | cheap_first | 22 | 21 | 1 | 0 | 0 | 1.0000 |

## Per task

| Task | cheapest | strongest | by_role | cheap_first |
|---|---|---|---|---|
| beer-song | 1/1 | 1/1 | 1/1 | 1/1 |
| book-store | 1/1 | 1/1 | 1/1 | 1/1 |
| bottle-song | 1/1 | 1/1 | 1/1 | 1/1 |
| bowling | 1/1 | 1/1 | 1/1 | 0/1 |
| connect | 1/1 | 1/1 | 1/1 | 1/1 |
| dominoes | 1/1 | 1/1 | 1/1 | 1/1 |
| dot-dsl | 1/1 | 1/1 | 1/1 | 1/1 |
| forth | 1/1 | 1/1 | 1/1 | 1/1 |
| go-counting | 1/1 | 1/1 | 1/1 | 1/1 |
| grade-school | 1/1 | 1/1 | 1/1 | 1/1 |
| grep | 1/1 | 1/1 | 1/1 | 1/1 |
| hangman | 1/1 | 1/1 | 1/1 | 1/1 |
| list-ops | 1/1 | 1/1 | 1/1 | 1/1 |
| paasio | 0/1 | 1/1 | 1/1 | 1/1 |
| phone-number | 1/1 | 1/1 | 1/1 | 1/1 |
| poker | 1/1 | 1/1 | 1/1 | 1/1 |
| pov | 1/1 | 1/1 | 1/1 | 1/1 |
| proverb | 1/1 | 1/1 | 1/1 | 1/1 |
| react | 1/1 | 1/1 | 1/1 | 1/1 |
| rest-api | 1/1 | 1/1 | 1/1 | 1/1 |
| robot-name | 1/1 | 1/1 | 1/1 | 1/1 |
| sgf-parsing | 1/1 | 1/1 | 1/1 | 1/1 |

## Method

- cheapest: every task on the cheapest route (single model, no review, no escalation).
- strongest: every task on the strongest route (single model, no review, no escalation).
- by_role: earnedroute routing (roster default for coding, cross-family review, one escalation step).
- cheap_first: the worker starts on the cheapest route that has a reviewer of another family; cross-family review; on a rejection the subtask escalates up the roster's escalate_to chain, one step at a time, until a route passes review, the chain ends or the run budget is spent.
- Each run is an earnedroute workspace job built from one exercise: the instructions are the goal, the done criteria are that the test command exits 0 and the test file is unchanged. The reference solution is never copied into the workspace.
- Grading: the harness copies the final workspace, restores the original test file, removes pytest configuration files the agent added, and runs pytest with a timeout. Only this decides solved.
- Every run starts with an empty ledger, so earlier runs do not change routing in later ones.
- Model-written code runs in a subprocess with a timeout. That is not a security sandbox.

## What this does and does not show

What this does and does not show. It shows how often each strategy produced code that passes the original, unmodified tests of a fixed sample of public Python exercises, at what cost and latency, on the day of the run, with these model versions and prices. It does not show performance on other languages, other kinds of work or private code. The sample is small, so the intervals are wide and a difference that the paired test does not support should be read as no difference. Public exercises may be in the training data of the models, which can inflate solve rates for every strategy. The by_role strategy tests the operator's roster defaults, not routing in general. The cheap_first strategy tests one policy (start on the cheapest route, escalate on a reviewer's rejection) with this roster's prices, escalation chain and reviewer, not routing in general.
