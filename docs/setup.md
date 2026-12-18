# Setting up earnedroute with your own models

This guide goes from installation to a live run with a budget cap. Every step before step 5
works without an API key.

## 1. Install

earnedroute is not published on PyPI. Install it from the git repository (Python 3.10 or later):

```
pip install "git+https://github.com/sahindemirbas/earnedroute.git"
```

or, to work on the code, clone it and run `pip install -e ".[dev]"`. Check with
`earnedroute --version`.

## 2. Create a project folder and run the mock job

```
earnedroute init --dir my-router
cd my-router
earnedroute run job.yaml --mock --yes
```

`init` writes `roster.yaml`, `policy.yaml`, a sample `job.yaml`, `.env.example` and a
`.gitignore` that ignores `.env` and the SQLite database. It looks at the environment: for every
provider whose key is set (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, ...) it adds and enables the
matching routes. With no key you get a mock-only setup that runs at once. It never writes a key
value to any file, and it does not overwrite existing files unless you pass `--force`.

Useful flags: `--mock-only` ignores keys, `--openai-model ID` and `--ollama-model ID` add a route
for those providers (their price is left at 0 and marked unverified until you fill it in).

Commands look for `roster.yaml` and `policy.yaml` in the current folder, then in `./config/`,
then fall back to the mock-only defaults packaged with earnedroute. `--roster` and `--policy`
point anywhere else.

## 3. Add your own models

Each route in `roster.yaml` is one provider plus one model in one role:

```yaml
  - name: my-gateway-small          # any unique name; jobs and pins refer to it
    provider: openai_compatible      # mock, anthropic, openai, gemini, ollama, openai_compatible
    base_url: https://gateway.example/api
    api_key_env: MY_GATEWAY_KEY      # the variable that holds the key, never the key itself
    model_id: vendor/model-name
    family: vendorx                  # used to keep producer and reviewer apart
    tier: 1                          # 1 is the cheapest; escalation goes to a higher tier
    pricing: {input_per_mtok: 0.20, output_per_mtok: 0.80, verified: true}
    default_for: [extraction, classification]
    escalate_to: my-gateway-large    # optional; otherwise the next tier that lists the task type
    timeout_s: 60
    use_for: ...
    avoid: ...
```

`openai_compatible` covers hosted gateways and local servers that speak the OpenAI Chat
Completions format. It is tested only against hand-written request and response shapes.

Set `orchestrator:` to the route that should plan goal-only jobs; pick a strong one. Without a
usable orchestrator route, a goal-only job runs as one `reasoning` subtask on the roster default
(set `task_type:` in the job to choose another). Then:

```
earnedroute roster --check
```

It prints every error (unknown task type, unknown provider, missing price, an `escalate_to` that
does not exist, a placeholder model id on an enabled route) and warnings for things that load but
will hurt routing: a route with no reviewer from a different family, a cheaper route with no
escalation target, a price that is missing or unverified, a task type no route is default for,
and a task type whose default is decided only by name order. It then lists the default route for
each task type.

### Which route is the default

When several enabled routes list a task type in `default_for`, the default is the one with the
lowest tier, then the lowest list price, then the first name in alphabetical order. The order of
routes in the file and of entries in `default_for` does not matter. A pin in `policy.yaml` wins
over this rule. Stronger routes that also list the task type are where escalation goes when the
cheaper route has no `escalate_to`. If you want one specific route as the default, list the task
type on that route only, or pin it.

### Writing `use_for` and `avoid`

The orchestrator model reads these texts to decide who gets which subtask, so write them as you
would brief a colleague:

- Be concrete about inputs and outputs: "extraction from invoices and delivery notes into JSON",
  not "good at data".
- Say what the route is for in this job mix, not what the vendor says the model is good at.
- Put cost and speed facts in `avoid` when they matter: "routine work; most expensive route".
- Keep each to one or two sentences. Longer texts cost tokens on every plan.
- Treat them as starting assumptions. The ledger will demote a route where it keeps failing;
  when that happens, update the text too, or the orchestrator will keep proposing it.

### Splitting producer and reviewer families

Output is always reviewed by a route from a different `family`. Models from one vendor tend to
share blind spots, so set `family` by vendor or model lineage, not by size. You need at least two
families with an enabled route that lists `review` in `default_for`; otherwise output is marked
`unreviewed` and is not graded. A cheap model from the second family is usually enough as a
reviewer for extraction and classification. Use a stronger reviewer for reasoning and code.

## 4. Pins, output limits and the policy file

`policy.yaml` decides which actions run automatically, need approval or are forbidden. It also
holds optional pins and the output cap:

```yaml
pins:
  coding: my-gateway-large
max_output_tokens: 4000
```

A pin wins over the ledger and the roster defaults, even when the route is demoted.

A subtask may produce at most `max_tokens` output tokens: 1500 unless the job file sets it, or the
orchestrator model sets it per subtask in its plan (100 to 4000). Reasoning models count their
thinking against this limit. When a reply is cut off at the limit, earnedroute does not review or
grade it. It retries once on the same route with double the limit, up to `max_output_tokens`
(default 4000). If the reply is still cut off, the subtask ends as `truncated` with a note to raise
the limit, and the ledger is left alone, so a limit that was too small does not demote a good
route.

## 5. Check access, then the first live run

```
export ANTHROPIC_API_KEY=...   # or put keys in .env and load it in your shell
earnedroute smoke
```

`smoke` makes one tiny call (about ten tokens) per enabled route and prints `ok`, `failed` with a
reason (key rejected or not permitted, model not found or not permitted for this account,
timeout, rate limited) or `skipped` (for example `missing key: set GEMINI_API_KEY`). The diagnosis
logic is tested with mocks only; the exact error codes some vendors return may differ.

Then run with a small budget. The budget is shared by every call in the run and checked before
each call from an estimate, so the last call can overshoot it by at most one call's cost:

```
earnedroute run job.yaml --budget 0.20
```

If anything in the policy needs approval you are asked on stdin; `--no-approve` rejects all such
actions, `--yes` approves them.

## 6. Read the ledger

```
earnedroute ledger              # good, ok, bad and the last 4 outcomes per route and task type
earnedroute roster              # demoted routes are marked
earnedroute audit RUN_ID        # every assignment with its reason, every review and grade
earnedroute ledger --reset --route my-gateway-small --task-type coding
```

Reset a route's history after you change its model version or the prompts, so old outcomes do
not keep it demoted.

## 7. Use it from Python

See `examples/library_usage.py`: load a roster with `load_roster(find_config("roster"))`, build
providers with `build_providers(roster)`, run a job with `Orchestrator(...).run(parse_job(...))`
and read outcomes with `Ledger(memory).rows()`.

## What has not been verified

- Installing from the git URL in a clean environment was not run as part of the tests; the tests
  use the editable install and check that the packaged default configs are present.
- `init` key detection, `smoke` diagnostics and the OpenAI-compatible provider are tested only
  with mocks and hand-written response shapes.
