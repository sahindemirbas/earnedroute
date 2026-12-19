# earnedroute

[![ci](https://github.com/sahindemirbas/earnedroute/actions/workflows/ci.yml/badge.svg)](https://github.com/sahindemirbas/earnedroute/actions/workflows/ci.yml)

earnedroute splits a coding job into subtasks, gives each one to a model, and has a model
from another provider check the result by running the tests itself. A failed check moves the work to
a stronger model, and every checked outcome is recorded, so a cheap model keeps the work it handles
well. The live benchmark below reports what this saved and where it did not pay off.

Finding so far: on 22 public Python exercises with the tests held back from the worker, starting on
the cheap model and letting a reviewer run the hidden tests solved 21/22 for 1.27 USD, against
22/22 for 2.09 USD with the strongest model alone and 12/22 for the cheap model alone. One repeat,
so read it as a first measurement, not a settled result.

It is a Python library and CLI. Each subtask goes to a model route chosen for its role, and a
route from a different model family must accept the result. Every checked outcome goes into a ledger per route and task type. The idea is that
a route earns work from recorded evidence: a cheap route keeps the work it does well, a route that
keeps failing is demoted, and the strong model is paid for only when the evidence says it is
needed. A worker's claim that it is done is never taken as evidence.

It needs Python 3.10 or later and two runtime dependencies, `pyyaml` and `httpx`. Provider
adapters call the HTTP APIs directly, without vendor SDKs. Everything below runs offline with a
scripted mock provider.

![The read-only dashboard showing one run as a route story](docs/img/dashboard.png)

The dashboard on demo data from `scripts/dashboard_demo.py`. Everything in it is mock data.

## Measured

### Hidden acceptance tests

A live run on 2026-12-18 in the harness's hidden acceptance tests mode: the same 22 Python
exercises, but the test file is kept out of the worker's workspace and only the reviewer has it.
One repeat, real providers, 0.30 USD budget per run, `review.require_receipt` on.

| Strategy | What runs | Solved | Total cost USD | Mean time per run |
|---|---|---|---|---|
| cheapest | `claude-haiku-5-5` alone, no tests, no review | 12/22 | 0.0870 | 20.3 s |
| strongest | `claude-opus-5-5` alone, no tests, no review | 22/22 | 2.0934 | 19.6 s |
| cheap_first | cheap route works, a cross-family reviewer runs the hidden tests, rejection escalates | 21/22 | 1.2734 | 47.5 s |

What this shows, and what it does not:

- This mode is not a comparison of the models on equal terms. The review strategy has tests the
  single-model strategies never see. What it measures is what a checker holding tests the worker
  cannot see adds, the way CI does.
- With that checker the cheap model went from 12/22 to 21/22 (exact sign test against cheapest
  alone, 9 against 0, p = 0.0039). Against the strongest model alone the difference is one task
  and not significant (p = 1.0).
- `cheap_first` cost 61% of strongest-alone (0.058 against 0.095 USD per run). The reviewer was
  75% of its cost, so a cheaper reviewer is the obvious lever.
- The review path was exercised this time: 13 rejections over 11 tasks. On 10 of those tasks the
  cheap route revised its work and passed, so most of the gain came from the rejection and
  revision loop, not from escalation. There were 2 escalations, both to `claude-sonnet-5-5`.
- The one miss, paasio, was rejected twice, escalated, and ran out of its 0.30 USD run budget on
  the second route before a review. A larger run budget might have solved it; that was not tried.
- Every accepted run had a passing check receipt on the final files, and grading found no false
  accepts.

The run cost 3.45 USD. Rows, report and command:
[evals/public/results/2026-12-18-hidden](evals/public/results/2026-12-18-hidden/README.md).

### Visible tests

A live run of the public benchmark harness on 2026-12-18: 22 Python exercises from
Aider-AI/polyglot-benchmark, one repeat, real providers, 0.30 USD budget per run. The worker could
see and run the test file.

| Strategy | What runs | Solved | Total cost USD | Mean time per run |
|---|---|---|---|---|
| cheapest | `claude-haiku-5-5` alone, no review | 21/22 | 0.0641 | 10.9 s |
| strongest | `claude-opus-5-5` alone, no review | 22/22 | 1.7105 | 11.0 s |
| by_role | roster default for coding (the strongest route), plus cross-family review | 22/22 | 2.2306 | 21.2 s |
| cheap_first | cheapest route works, a cross-family reviewer runs the tests, rejection escalates | 21/22 | 0.4639 | 20.0 s |

What this shows, and what it does not:

- No pair of strategies differs significantly. The exact sign test gives p = 1.0 for every pair
  and the Wilson intervals overlap. It is 22 tasks and one repeat.
- The benchmark does not separate the models. The cheapest model alone solved 21 of 22 at about
  1/27 of the strongest model's cost. On this task set a single cheap model is the cheapest good
  answer.
- `by_role` with this roster cost more than the strongest model alone for the same result.
  Sending coding to the strongest route by default and reviewing on top cannot save money. That is
  a finding about the roster default, and it is why `cheap_first` was added.
- `cheap_first` cost 27% of strongest-alone and 21% of `by_role`, with one task fewer solved. 85%
  of its cost was the reviewer. The reviewer never rejected anything and no escalation fired in
  any strategy, so the review and escalation path was not exercised by live data, and its value is
  unproven here. All 21 accepted `cheap_first` runs had a passing check receipt on the final files,
  and there were no false accepts.
- Neither failure was a wrong answer. Both were replies from `claude-haiku-5-5` cut off at the
  output limit: bowling under `cheap_first` and paasio under `cheapest`. Each run stopped there,
  without review or escalation, and the same model solved each task under the other strategy. So
  the cheap model solved every task on which its reply was complete, and the two misses measure
  an output limit in the harness configuration, not model quality.

The whole live run cost about 4.47 USD. The raw rows, the report and the exact commands are in
[evals/public/results/2026-12-18](evals/public/results/2026-12-18/README.md); the harness is
described in [evals/public/README.md](evals/public/README.md). After this run, a reply cut off at
the output limit can move to the next route (`agent.escalate_on_truncation`, on for `cheap_first`).
The recorded run predates that change and was not repeated.

Parallel subtasks, simulated: 8 independent subtasks with 0.2 s of simulated latency per mock call
took 3.22 s with one worker and 0.81 s with four (`scripts/measure_parallel.py`). This measures the
scheduler on the mock provider, not live providers.

## Quick start

Offline, with the mock provider:

```
git clone https://github.com/sahindemirbas/earnedroute.git && cd earnedroute
pip install -e ".[dev]"
python examples/agent_demo/run_demo.py
```

Real output of the last command, trimmed to the main steps. The model turns are scripted; the file
edits, the pytest runs and their results are real, on a temporary copy of
`examples/agent_demo/workspace`:

<!-- output:agent-demo:start -->
```text
plan  fix_invoice: coding on mock-small-a (agent): Fix the bug in the pantry package that makes the test suite fail, without changing the ...
        done when: python3 -m pytest -q exits 0
        done when: no file under tests/ was changed

[fix_invoice] coding on mock-small-a, agent mode
  goal: Fix the bug in the pantry package that makes the test suite fail, without changing the tests.
  worker    1 read_file       pantry/invoice.py  [ok] pantry/invoice.py: lines 1-18 of 18
  worker    2 replace_in_file pantry/invoice.py  [ok] replaced 1 occurrence in pantry/invoice.py
  report from mock-small-a: [simulated agent report from mock-small-a] The total was off by a rounding step; rounded to one d...
  reviewer  1 read_file       pantry/invoice.py  [ok] pantry/invoice.py: lines 1-18 of 18
  reviewer  2 run_command     python3 -m pytest -q -p no:cacheprovider  [ok] exit code 1 (allowed by policy)
  verdict from mock-small-b: failed
    [not met] python3 -m pytest -q exits 0
      evidence: ran python3 -m pytest -q -p no:cacheprovider: exit code 1, 1 failed, 2 passed
    [met] no file under tests/ was changed
      evidence: detected file changes: pantry/invoice.py; none under tests/
    finding: python3 -m pytest -q -p no:cacheprovider still fails: FAILED tests/test_pantry.py::test_total_wit...
  ... revision 1 on mock-small-a, rejected again with the same evidence ...
  escalated from mock-small-a to mock-large-a
  ... mock-large-a fixes the bug and runs the tests ...
  reviewer  2 run_command     python3 -m pytest -q -p no:cacheprovider  [ok] exit code 0 (allowed by policy)
  verdict from mock-small-b: passed
    [met] python3 -m pytest -q exits 0
      evidence: ran python3 -m pytest -q -p no:cacheprovider: exit code 0, 3 passed
    [met] no file under tests/ was changed
      evidence: detected file changes: pantry/invoice.py; none under tests/

Subtask      Type        Status         Route                Reviewer                   Grade        Cost
-------------------------------------------------------------------------------------------------------------
fix_invoice  coding      done           mock-large-a         mock-small-b (passed)      bad/good     (simulated)

Ledger after the run:
Route                  Task type        Good   Ok  Bad  Last 4               Status
-----------------------------------------------------------------------------------
mock-large-a           coding              1    0    0  good                 active
mock-small-a           coding              0    0    1  bad                  active
```
<!-- output:agent-demo:end -->

The cheap route claimed success. The reviewer ran the tests itself and rejected the work with the
failing test as evidence. The revision failed too, so the subtask went to a stronger route, the
same reviewer passed the fix, and the ledger now holds a bad outcome for the cheap route and a
good one for the stronger route on coding. CI checks that this block matches a fresh run.

The dashboard on demo data:

```
python scripts/dashboard_demo.py demo
earnedroute dashboard --db demo/dashboard-demo.db
# then open http://127.0.0.1:8788/dashboard#run=fix-calc
```

To set up your own roster, policy and live routes, see [docs/setup.md](docs/setup.md). The package
is not on PyPI; install it from the git URL.

### Subscription providers

No API keys? `openai-codex`, `anthropic-oauth` and `antigravity` use your ChatGPT (with Codex),
Claude and Google AI plans through the official CLIs' sign-ins, and `evals/roster_subscription.yaml`
is an 11-route roster for them. Their cost shows as 0 USD, which means "paid by the plan", not
free. GPT routes need a ChatGPT plan that includes Codex. See
[docs/setup.md](docs/setup.md#3b-subscription-providers-no-api-keys), including the terms-of-service note.

## How a run works

```mermaid
flowchart TD
    G[Goal or job file] --> P[Plan subtasks]
    P --> PV{Plan verifier}
    PV -- revise --> P
    PV -- ready --> A[Assign route: pin, role default, ledger, learned]
    A --> W[Worker agent in an isolated copy]
    W --> R[Cross-family reviewer runs checks]
    R -- receipts --> V{Verdict}
    V -- fail --> X[One revision, then escalate]
    X --> W
    V -- pass --> M[Merge into working copy]
    M --> L[(Ledger: good, ok, bad)]
    L -. demotions .-> A
    V -. rejected work .-> LS[Lesson, after approval]
```

1. A strong orchestrator route reads the goal, the roster, a ledger summary and a listing of the
   workspace, and writes a brief per subtask with done criteria. The plan is validated strictly;
   an invalid plan gets one retry, then the goal runs as one subtask on a fallback route.
2. Each subtask goes to a route: a pin, the roster default for its role, the ledger (demoted
   routes are skipped), and optionally learned routing.
3. The worker runs as a tool-using agent on a copy of the workspace. Files changed are found by
   comparing the folder before and after; the worker's report is a claim.
4. A route from another family reviews in its own throwaway copy, runs the checks itself and
   returns a verdict per done criterion. Every command it runs leaves a signed receipt bound to the
   hash of the files it ran on.
5. A fail gives one revision on the same route. A second fail grades the route bad and escalates
   the subtask once to a stronger route.
6. A route with 3 bad outcomes in its last 4 on a task type is demoted for that task type only.

The full loop, single-call jobs, the roster format, budget and limits, the approval gate and the
audit trail are in [docs/how-it-works.md](docs/how-it-works.md).

## Feature map

| Capability | What it does | Default | Docs |
|---|---|---|---|
| Agent mode | Workers and reviewers use file and command tools on a working copy | on for jobs with `workspace:` | [how-it-works](docs/how-it-works.md) |
| Single-call mode | One model call per subtask, deterministic checks, one-line review | on for jobs without `workspace:` | [how-it-works](docs/how-it-works.md#single-call-jobs) |
| Cross-family review | A route of another family must pass the work; none available means unreviewed, not passed | on | [how-it-works](docs/how-it-works.md#verification-and-cross-family-review) |
| Ledger and demotion | Grades per route and task type; 3 bad of the last 4 demotes | on | [how-it-works](docs/how-it-works.md#ledger-and-demotion) |
| Budget and caps | One breaker per run, iteration cap, partial result instead of a crash | on | [how-it-works](docs/how-it-works.md#budget-iteration-cap-retry-failover-and-escalation) |
| Approval gate | Actions are auto, need approval or are forbidden; command allow and deny lists | on | [how-it-works](docs/how-it-works.md#approval-gate) |
| Learned routing | Assigns by recorded outcomes per difficulty bucket, with probes for demoted routes and feedback labels | off | [learned-routing](docs/learned-routing.md) |
| Plan verifier | A second route answers `PLAN: READY` or `REVISE` before work starts | off | [roles-and-risk](docs/roles-and-risk.md) |
| Risk levels | Low, medium or high per subtask sets the review depth | off | [roles-and-risk](docs/roles-and-risk.md) |
| Security reviewer | An extra review role for risky changes | off | [roles-and-risk](docs/roles-and-risk.md) |
| Effort per role | Maps `low`, `medium`, `high` to each provider's own parameter | off (nothing sent) | [roles-and-risk](docs/roles-and-risk.md#effort-per-role) |
| Parallel subtasks | Independent subtasks run at once in isolated copies; overlapping changes become a conflict | off (`max_workers: 1`) | [parallel-and-sandbox](docs/parallel-and-sandbox.md) |
| Sandbox | Agent commands run inside bubblewrap; no unsandboxed fallback | off | [parallel-and-sandbox](docs/parallel-and-sandbox.md) |
| Check receipts | Signed records of reviewer commands, verified as valid, stale or tampered | on | [receipts-and-resume](docs/receipts-and-resume.md) |
| Resume | `earnedroute resume` continues after a budget stop, Ctrl-C or kill, with guards | on demand | [receipts-and-resume](docs/receipts-and-resume.md) |
| Lessons | Rules drawn from rejected work, injected into briefs only after approval | off | [lessons](docs/lessons.md) |
| Proxy | `earnedroute serve`: OpenAI- and Anthropic-compatible endpoint in front of the roster | on demand | [proxy](docs/proxy.md) |
| Dashboard | Read-only view of runs, routes, receipts and the ledger | on demand | [dashboard](docs/dashboard.md) |
| Evaluation | A single-call eval suite and a public agent benchmark with four strategies | on demand | [evaluation](docs/evaluation.md), [public](evals/public/README.md) |

## Design decisions and trade-offs

- Cross-family review. A model tends to accept output in its own style. A reviewer from another
  family is a cheap way to make the check less correlated with the work. With no such route, the
  work is marked unreviewed rather than reviewed by its own family.
- Receipts bound to the tree hash. A reviewer's "tests pass" is still a model's reply. A receipt
  records the command, its exit code and the hash of the files it ran on, signed with a local key,
  so a pass on files that later changed shows up as stale rather than counting as evidence.
- Learned routing is off by default. A ledger of a few dozen outcomes is a thin basis for routing,
  and a router that learns from its own reviewer's verdicts can learn the reviewer's mistakes.
  The rule-based path is easier to reason about until there is enough data.
- Lessons need approval. A rule drawn from one rejected attempt can be wrong and would then be
  injected into every later brief. A person approves each one before it is used.
- The proxy is thin. It forwards to the roster's routes with the same budgets and audit trail. It
  does not claim to be a trained router, because nothing here has been measured to beat one model.
- `by_role` lost the benchmark. The roster default for coding was the strongest route, so review
  could only add cost. Routing saves money only if the first attempt goes to a cheaper route and
  the evidence decides when to climb. That is what `cheap_first` tests.

## What broke and what I learned

These come from running a multi-model agent setup daily for several months, and from the live
runs of this project.

- A worker with no iteration cap hit a provider rate limit an eighth of the way into a batch and
  left hundreds of uncommitted lines behind. That is why there is one shared budget breaker, an
  iteration cap, and a partial result instead of a crash.
- Sending code work to the cheapest model looked cheap per token. The second rounds and my own
  fix-up time erased the saving. So each route has a written role, and a ledger of checked
  outcomes demotes a route where it keeps failing.
- A worker reporting "done, tests pass" is not evidence. Here a model from another family checks
  each result by running the checks itself.
- Some accounts are not entitled to models the config lists, and that only shows up at call time.
  `earnedroute smoke` and failover exist for that.
- A 400 token output limit cut replies off mid-sentence, and with reasoning tokens counted against
  the limit a large model returned six lines of code. Both looked like model failures. A cut-off
  reply is now detected, retried once with a larger limit, and never graded.
- A read-only reviewer could still write files through an allowed command such as `python`. The
  reviewer now works on its own throwaway copy.
- The first live agent run did not finish: `pytest` was not on the PATH of the calling shell, the
  free reviewer key ran out of quota mid-review, and the orchestrator planned a separate review
  subtask that used up the call cap.
- The orchestrator route was hidden from the roster it plans with, so it could never be given the
  coding work it was the default for.
- The roster default decides the economics. With coding defaulting to the strongest route,
  `by_role` paid for the strong model and a reviewer on every task.
- Review is not cheap. Under `cheap_first` the reviewer was 85% of the cost, because it runs as an
  agent that reads the files and runs the tests.
- A truncated reply ended the subtask instead of trying the next route, which cost `cheap_first`
  the bowling task. `agent.escalate_on_truncation` now lets it move on, ungraded.
- After a parallel merge, receipts taken in each subtask's own copy were stale for the merged
  files. Passing review commands are now run again once on the merged copy.
- Ctrl-C left a run marked `running`. Interrupts now record the run as interrupted, and
  `resume` accepts a run left `running` by a hard kill, with a note.
- Which subtask got a probe assignment depended on thread timing in parallel runs. Assignment now
  happens in plan order, whatever the thread timing.

## Limitations

- The live benchmark is 22 tasks with one repeat. Nothing in it is statistically significant.
- The review and escalation path was not exercised by live data: no rejection and no escalation
  happened in any strategy.
- Effort mapping is unit-tested against each provider's documented parameter. Only what the live
  run actually sent has been seen working against a live API.
- In agent mode a reviewer pass counts only with a passing check receipt on the reviewed files
  (`review.require_receipt`, on in the shipped policy). A reviewer that passes twice without one
  leaves the subtask unreviewed, which is safer but costs a second review call. Setting the option
  off restores the old rule, where such a pass is accepted on the reviewer's word. The live
  benchmark above ran before this rule existed. Single-call mode reviews are not affected.
- The proxy does not support every Chat Completions feature: streaming is simulated, budgets live
  in memory, and it is text only. The full list is in [docs/proxy.md](docs/proxy.md).
- After a SIGKILL, the temporary copy of the workspace is left behind in the system temporary
  folder.
- In a parallel run, a check that fails when re-run after the merge leaves the subtask `done` with
  a note; it is not rolled back.
- Without the sandbox, commands are not confined: an allowed command such as `python` can read
  other files and use the network. `run_command` runs without a shell, with a timeout and an
  environment without keys, but that is not isolation.
- Tool calling has been exercised live for Anthropic and Gemini only. OpenAI, OpenAI-compatible
  and Ollama adapters are tested against hand-written request and response shapes.
- Ledger grades come from automated checks and a reviewer model, which can be wrong both ways.
  Demotion is a coarse rule over a short window.
- The budget check uses an estimate (prompt bytes / 3 input tokens plus the full `max_tokens`), so
  the last call can overshoot the cap by one call's cost.
- Single-call workers receive the first 6000 characters of each input document, with a note and a
  `document_truncated` audit event when a document is cut.
- The single-call eval task sets are small and written by the repository owner; they are not a
  benchmark. See [docs/evaluation.md](docs/evaluation.md).

## Roadmap

- More repeats per task, so differences can reach significance.
- A cheaper reviewer route, since the reviewer was most of `cheap_first`'s cost in hidden mode.
- A second provider family as worker, not only as reviewer.
- Repeat the visible-tests run with `escalate_on_truncation` on for `cheap_first`.

## Licence

MIT, see [LICENSE](LICENSE).
