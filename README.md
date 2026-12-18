# earnedroute

earnedroute is an orchestrator that hands each subtask to the model suited to that role, runs it
as a tool-using agent, and has a model from a different family verify the result.

It runs with no API keys through a scripted mock provider:

```
git clone https://github.com/sahindemirbas/earnedroute.git && cd earnedroute
pip install -e ".[dev]"
python examples/agent_demo/run_demo.py
```

Real output of that command, trimmed to the main steps. The model turns are scripted by the mock
provider; the file edits, the pytest runs and their results are real, and the run works on a
temporary copy of `examples/agent_demo/workspace`:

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
good one for the stronger route on coding. CI checks that every output block in this file matches
a fresh run.

## How it works

```mermaid
flowchart LR
    R[Roster] --> O[Orchestrator writes briefs]
    O --> W[Agent worker in a working copy]
    W --> V[Reviewer from another family runs the checks]
    V -- "fail: one revision" --> W
    V -- "fails again" --> E[Escalate to a stronger route]
    E --> W
    V -- "pass" --> L[(Ledger: good / ok / bad)]
    L -. "demotions" .-> O
```

1. **Roster.** Each route (one provider plus one model) has a family, a tier, a price, a
   plain-language `use_for` and `avoid`, and the task types it is the default for. There are no
   numeric capability scores.
2. **Orchestrator brief.** For a job with a `workspace:` folder, a strong orchestrator route reads
   the goal, the roster, a ledger summary and a listing of the folder. It splits the job into
   subtasks and writes a brief for each (goal, context, done criteria), with a route, a mode
   (`agent` or `call`) and a one-line reason. The plan is validated strictly before anything runs.
3. **Agent worker in a working copy.** Each subtask runs as a tool-using agent on its route: it
   lists, reads, searches and edits files and runs commands from the allow list in `policy.yaml`.
   The run works on a copy of the workspace under `earnedroute-runs/RUN_ID/` unless you pass
   `--in-place`. Files changed are found by comparing the folder before and after; the worker's
   report is a claim, not evidence.
4. **Verifying reviewer.** A route from a different family runs as an agent in its own throwaway
   copy of the worker's folder, with read tools and allowed commands only. It gets the brief, the
   detected file changes and the worker's report, runs the checks itself and returns a structured
   verdict: met or not met, with evidence, for each done criterion. A pass with a criterion not met
   counts as a fail. A verdict that cannot be parsed leaves the work unreviewed, not failed.
5. **Revision and escalation.** A fail gives one revision on the same route with the reviewer's
   findings, in the same folder. If the work still fails, the route is graded bad and the subtask
   goes once to a stronger route (`escalate_to`, or the next tier that lists the task type), which
   continues from the folder as it is.
6. **Ledger and demotion.** Every verified result is graded good, ok or bad per route and task
   type. A route with 3 bad outcomes in its last 4 on a task type is demoted for that task type
   only, and the orchestrator is told.

A plan is rejected if it names an unknown, disabled or unconfigured route, a route demoted for
that task type (unless pinned), a route other than the pin for a pinned task type, an action that
is neither `generate` nor declared in `policy.yaml`, an unknown task type or mode, missing or
cyclic dependencies, or more subtasks than the cap (8 by default). Actions from a plan still go
through the approval gate. The orchestrator gets the errors and one retry. If the second plan is
also invalid, or no orchestrator route is available, the goal runs as one subtask on the
deterministic fallback route for task type `reasoning` (or the job's `task_type`), with a run note
and a `plan_fallback` audit event. The run fails only when no route can take that task type. Each
accepted assignment and its reason goes to the audit trail. The orchestrator plans; it does not do
the work itself.

## Set up your own

The full guide is [docs/setup.md](docs/setup.md). The package is not on PyPI, so install it from
the git URL (Python 3.10 or later):

```
pip install "git+https://github.com/sahindemirbas/earnedroute.git"
earnedroute init --dir my-router      # roster, policy, sample jobs, a small workspace job
cd my-router
earnedroute run workspace_job.yaml --mock --yes --budget 0.05   # agent mode, no keys needed
export ANTHROPIC_API_KEY=...          # and/or GEMINI_API_KEY, OPENAI_API_KEY, OLLAMA_HOST
earnedroute init --force              # re-detects keys; overwrites the files init wrote
earnedroute roster --check            # after editing roster.yaml: validates and explains problems
earnedroute smoke                     # one tiny call per route: ok, failed (and why) or skipped
earnedroute run workspace_job.yaml --budget 0.20 --max-iterations 40
earnedroute ledger                    # outcomes per route and task type
```

`init` writes `roster.yaml`, `policy.yaml`, a single-call `job.yaml`, `workspace_job.yaml` with a
tiny package under `workspace/` that has one failing test, `.env.example` and `.gitignore`. It
adds and enables live routes for every provider whose key is already set in the environment; with
no key it writes a mock-only setup. It never writes a key value to a file. In mock mode the
scaffolded workspace job shows the flow, but the default mock agents make no edits, so nothing
gets fixed until you run it on live routes.

An agent run makes many model calls: every tool step of every worker and reviewer is one. Start
with a small `--budget` and `--max-iterations`, and see the cost guidance in
[docs/setup.md](docs/setup.md#cost-of-agent-runs).

Config is read from the current folder, then `./config/`, then packaged mock-only defaults; runs,
audit trail and ledger go to `earnedroute.db` unless you pass `--db`.

## Single-call jobs

A job without `workspace:` is the simple mode: each subtask is one model call that returns text,
checked by deterministic checks and a one-line verdict from a reviewer of another family. A job
with declared subtasks uses the route named on a subtask, or the deterministic fallback: a pin in
`policy.yaml`, then the ledger (demoted routes are skipped), then the roster defaults in tier
order. A goal-only job is planned by the orchestrator route:

```
earnedroute run examples/goal_only_job.yaml --mock --yes
```

Real output of that command (mock mode, so the plan, text, costs and grades are simulated; your
run id will differ):

<!-- output:goal-run:start -->
```text
Run a1b2c3d4e5f6  job: goal-only-briefing  mode: mock
Note: mock mode, outputs, costs and latencies are simulated, not real model results.
Status: completed
Plan: assigned by orchestrator mock-large-a (done), 3 subtasks, planning cost 0.003777 USD

Subtask      Type        Status         Route                Reviewer                   Grade        Cost USD
-------------------------------------------------------------------------------------------------------------
gather       extraction  done           mock-small-a         mock-small-b (passed)      good         0.000244
analyse      reasoning   done           mock-large-b         mock-large-a (passed)      good         0.003237
write        drafting    done           mock-small-a         mock-small-b (passed)      good         0.000306

Assignments:
  gather: mock-small-a, by orchestrator: roster default for extraction (simulated orchestrator)
  analyse: mock-large-b, by orchestrator: roster default for reasoning (simulated orchestrator)
  write: mock-small-a, by orchestrator: roster default for drafting (simulated orchestrator)

Spent: 0.007564 USD of 0.050000 USD budget, budget left: 0.042436 USD
Model calls: 7 (cap 30)
Run id: a1b2c3d4e5f6
Audit trail: earnedroute audit a1b2c3d4e5f6
```
<!-- output:goal-run:end -->

The `job.yaml` that `init` writes declares its subtasks, so its run output shows them assigned
`by roster_default` rather than `by orchestrator`.

## Roster format

```yaml
orchestrator: claude-opus-5-5
routes:
  - name: claude-haiku-5-5
    provider: anthropic          # mock, anthropic, openai, gemini, ollama, openai_compatible
    family: claude               # the reviewer must come from a different family
    model_id: claude-haiku-5-5
    tier: 1                      # 1 is the cheapest; escalation goes to a higher tier
    pricing: {input_per_mtok: 0.10, output_per_mtok: 0.50, verified: true}
    default_for: [extraction, classification, drafting]
    escalate_to: claude-sonnet-5-5
    timeout_s: 60                # optional, default 60
    use_for: Extraction and classification from structured documents, short drafts and emails.
    avoid: Multi-step reasoning over several documents, subtle numeric checks, and code.
```

When several enabled routes list a task type in `default_for`, the default is the lowest tier,
then the lowest price, then the name; file order does not matter and a pin wins. `roster --check`
prints the default for each task type and warns when only name order decides it.

Task types are `extraction, classification, reasoning, drafting, coding, review`; add more with a
top-level `extra_task_types:` list. Any OpenAI-compatible endpoint (a hosted gateway or a local
server) works as `provider: openai_compatible` with `base_url` and, if it needs a key,
`api_key_env` naming the environment variable. `config/roster.yaml` holds the mock routes used by
tests and demos plus disabled live placeholders; `evals/roster_live.yaml` holds the five live
routes, with one default route per task type.

**Writing `use_for` and `avoid`.** The orchestrator model reads these texts when it assigns work,
so write them as a brief to a colleague. Be concrete about inputs and outputs ("extraction from
invoices into JSON", not "good at data"). Describe the route's job in your own work mix, not the
vendor's claims. Put cost facts in `avoid` when they matter. Keep each to one or two sentences,
since they are sent with every plan. Treat them as starting assumptions: when the ledger demotes
a route, update its text too. More guidance is in [docs/setup.md](docs/setup.md).

## Ledger and demotion

After checking, each subtask is graded for the route that produced it:

- **good**: accepted on the first try
- **ok**: accepted after one fix round
- **bad**: rejected, failed, or escalated away

If at least 3 of the last 4 outcomes for a route on a task type are bad, the route is demoted for
that task type only. The orchestrator is told about demotions, a plan that uses a demoted route is
rejected, and the fallback skips it. A pin still wins. `earnedroute ledger --reset` (optionally
with `--route` and `--task-type`) clears history after you change a prompt or a model version.

`python examples/ledger_demo/run_demo.py` runs one small single-call job four times in mock mode
against one ledger. A scripted scenario makes the cheap route `mock-small-a` answer wrong whenever
a brief asks for a Python function. It is rejected, escalated and graded bad three times, the rule
demotes it for coding, and the fourth run sends coding elsewhere while `mock-small-a` keeps
extraction and drafting. Real output:

<!-- output:ledger-demo:start -->
```text
Roster before (mock routes):
Route                  Provider   Family   Tier  In/Mtok  Out/Mtok  Default for                                    Notes
------------------------------------------------------------------------------------------------------------------------
mock-small-a           mock       alpha       1     0.20      0.80  extraction, classification, drafting, coding   escalates to mock-large-a
mock-small-b           mock       beta        1     0.25      1.00  extraction, classification, review             escalates to mock-large-b
mock-large-b           mock       beta        2     2.50     10.00  reasoning, coding, review
mock-large-a           mock       alpha       2     3.00     12.00  reasoning, drafting, coding, review            orchestrator

Prices are USD per million tokens. Tier 1 is the cheapest. use_for and avoid texts: --long.

Run 1: completed, 10 calls, 0.002004 USD (simulated)
  extract: mock-small-a good; code: mock-small-a bad, mock-large-a good; note: mock-small-a good
Run 2: completed, 10 calls, 0.002004 USD (simulated)
  extract: mock-small-a good; code: mock-small-a bad, mock-large-a good; note: mock-small-a good
Run 3: completed, 10 calls, 0.002004 USD (simulated)
  extract: mock-small-a good; code: mock-small-a bad, mock-large-a good; note: mock-small-a good
  ledger rule triggered: mock-small-a/coding demoted
Run 4: completed, 6 calls, 0.003020 USD (simulated)
  extract: mock-small-a good; code: mock-large-b good; note: mock-small-a good

Ledger after:
Route                  Task type        Good   Ok  Bad  Last 4               Status
-----------------------------------------------------------------------------------
mock-large-a           coding              3    0    0  good good good       active
mock-large-b           coding              1    0    0  good                 active
mock-small-a           coding              0    0    3  bad bad bad          demoted
mock-small-a           drafting            4    0    0  good good good good  active
mock-small-a           extraction          4    0    0  good good good good  active

Rule: a route is demoted for a task type when at least 3 of its last 4 outcomes there are bad.

Roster after (mock routes):
Route                  Provider   Family   Tier  In/Mtok  Out/Mtok  Default for                                    Notes
------------------------------------------------------------------------------------------------------------------------
mock-small-a           mock       alpha       1     0.20      0.80  extraction, classification, drafting, coding   escalates to mock-large-a; DEMOTED for coding
mock-small-b           mock       beta        1     0.25      1.00  extraction, classification, review             escalates to mock-large-b
mock-large-b           mock       beta        2     2.50     10.00  reasoning, coding, review
mock-large-a           mock       alpha       2     3.00     12.00  reasoning, drafting, coding, review            orchestrator

Prices are USD per million tokens. Tier 1 is the cheapest. use_for and avoid texts: --long.

mock-small-a is demoted for: coding; it keeps its other task types.
All outputs, grades and costs above are simulated by the mock provider.
```
<!-- output:ledger-demo:end -->

## Verification and cross-family review

A worker's own claim that it succeeded is never used as evidence. In agent mode the reviewer is
itself an agent that runs the checks in its own copy and answers with a structured verdict per
done criterion, as described above. In single-call mode, deterministic checks declared on a
subtask (tool steps and check functions) run first; a failed check counts as a rejection without
spending a review call. Then a route from a different `family` reviews the output and must answer
with a `VERDICT: PASS` or `VERDICT: FAIL` line; a reply without one counts as a failed review. In
both modes a failed review gets one fix round on the same route with the reviewer's notes. If no
route from another family is available, the output is marked `unreviewed` and is not graded,
rather than being reviewed by its own family.

A reply cut off at its `max_tokens` limit (every adapter reports this as `truncated`) is never
reviewed or graded. The call is retried once on the same route with double the limit, capped by
`max_output_tokens` in `policy.yaml` (default 4000), and an `output_truncated` audit event is
written. If it is still cut off, the subtask ends as `truncated` with a note to raise
`max_tokens`, and nothing goes into the ledger and nothing is escalated: a limit that is too small
says nothing about the route. A cut-off review reply leaves the output `unreviewed`, not failed,
and a cut-off plan is retried the same way before the one-subtask fallback.

## Budget, iteration cap, retry, failover and escalation

- **Budget.** One breaker per run covers every call: planning, work, agent tool steps, review,
  fixes and escalations. Set it in the job file or with `--budget`. Before each call the estimated
  cost is checked against what is left. If a call costs more than its estimate and spend passes
  the budget, no further calls are made and the run records the overrun in a note and a
  `budget_overrun` audit event.
- **Output limits.** A single-call subtask's `max_tokens` defaults to 1500. The orchestrator model
  sets a limit per subtask in its plan (100 to 4000) sized to the expected output; a declared
  subtask can set `max_tokens` in the job file. The planning call itself may use 3000 tokens. Each
  agent call uses `agent.max_tokens` from `policy.yaml`.
- **Iteration cap.** `max_iterations` in the job, or `--max-iterations`, caps model calls for the
  run; `agent.max_steps` in `policy.yaml` caps the calls of one agent. Hitting the budget or a cap
  stops the run with status `partial` and the finished subtasks, not a crash.
- **Retry.** Rate limits, timeouts and server errors are retried up to 3 attempts with exponential
  backoff. A `Retry-After` hint of up to 8 seconds is honoured; a longer one fails over instead.
- **Failover.** A rejected key, an unconfigured provider or exhausted retries move the call to the
  next route in the chain.
- **Escalation.** When a subtask still fails after its fix round, the route is graded bad and the
  subtask is retried once on the next stronger route for the same task type: `escalate_to`, or else
  the next tier that lists the task type.

## Approval gate

`policy.yaml` maps action types to `auto`, `needs_approval` or `forbidden`. Approval is asked on
stdin, or given with `--yes` or denied with `--no-approve`; forbidden actions never run. The same
file holds optional `pins` (task type to route), `max_output_tokens`, the `commands` rules for
agents (an allow list that runs without asking, a deny list that never runs, everything else asks
first, shell syntax only with `allow_shell` and always with approval) and the `agent` limits.

## Audit trail

Every plan, assignment with its reason, call attempt, agent tool call, check, review verdict,
grade, demotion, escalation and approval decision is written to SQLite as it happens, so an
interrupted run can still be read with `earnedroute audit RUN_ID` (add `--json` for
machine-readable output).

## Use as a library

[examples/library_usage.py](examples/library_usage.py) runs in the test suite:

```python
from earnedroute import Ledger, Memory, Orchestrator, approve_all, load_policy, load_roster, parse_job
from earnedroute.config import find_config
from earnedroute.providers import build_providers

roster = load_roster(find_config("roster"))
policy = load_policy(find_config("policy"))
providers, skipped = build_providers(roster, mock=True)   # skipped: route name to reason
with Memory("runs.db") as memory:
    result = Orchestrator(roster, providers, memory=memory, policy=policy, approval=approve_all).run(
        parse_job(job_dict))
    rows = Ledger(memory).rows()
```

## Food & Beverage supplier review demo

`examples/supplier_review/` is a single-call job that checks synthetic supplier invoices and
delivery notes against a price list. A deterministic tool step finds the anomalies, a worker
summarises them and drafts supplier emails, a route from another family reviews both, and queuing
the emails needs approval. Emails are written as local drafts only, never sent.

```
python examples/supplier_review/run_demo.py --mock --yes
```

<!-- output:demo-run:start -->
```text
Deterministic findings (5), computed in plain Python, not simulated:
  price_above_list       INV-VF-2041  VF-RIC-1   invoiced 2.35 EUR, agreed 2.10 EUR, 30 units, 7.50 EUR above list
  quantity_mismatch      INV-VF-2041  VF-BUT-1   invoiced 10, delivery note shows 8
  missing_lot            INV-NM-0877  NM-FLR-25  no lot number on the invoice line
  duplicate_invoice      INV-NM-0877  n/a        invoices/INV-NM-0877-resent.json repeats invoice INV-NM-0877 already received as invoices/INV-NM-0877.json
  missing_allergen_info  INV-VF-2043  VF-MOZ-1   allergen information is required for this SKU but missing

Run a1b2c3d4e5f6  job: supplier-document-review  mode: mock
Note: mock mode, outputs, costs and latencies are simulated, not real model results.
Status: completed

Subtask      Type        Status         Route                Reviewer                   Grade        Cost USD
-------------------------------------------------------------------------------------------------------------
check_docs   tool        done           tool:supplier_checks n/a                        n/a          0.000000
summarise    drafting    done           mock-small-a         mock-small-b (passed)      good         0.000340
draft_emails drafting    done           mock-small-a         mock-small-b (passed)      good         0.000413
queue_emails tool        done           tool:outbox_writer   n/a                        n/a          0.000000

Assignments:
  summarise: mock-small-a, by roster_default: roster default for drafting (fallback, tier 1)
  draft_emails: mock-small-a, by roster_default: roster default for drafting (fallback, tier 1)

Spent: 0.000752 USD of 0.050000 USD budget, budget left: 0.049248 USD
Model calls: 4 (cap 30)
Run id: a1b2c3d4e5f6

Outbound step approved: queued drafts in outbox/supplier_emails_a1b2c3d4e5f6.md
Audit log for this demo: earnedroute audit a1b2c3d4e5f6 --db examples/supplier_review/output/demo.db
```
<!-- output:demo-run:end -->

## Evaluation

`evals/run_eval.py` runs a fixed task set under three strategies: always the cheapest route, always
the strongest route, and by role (the roster default for each task type). There are two suites:
`smoke` (17 small tasks, the default) checks the pipeline, and `hard` (24 tasks: coding 8, reasoning
6, extraction 5, drafting 2, review 3) is meant to separate weaker from stronger models. Each run gets
a pass or fail and a partial score. It supports `--suite`, `--repeats`, `--strategies`, `--limit` and
a `--max-cost` hard stop that still writes a partial report. Details are in
[evals/README.md](evals/README.md).

The eval suites exercise single-call mode only, so agent mode has no measured results.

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
[evals/report_live.md](evals/report_live.md). Every strategy passed 51 of 51 runs, so the only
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

## Live providers

Adapters for Anthropic, OpenAI, Gemini, Ollama and any OpenAI-compatible endpoint call the HTTP
APIs with `httpx`, without vendor SDKs. Keys come from `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`GEMINI_API_KEY`, `OLLAMA_HOST`, or the variable a route names in `api_key_env`.

- The Anthropic and Gemini adapters were exercised against the real APIs on 2026-12-17 with the
  four models then in `evals/roster_live.yaml`: `gemini-3.5-flash-lite`, `claude-haiku-5-5`,
  `claude-sonnet-5-5` and `claude-opus-5-5`, for plain text calls without tools.
- Tool calling ran against the real Anthropic and Gemini APIs on 2026-12-18 in three workspace job
  runs, the first of which did not finish (see Limitations and the section below). Gemini models
  on Vertex AI use the same adapter with a project path as `base_url`; the reviewer route in
  `evals/roster_live.yaml` is set up this way.
- The OpenAI, OpenAI-compatible and Ollama adapters are tested only against hand-written request
  and response shapes.
- `earnedroute init` key detection and `earnedroute smoke` diagnostics are tested with mocks only.
- The `use_for` and `avoid` texts in the live roster are starting assumptions, not measurements.

## What broke and what I learned

These come from running a multi-model agent setup daily for several months.

- A worker with no iteration cap hit a provider rate limit an eighth of the way into a batch and
  left hundreds of uncommitted lines behind. Nothing stopped it cleanly and nothing recorded how
  far it got. That is why there is one shared budget breaker, an iteration cap, and a partial
  result instead of a crash.
- Sending code work to the cheapest model looked cheap per token. The second rounds and my own
  fix-up time erased the saving. So each route has a written role, and a ledger of checked
  outcomes per route and task type demotes a route where it keeps failing.
- A worker reporting "done, tests pass" is not evidence. I learned to check before accepting.
  Here a model from a different family checks each result, in agent mode by running the checks
  itself, and accepted work should still be verified independently.
- Some accounts are not entitled to models the config lists, and that only shows up at call
  time. A run should not stall on it. Availability needs a smoke test, and a failed model should
  hand over to the next one. That is what `earnedroute smoke` and failover are for.
- Long calls were killed by timeouts before they wrote anything. Now each route has a timeout and
  state is persisted as the run goes, so an interrupted run can be read from the audit trail.
- In the first live run a 400 token output limit cut replies off mid-sentence, and with reasoning
  tokens counted against the limit a large model returned six lines of code. Both looked like model
  failures, and the ledger would have demoted good routes. Now a cut-off reply is detected, retried
  once with a larger limit, and never graded.
- I gave the reviewer a read-only tool set and assumed it could not change the work it checked.
  Trying it by hand showed otherwise: an allowed command such as `python` could still write files.
  So the reviewer now works on its own throwaway copy of the worker's folder.
- The first live agent run did not finish, for three reasons that the mock never showed. The
  commands run with the PATH of the calling shell, and `pytest` was not on it, so worker and
  reviewer both saw `No module named pytest`. The free Gemini key ran out of quota in the middle
  of the review, which was recorded as unreviewed with no grade, as designed. And the orchestrator
  planned a second subtask just to review the first, which used up the call cap. The planning
  prompt now says that every agent subtask already gets a reviewer.
- The orchestrator route was hidden from the roster it plans with, so a route that was both the
  orchestrator and the default for `coding` could never be given coding work. The live run showed
  it: the plan said no route was the default for coding. The route is now listed like the others.

## Limitations

- File tools are confined to the workspace, but commands are not: an allowed command such as
  `python` can read other files on the machine and use the network. `run_command` runs without a
  shell, with a timeout and an environment without keys, but this is not a sandbox. Use a
  container or a throwaway machine for untrusted work.
- Workers run one at a time; there are no parallel workers.
- Agent mode was run live on 2026-12-18 on one job only, the bug-fix demo in `examples/agent_demo`:
  `claude-opus-5-5` planned and fixed the bug as an agent, and `gemini-4-hydrogen` on Vertex AI
  reviewed it by running the tests in its own copy and passed every criterion (7 model calls,
  about 0.07 USD at list prices). One job is not a measurement.
- Tool calling has been exercised live for Anthropic and Gemini only (Gemini API and Vertex AI).
  For OpenAI, OpenAI-compatible and Ollama it is unit-tested against hand-written shapes.
- In mock mode, agents without a script make no edits and the default mock reviewer passes them
  without running a command, so a mock run of your own workspace job shows the flow, not a result.
- Ledger grades come from automated checks and a reviewer model, which can be wrong in both
  directions. Demotion is a coarse rule over a short window.
- The orchestrator's assignments are only as good as the roster texts it reads.
- The budget cap is checked before each call from an estimate (prompt bytes / 3 input tokens plus
  the full `max_tokens` output), so the last call can overshoot the cap by at most one call's cost.
- Single-call workers receive only the first 6000 characters of each input document. A longer
  document is truncated, and the run says so in a note and a `document_truncated` audit event.
- The coding evaluation executes model-written code in a subprocess with a timeout. That is not a
  security sandbox.
- The evaluation task sets are small and written by the repository owner with model assistance; they
  are not a benchmark. The live hard suite has been run once, in a single trial of one strategy.

## Roadmap

- Run agent mode on live routes and publish the run.
- Run the hard evaluation suite live with three repeats and all strategies, and publish the raw
  report.
- Let a demoted route earn its way back through occasional probe assignments.
- Run independent subtasks in parallel workers.

## Licence

MIT, see [LICENSE](LICENSE).
