# earnedroute

earnedroute runs a job across several language models the way an operator runs a multi-model
setup by hand: each model has a written role, a strong model assigns the work, a model from a
different family checks it, and a ledger of verified outcomes changes who gets the next job.

Three ideas:

1. **Role roster.** Each route (provider plus model) has a tier, a price, a plain-language
   `use_for` and `avoid`, and the task types it is the default for. No numeric capability scores.
2. **The orchestrator assigns.** A strong model reads the goal, the roster and a ledger summary,
   splits the job and assigns each subtask to a route with a brief and a one-line reason. The plan
   is validated strictly; without an orchestrator, a deterministic fallback uses roster defaults.
3. **The ledger learns.** Every verified result is graded good, ok or bad per route and task type.
   A route with 3 bad outcomes in its last 4 on a task type is demoted for that task type only.

It runs with no API keys through a deterministic mock provider:

```
git clone https://github.com/sahindemirbas/earnedroute.git && cd earnedroute
pip install -e ".[dev]"
earnedroute run examples/sample_job.yaml --mock --yes
```

Real output
(mock mode, so names, costs and text are simulated; your run id will differ):

<!-- output:mock-run:start -->
```text
Run a1b2c3d4e5f6  job: sample-weekly-briefing  mode: mock
Note: mock mode, outputs, costs and latencies are simulated, not real model results.
Status: completed

Subtask      Type        Status         Route                Reviewer                   Grade        Cost USD
-------------------------------------------------------------------------------------------------------------
extract      extraction  done           mock-small-a         mock-small-b (passed)      good         0.000282
analyse      reasoning   done           mock-large-b         mock-large-a (passed)      good         0.002344
draft        drafting    done           mock-small-a         mock-small-b (passed)      good         0.000234
publish      drafting    done           mock-small-a         mock-small-b (passed)      good         0.000195

Assignments:
  extract: mock-small-a, by roster_default: roster default for extraction (fallback, tier 1)
  analyse: mock-large-b, by roster_default: roster default for reasoning (fallback, tier 2)
  draft: mock-small-a, by roster_default: roster default for drafting (fallback, tier 1)
  publish: mock-small-a, by roster_default: roster default for drafting (fallback, tier 1)

Spent: 0.003056 USD of 0.050000 USD budget, budget left: 0.046944 USD
Model calls: 8 (cap 40)
Run id: a1b2c3d4e5f6
Audit trail: earnedroute audit a1b2c3d4e5f6
```
<!-- output:mock-run:end -->

Status: the mock path is tested end to end. The Anthropic and Gemini adapters were exercised
against the real APIs; see [Live providers](#live-providers) for what is and is not verified.

## Quick start

The full guide is [docs/setup.md](docs/setup.md). Short version:

```
pip install "git+https://github.com/sahindemirbas/earnedroute.git"   # not on PyPI
earnedroute init --dir my-router      # roster.yaml, policy.yaml, job.yaml, .env.example, .gitignore
cd my-router
earnedroute run job.yaml --mock --yes # works with no keys
export ANTHROPIC_API_KEY=...          # and/or GEMINI_API_KEY, OPENAI_API_KEY, OLLAMA_HOST
earnedroute init --force              # re-detects keys and enables matching routes
earnedroute roster --check            # validates your edits and explains problems
earnedroute smoke                     # one tiny call per route: ok, failed (and why) or skipped
earnedroute run job.yaml --budget 0.20
earnedroute ledger                    # outcomes per route and task type
```

`init` never writes a key value; keys are read from the environment. Commands look for
`roster.yaml` and `policy.yaml` in the current folder, then `./config/`, then the packaged
mock-only defaults, and `--roster` / `--policy` override all of that.

As a library ([examples/library_usage.py](examples/library_usage.py), tested):

```python
from earnedroute import Ledger, Memory, Orchestrator, load_roster, parse_job
from earnedroute.config import find_config
from earnedroute.providers import build_providers

roster = load_roster(find_config("roster"))
providers, skipped = build_providers(roster, mock=True)   # skipped: route name to reason
with Memory("runs.db") as memory:
    result = Orchestrator(roster, providers, memory=memory).run(parse_job(job_dict))
    rows = Ledger(memory).rows()
```

## How it works

```mermaid
flowchart LR
    G[Job: goal or declared subtasks] --> A{Orchestrator route}
    A -- "assignment plan: task type, route, brief, reason" --> V[Strict validation]
    V -- "invalid twice" --> F[Clear failure]
    V --> W[Worker route]
    W --> C[Deterministic checks]
    C --> R[Reviewer from another family]
    R -- "FAIL: one fix round" --> W
    R -- "bad" --> E[Escalate once to a stronger route]
    R --> L[(Ledger: good / ok / bad)]
    E --> L
    L -. "demotions" .-> A
```

Choosing a route for a subtask follows one order: a pin in `policy.yaml` (task type to route),
then the ledger (demoted routes are skipped), then the roster defaults in tier order. A goal-only
job is planned by the orchestrator route; a job with declared subtasks uses the route named on
the subtask, or the deterministic fallback. The orchestrator does not do the work itself.

The assignment plan is rejected if a route is unknown, disabled or not configured, demoted for
that task type without a pin, if a task type is unknown, if dependencies are missing or cyclic,
or if the plan is larger than the cap. The planner gets the errors and one retry; a second
invalid plan stops the run with the reasons. Every accepted assignment, with its reason, goes to
the audit log.

## Roster format

```yaml
orchestrator: claude-opus-5-5
routes:
  - name: claude-haiku-5-5
    provider: anthropic          # mock, anthropic, openai, gemini, ollama, openai_compatible
    family: claude               # the reviewer must come from a different family
    model_id: claude-haiku-5-5
    tier: 1                      # 1 is the cheapest
    pricing: {input_per_mtok: 0.10, output_per_mtok: 0.50, verified: true}
    default_for: [extraction, classification, drafting, coding]
    escalate_to: claude-sonnet-5-5
    timeout_s: 60                # per route, default 60
    use_for: Short drafts, extraction, classification, small well specified functions.
    avoid: Multi-step reasoning over several documents.
```

Task types are `extraction, classification, reasoning, drafting, coding, review`; a roster can
extend the list with `task_types:`. Any OpenAI-compatible endpoint (a hosted gateway or a local
server) works as `provider: openai_compatible` with `base_url` and, if it needs a key,
`api_key_env`. `config/roster.yaml` has the mock routes used by the tests and demos plus disabled
live placeholders; `evals/roster_live.yaml` has the four live routes used for the live evaluation.

## Ledger and demotion

After verification each subtask is graded for the route that produced it:

- **good**: accepted on the first try
- **ok**: accepted after one fix round
- **bad**: rejected, failed, or escalated away

If at least 3 of the last 4 outcomes for a route on a task type are bad, the route is demoted for
that task type only. The orchestrator is told about demotions, its plans are rejected if they use a
demoted route, and the fallback skips it. A pin still wins. `earnedroute ledger --reset` clears the
history (optionally for one route or task type) when you have changed a prompt or a model version.
The ledger lives in the same SQLite file as the audit trail.

## Verification and review

A worker's own claim that it succeeded is never used as evidence. Deterministic checks declared on
a subtask (tool steps and check functions) run first; a failed check counts as a rejection without
spending a review call. Then a route from a different family reviews the output and must answer
with a `VERDICT: PASS` or `VERDICT: FAIL` line. A failed review gets one fix round with the
reviewer's notes. If no route from another family is available, the output is marked
`unreviewed` and is not graded, instead of being reviewed by its own family.

On a bad result the subtask is retried once on the next stronger route for the same role: the
route's `escalate_to`, otherwise the next tier that lists the task type. The escalation shares the
run's budget and iteration cap.

## Budget and resilience

One budget breaker and one iteration cap cover every call in a run: planning, work, review, fixes
and escalations. Hitting either stops the run with a partial result rather than a crash. Each call
retries on rate limits and server errors with backoff, honours short `Retry-After` hints and fails
over to the next route when a provider is down, the key is rejected, or a timeout is hit.

## Human approval

`config/policy.yaml` maps action types to `auto`, `needs_approval` or `forbidden`. Subtasks with
an action that needs approval stop and ask (stdin prompt, `--yes`, or `--no-approve`); forbidden
actions never run. The same file holds the optional `pins`.

## Audit trail

Every plan, assignment and reason, call, review verdict, grade, demotion, escalation and approval
decision is written to SQLite as it happens. `earnedroute audit RUN_ID` prints the trail, so an
interrupted run can still be read.

## Demo 1: the ledger learns

`python examples/ledger_demo/run_demo.py` runs the same small job four times in mock mode against
one ledger. A scripted scenario makes the cheap route `mock-small-a` answer wrong whenever a brief
asks for a Python function. It is rejected, escalated and graded bad three times, the rule demotes
it for coding, and the fourth run sends coding to another route while `mock-small-a` keeps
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

## Demo 2: Food & Beverage supplier review

`examples/supplier_review/` checks synthetic supplier invoices and delivery notes against a price
list. A deterministic tool step finds the anomalies, a worker summarises them and drafts supplier
emails, a model from another family reviews both, and queuing the emails needs approval (they are
written as local drafts only, never sent).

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

`evals/run_eval.py` runs 17 small tasks (extraction, reasoning, drafting, review and five coding
tasks checked by running the returned function against test cases) under three strategies: always
the cheapest route, always the strongest route, and by role (the roster default for each task
type). It supports `--repeats` and a `--max-cost` hard stop that writes a partial report, and keeps
raw model outputs in the gitignored `evals/output/`. Details and caveats are in
[evals/README.md](evals/README.md).

The table below is from mock mode. **It is simulated**: the mock passes or fails each task at the
same rate for every route, so it shows that the harness runs and says nothing about which strategy
is better. Live results are pending, run by the owner.

<!-- output:eval-table:start -->
```text
| Strategy   | Runs | Passed | Pass rate | Total cost USD | Total latency s |
|------------|------|--------|-----------|----------------|-----------------|
| cheapest   |   17 |     10 |       59% |       0.001561 |           11.83 |
| strongest  |   17 |     16 |       94% |       0.024825 |            9.68 |
| by_role    |   17 |     12 |       71% |       0.007044 |           12.04 |
```
<!-- output:eval-table:end -->

## Live providers

Adapters for Anthropic, OpenAI, Gemini, Ollama and any OpenAI-compatible endpoint call the HTTP
APIs with `httpx`, without vendor SDKs. Keys come from `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`GEMINI_API_KEY`, `OLLAMA_HOST`, or the variable a route names in `api_key_env`.

- The Anthropic and Gemini adapters were exercised against the real APIs on 2026-12-17 with
  `gemini-3.5-flash-lite`, `claude-haiku-5-5`, `claude-sonnet-5-5` and `claude-opus-5-5`. Their
  prices in `evals/roster_live.yaml` were read from the vendor pricing pages the same day.
- The OpenAI, Ollama and OpenAI-compatible adapters are tested only against hand-written request
  and response shapes.
- `earnedroute smoke` and `earnedroute init` key detection are tested with mocks only.
- The `use_for` and `avoid` texts in the live roster are starting assumptions, not measurements.

## What broke and what I learned

These come from running a multi-model agent setup daily for several months.

- A worker with no iteration cap hit a provider rate limit an eighth of the way into a batch and
  left hundreds of uncommitted lines behind. Nothing stopped it cleanly and nothing recorded how
  far it got. That is why there is one shared budget breaker, an iteration cap, and a partial
  result instead of a crash.
- Sending code work to the cheapest model looked cheap per token. The second rounds and my own
  fix-up time erased the saving. So each route has a written role, and a ledger of verified
  outcomes per route and task type demotes a route where it keeps failing.
- A worker reporting "done, tests pass" is not evidence. I learned to check before accepting.
  Here a model from a different family reviews each output, and accepted work should still be
  verified independently.
- Some accounts are not entitled to models the config lists, and that only shows up at call
  time. A run should not stall on it. Availability needs a smoke test, and a failed model should
  hand over to the next one. That is what `earnedroute smoke` is for.
- Long calls were killed by timeouts before they wrote anything. Now steps are bounded and state
  is persisted as the run goes, so an interrupted run can be read from the audit trail.

## Limitations

- Workers are single model calls, not tool-using agents. Tool steps are deterministic Python.
- Ledger grades come from automated checks and a reviewer model, and a reviewer model can be wrong
  in both directions. Demotion is a coarse rule over a short window.
- The orchestrator's assignments are only as good as the roster texts it reads.
- The live evaluation has not been run yet, and a small fixed task set is not a benchmark.
- The coding checks execute model-written code in a subprocess; that is not a security sandbox.

## Roadmap

- Run the live evaluation with three repeats and publish the raw report.
- Let a demoted route earn its way back with occasional probe assignments.
- Tool-using workers behind the same budget, review and ledger.

## Licence

MIT, see [LICENSE](LICENSE).
