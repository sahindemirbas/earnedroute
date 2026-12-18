# Roles and risk

This page covers four optional additions to how a run is checked and how hard
each model is asked to think:

- a plan verifier that reads the orchestrator's plan before any worker starts
- a risk level per subtask, with review depth set by risk
- an effort level per role, sent to the provider
- a security reviewer for security-relevant subtasks

All four are off by default. With the shipped `policy.yaml` and `roster.yaml`
a run behaves as before. Every subtask still gets a risk level (the default,
`medium`), and it is recorded, but every level maps to the normal
cross-family review and no effort is sent.

## Plan verifier

When a job gives only a goal, the orchestrator route writes the plan. With the
plan verifier switched on, a second route reads that plan before any worker
runs. It makes one call with no tools and answers `PLAN: READY` or
`PLAN: REVISE` with notes.

- On READY the run starts.
- On REVISE the orchestrator route gets the notes and one chance to write a
  new plan. The verifier then reads the new plan once more.
- If the verifier still says REVISE, `plan_verifier.on_revise` decides. The
  default is `proceed`: the run goes ahead with the revised plan and a note
  saying so is added to the run result. With `stop` the run ends with stop
  reason `plan_not_ready` and no worker runs.

The default is `proceed` because the verifier is advisory: a second model that
disagrees is not proof that the plan is wrong, and every subtask is still
reviewed after it runs. Use `stop` when a wrong plan is expensive.

A reply without a `PLAN:` line counts as REVISE. If the verifier call fails or
is cut off, the plan is used as it is and the audit trail says why.

Which route verifies:

1. `roles.plan_verifier` in the roster, if set and usable
2. otherwise the first review route from a family other than the orchestrator
   route's family
3. otherwise any other review route (same family, when no other family is
   available)

Its calls are charged to the run's budget like every other call. Jobs that
declare their own subtasks are not plan-verified.

Audit events: `plan_proposed`, `plan_verdict` (round, verifier, verdict,
notes), `plan_revised`, `plan_revision_failed`, `plan_not_ready`,
`plan_verification_skipped`. The run result has a `plan_verification` list
with one entry per verdict.

## Risk levels

Every model subtask gets a risk level: `low`, `medium` or `high`. The first
source that applies wins:

1. `risk:` on the subtask in the job file
2. `risk` set by the orchestrator route in its plan (it is asked for one only
   when the policy has a `risk` section)
3. rules:
   - the subtask's action type needs approval in the policy: `high`
   - in a workspace job, the brief names a path that matches one of
     `risk.high_paths`: `high`
4. `risk.default` (default `medium`)

In a workspace job the level is checked again after the worker finishes. If
the worker changed a file that matches `risk.high_paths`, the subtask is
raised to `high` before it is reviewed (audit event `risk_raised`).

The level, its source and the reason are written to the audit trail
(`risk_assessed`) and to the subtask result (`risk`, `risk_source`,
`risk_reason`, `review_depth`).

### Review depth

`risk.review` maps each level to a depth:

- `checks`: only the subtask's deterministic checks run, no model review. A
  subtask with no checks ends as `unreviewed` (not graded), because nothing
  verified it.
- `review`: the normal cross-family review (one call, or the verifying review
  agent in a workspace job).
- `thorough`: the same review, but the strongest available reviewer from
  another family goes first.

Security review is separate from depth: it runs whenever a subtask is
security-relevant, at any depth.

## Security reviewer

A subtask is security-relevant when:

- the job file says `security: true`, or the orchestrator's plan does, or
- in a workspace job, the brief or the changed files match `risk.high_paths`
  (unless the job file says `security: false`)

For these subtasks a security reviewer runs after the normal review passes.
It is a read-only, single call with its own prompt. It looks for prompt or
command injection, secrets in code or output, unsafe command or file
handling, weakened authentication and permission changes. In a workspace job
it reads the worker's report and the current text of the changed files
(bounded).

Its verdict must pass too. A rejection is treated like a normal review
rejection: the worker gets the notes for one revision, then the subtask
escalates. If no security reviewer from another family is available, or its
reply is unusable, the subtask ends as `unreviewed`.

Which route: `roles.security_reviewer` in the roster, if set and usable and
not from the producer's family; otherwise a review route from another family,
preferring one other than the route that did the normal review.

Audit events: `security_review`, `security_review_skipped`. The subtask
result has `security`, `security_reviewer`, `security_status` and
`security_notes`.

## Effort per role

`effort` in the policy sets a level (`low`, `medium` or `high`) for any of the
roles `worker`, `reviewer`, `planner`, `plan_verifier` and
`security_reviewer`. A route in the roster can override it with `effort:`,
either one level for every role or a mapping per role. When neither sets a
level, no effort parameter is sent and the request is exactly as before.

How each provider module sends it:

| Provider | API shape used | Parameter sent | Documentation (read 18 December 2026) |
|---|---|---|---|
| anthropic | Messages API | `output_config.effort` | https://platform.claude.com/docs/en/build-with-claude/effort |
| openai, openai_compatible | Chat Completions | `reasoning_effort` | https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create/ |
| gemini (also on Vertex AI) | generateContent | `generationConfig.thinkingConfig.thinkingLevel` | https://ai.google.dev/gemini-api/docs/generate-content/thinking |
| ollama | `/api/chat` | `think` set to the level | https://docs.ollama.com/api/chat |

The mapping is implemented from the vendor documentation above. It has not
yet been exercised against live accounts. Points to know:

- Not every model accepts the parameter. Older Claude models, OpenAI models
  without reasoning and Gemini models before Gemini 3 may reject it or ignore
  it. Gemini 2.5 models take `thinkingBudget`, which is not mapped.
- Ollama accepts levels only for some models. Others take only `true` or
  `false` and may reject a level.
- Servers behind `openai_compatible` may not know `reasoning_effort`.

Set effort only on routes whose models support it, or per route in the roster.

## Example

`policy.yaml` (added to the existing keys):

```yaml
effort:
  worker: medium
  reviewer: high
  plan_verifier: low
plan_verifier:
  enabled: true
  on_revise: proceed   # or stop
risk:
  default: medium
  high_paths: ["auth/*", "*secret*", "migrations", "*.pem"]
  review:
    low: checks
    medium: review
    high: thorough
```

`roster.yaml`:

```yaml
roles:
  plan_verifier: reviewer-route
  security_reviewer: security-route
routes:
  - name: security-route
    provider: anthropic
    family: claude
    model_id: claude-sonnet-4-5
    effort: high          # or {security_reviewer: high, reviewer: medium}
    ...
```

Job file:

```yaml
subtasks:
  - id: rotate-key
    task_type: coding
    prompt: Move the API key out of settings.py into an environment variable.
    risk: high
    security: true
```

## What it does not do

- The plan verifier does not rewrite the plan and does not see the
  workspace files, only the plan and the goal.
- Risk rules look at action types and path names. They do not read file
  contents or judge what a change means.
- `checks` depth does not make unchecked work count as done.
- The security reviewer is a model reading text. It can miss problems and is
  not a replacement for a security audit or static analysis.
- Effort values are passed through as they are. There is no translation to
  token budgets and no check that the model supports the parameter.
