# earnedroute

earnedroute is a small Python library and command line tool that runs a job across several
language models and makes each model earn its place. A planner splits the job into subtasks.
Each subtask goes to the cheapest model whose measured or assumed capability clears the
subtask's difficulty. A model from a different provider family reviews the output. One budget,
one iteration cap and an audit log cover the whole run.

It exists because running several models in a loop is easy to start and hard to keep honest:
costs drift, workers stall on rate limits, and a model's own report that it finished is not
evidence. earnedroute is the set of guard rails I wanted, kept small enough to read in an
afternoon. It runs with no API keys through a deterministic mock provider.

```
pip install -e ".[dev]"
earnedroute run examples/sample_job.yaml --mock --yes
```

Real output (mock mode, so model names, costs and text are simulated; your run id will differ):

<!-- output:mock-run:start -->
```text
Run a1b2c3d4e5f6  job: sample-weekly-briefing  mode: mock
Note: mock mode, outputs, costs and latencies are simulated, not real model results.
Status: completed

Subtask      Status         Model                  Reviewer                         Cost USD
--------------------------------------------------------------------------------------------
extract      done           mock-alpha-small       mock-beta-small (passed)         0.000281
analyse      done           mock-beta-large        mock-alpha-large (passed)        0.002374
draft        done           mock-beta-large        mock-alpha-large (passed)        0.002824
publish      done           mock-alpha-small       mock-beta-small (passed)         0.000235

Spent: 0.005716 USD of 0.050000 USD budget, budget left: 0.044284 USD
Model calls: 8 (cap 40)
Run id: a1b2c3d4e5f6
Audit trail: earnedroute audit a1b2c3d4e5f6
```
<!-- output:mock-run:end -->

Status: work in progress. The mock path is tested end to end. The live provider adapters are
tested only against request and response shapes written from the public documentation, not
against the real APIs.

## What it does

- Plans a job: validates declared subtasks, or asks a planning model for a JSON plan and
  checks it strictly before anything runs.
- Routes each subtask by capability, difficulty and price, using a YAML model matrix.
- Reviews every model output with a model from another family, with one revision round.
- Stops cleanly when the shared budget or iteration cap is reached and returns what finished.
- Retries with backoff, respects rate limits and fails over to the next model in the chain.
- Puts risky action types behind a human approval gate (approve, reject or edit).
- Records runs, subtask results and an audit trail in SQLite.
- Runs deterministic tool steps (plain Python) next to model steps.

## Quick start (mock)

```
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/earnedroute models                                    # show the model matrix
.venv/bin/earnedroute run examples/sample_job.yaml --mock --yes  # declared subtasks
.venv/bin/earnedroute run examples/goal_only_job.yaml --mock     # goal only, model planner
.venv/bin/earnedroute audit <run_id>                            # print the audit trail
```

`--yes` approves actions that need approval, `--no-approve` denies them, and without either
the CLI asks on the terminal. When stdin is not a terminal it denies. Runs are stored in
`earnedroute.db` unless `--db` or `EARNEDROUTE_DB` says otherwise.

## How routing works

```text
job.yaml
   |
planner: declared subtasks, or a JSON plan from a planning model (validated, one retry)
   |
for each subtask, in dependency order:
   approval gate     policy says auto, needs_approval or forbidden
   router            cheapest enabled model whose score for the capability clears
                     the difficulty threshold and whose estimated cost fits the budget
   resilient call    rate limit, retry with backoff, failover along the router's chain
   review            a model from another family; one revision if the review fails
   |
SQLite memory and audit log, shared budget breaker and iteration cap
```

Difficulty is `low`, `medium` or `high` (thresholds 0.60, 0.75 and 0.85) or a number between
0 and 1. If no model from another family is available, the result says so
(`none: no other family`) and the output is marked unreviewed. It is never reviewed by its
own family.

## The model matrix

`config/models.yaml` lists models with a provider, a family, a price per million input and
output tokens, and a score per capability (`extraction`, `reasoning`, `drafting`, `review`,
`planning`). The four mock models (`mock-alpha-small`, `mock-alpha-large`, `mock-beta-small`,
`mock-beta-large`) have fake names, fake families and fake prices on purpose.

The capability scores in the shipped file are example priors, not measurements. To replace
them with your own:

1. Run `python evals/run_eval.py` in live mode against the models you use and read the
   per-task results in `evals/report_live.md`.
2. Look at past runs with `Memory("earnedroute.db").model_stats()`, which counts review
   outcomes per model.
3. Edit the scores. Routing changes with the next run; there is no automatic update yet.

## Budget and resilience

Every model call (subtasks, planning, reviews, retries) is charged to one `BudgetBreaker`.
Before each call the breaker checks the worst case cost (full `max_tokens`), and each call
counts towards the iteration cap. When either limit is reached the run stops with status
`partial` or `failed`, the stop reason and an audit entry, and keeps all finished results.
It does not raise.

Rate limits and timeouts are retried with exponential backoff (honouring `Retry-After`), then
the call fails over to the next model in the router's chain. The sleep function is injectable,
so tests check the backoff schedule without waiting.

## Human approval

`config/policy.yaml` maps action types to `auto`, `needs_approval` or `forbidden`. The approval
callback is injectable. The CLI prompts on the terminal and shows the proposed payload plus
the outputs of earlier steps. The person can approve, reject, or edit the payload before the
step proceeds. The default callback denies, so nothing that needs approval runs unattended.

## Audit trail

Each run records `run_started`, the plan, every approval decision, routing decision, attempt,
model call (tokens, cost, latency, whether it was simulated), review verdict, tool call and
subtask result, then `run_finished`. Entries are written as the run goes, so an interrupted
run can still be read with `earnedroute audit <run_id>`.

## Food & Beverage demo

`examples/supplier_review/` plays an operations analyst at a Food & Beverage business who
checks synthetic supplier invoices and delivery notes against a price list. The anomalies are
found by plain Python checks run as a tool step, so they are real results on the synthetic
data. Models only summarise the findings and draft dispute emails, and the outbound step needs
approval. It only writes a local draft file. See the folder README for details.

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

Subtask      Status         Model                  Reviewer                         Cost USD
--------------------------------------------------------------------------------------------
check_docs   done           tool:supplier_checks   n/a                              0.000000
summarise    done           mock-alpha-small       mock-beta-small (passed)         0.000284
draft_emails done           mock-beta-large        mock-alpha-large (passed)        0.004429
queue_emails done           tool:outbox_writer     n/a                              0.000000

Spent: 0.004713 USD of 0.050000 USD budget, budget left: 0.045287 USD
Model calls: 4 (cap 30)
Run id: a1b2c3d4e5f6

Outbound step approved: queued drafts in outbox/supplier_emails_a1b2c3d4e5f6.md
Audit log for this demo: earnedroute audit a1b2c3d4e5f6 --db examples/supplier_review/output/demo.db
```
<!-- output:demo-run:end -->

In mock mode the summary and email text are placeholders from the mock provider.

## Evaluation

`evals/` holds twelve fixed tasks with programmatic checks and a harness that runs them under
three strategies: always the most expensive model, always the cheapest, and routed.

```
python evals/run_eval.py --mock
```

The table below is simulated. In mock mode a model answers correctly with a probability
derived from the example scores in the matrix, so these numbers show the simulator's
designed behaviour and that the harness works. They are not evidence about any real model.
Live results are pending.

<!-- output:eval-table:start -->
```text
| Strategy        | Tasks | Passed | Success rate | Total cost USD | Total latency s |
|-----------------|-------|--------|--------------|----------------|-----------------|
| most_expensive  |    12 |     11 |          92% |       0.014637 |            7.12 |
| cheapest        |    12 |      9 |          75% |       0.001226 |            6.64 |
| routed          |    12 |     10 |          83% |       0.008862 |            6.99 |
```
<!-- output:eval-table:end -->

## Live providers

Anthropic, OpenAI, Gemini and Ollama adapters call the public HTTP APIs with `httpx`, without
vendor SDKs. A provider is used in live mode when its variable is set: `ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, `GEMINI_API_KEY` or `OLLAMA_HOST`.

What is not verified:

- None of the adapters has been run against the real API. Tests use `httpx.MockTransport` with
  request and response shapes written from the public documentation, including the Anthropic
  `anthropic-version: 2023-06-01` header, the OpenAI `max_completion_tokens` field and the
  Gemini `v1beta` path.
- The two Anthropic entries (`claude-haiku-4-5` at 1.00 and 5.00 USD, `claude-sonnet-4-6` at
  3.00 and 15.00 USD per million input and output tokens) were read from the vendor pricing page
  and are marked `verified: false`. Check the ids and prices before use.
- The OpenAI, Gemini and Ollama entries are disabled placeholders with `model_id: SET-ME`. Fill
  in a model id and price from the vendor page linked in the file, then enable them.

## What broke and what I learned

These come from running a multi-model agent setup daily for several months.

- A worker with no iteration cap hit a provider rate limit an eighth of the way into a batch and
  left hundreds of uncommitted lines behind. Nothing stopped it cleanly and nothing recorded how
  far it got. That is why there is one shared budget breaker, an iteration cap, and a partial
  result instead of a crash.
- Sending code work to the cheapest model looked cheap per token. The second rounds and my own
  fix-up time erased the saving. So routing uses capability thresholds and the cost of getting
  the task done, and outcomes are logged per model and task type.
- A worker reporting "done, tests pass" is not evidence. I learned to check before accepting.
  Here a model from a different family reviews each output, and accepted work should still be
  verified independently.
- Some accounts are not entitled to models the config lists, and that only shows up at call
  time. A run should not stall on it. Availability needs a smoke test, and a failed model should
  hand over to the next one.
- Long calls were killed by timeouts before they wrote anything. Now steps are bounded and state
  is persisted as the run goes, so an interrupted run can be read from the audit trail.

## Limitations

- Capability scores are example priors until replaced by your own measurements.
- The model planner is tested only with the mock planner's fixed plan.
- Token estimates before a call are rough (about four characters per token).
- Approved actions have no side-effect executor beyond the demo's local outbox file.
- Review is a single verdict from one model. It can miss errors.
- There is no availability smoke test command yet; an unavailable model is only detected
  when a call fails, and then the run fails over.

## Roadmap

- Feed measured eval and run outcomes back into the matrix scores.
- A side-effect executor for approved actions, with dry-run by default.
- An availability smoke test for configured live models.
- Live evaluation results for the enabled models, published next to the simulated ones.

## Licence

MIT, see `LICENSE`.
