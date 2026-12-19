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

`init` writes `roster.yaml`, `policy.yaml`, a sample single-call `job.yaml`, a small workspace job
(`workspace_job.yaml` and a tiny package under `workspace/` with one failing test, see section 5),
`.env.example` and a `.gitignore` that ignores `.env`, the SQLite database and `earnedroute-runs/`.
It looks at the environment: for every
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

Gemini models on Vertex AI use the `gemini` provider with a project path as `base_url` and an API
key that is allowed to call Vertex AI:

```yaml
  - name: vertex-gemini
    provider: gemini
    base_url: "https://aiplatform.googleapis.com/v1/projects/${GOOGLE_CLOUD_PROJECT}/locations/global/publishers/google"
    api_key_env: VERTEX_API_KEY
    model_id: ...
```

A `${NAME}` in `base_url` is filled from the environment, so the project id stays out of the
roster file. If the variable is not set the route is skipped and `earnedroute smoke` says which
one is missing.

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

## 3b. Subscription providers (no API keys)

Instead of API keys you can use the plans you already pay for, through each vendor's official CLI
sign-in. Three opt-in providers do this:

| Provider | Models | Sign-in it reads | How it calls the model |
|---|---|---|---|
| `openai-codex` | GPT (`gpt-6-luna`, `gpt-6.1-terra`, `gpt-6.1-sol`, `gpt-6.3-astra`) | `~/.codex/auth.json` from `codex login` (ChatGPT sign-in; `$CODEX_HOME` respected) | `POST https://chatgpt.com/backend-api/codex/responses`, streamed, `store: false`, native tool calls |
| `anthropic-oauth` | Claude (`claude-sonnet-5-5`, `claude-opus-5-5`, `claude-fable-5-2`) | `~/.claude/.credentials.json` from `claude` /login (`$CLAUDE_CONFIG_DIR` respected), or `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token` | Messages API with a Bearer token and the Claude Code headers; native tool use |
| `antigravity` | Gemini (`gemini-4-hydrogen`, `-neon`, `-argon`, `-carbon`) | the `agy` CLI's own login (`agy login`) | runs `agy --output-format stream-json` once per call |

**GPT routes need a ChatGPT plan that includes Codex.** Without one, `codex login` may still
succeed, but calls fail (HTTP 400 `model_not_found` "not supported when using Codex with a ChatGPT
account", or 401/403). In the live check on an account without a paid plan only `gpt-6-luna`
answered; `gpt-6.1-terra`, `gpt-6.1-sol` and `gpt-6.3-astra` returned that HTTP 400 (see
`evals/subscription_smoke.md`). The routes stay enabled: at run time a failing route is recorded
and the call fails over to the next route in the chain, it does not stop the run.

Sign in once per CLI, on the machine that runs earnedroute:

- **GPT:** `codex login` and choose "Sign in with ChatGPT" (an API-key login does not count).
- **Claude:** either run `claude` and sign in with `/login`, which writes
  `~/.claude/.credentials.json`, or run `claude setup-token` and export the printed token as
  `CLAUDE_CODE_OAUTH_TOKEN` (the variable wins over the file). Useful where the CLI stores its login
  elsewhere and the file holds empty tokens, as on the test machine here.
- **Gemini:** `agy login` (Google sign-in). `agy models` lists the models your plan serves.

`evals/roster_subscription.yaml` mirrors an 11-role model map (4 GPT, 4 Gemini, 3 Claude). Use it
directly, or let `earnedroute init --subscription` add the routes of every CLI you are signed in to.
`gemini-4-argon` is in the roster but `enabled: false`: agy 1.6.1 does not know that model.

```bash
earnedroute roster --check --roster evals/roster_subscription.yaml
earnedroute smoke --roster evals/roster_subscription.yaml
```

**Missing sign-ins do not break the roster.** A provider whose CLI is not signed in (or whose
token has expired) is skipped with the command to run, like a route with a missing API key. Every
task type keeps a route when one family is gone: `gpt-6.1-sol` is the default reviewer, and when
GPT is unavailable or fails, Claude work is reviewed by `gemini-4-carbon` and Gemini work by a
Claude route (the reviewer is always from another family). This is tested in
`tests/test_subscription_providers.py`.

Design choices:

- **Tokens.** Read from the CLI's file at every call; never copied, logged or written to the
  ledger, and scrubbed from every error. earnedroute **does not refresh**: refresh tokens rotate and
  the CLIs refresh on their own schedule, so writing back would race them. An expired token fails
  with "run `codex` / `claude` once to refresh". Nothing under `~/.codex` or `~/.claude` is written.
- **agy.** The token file is never opened; it is symlinked into a temporary private `HOME`, with an
  empty working folder. In agent mode tools are offered as a `<tool_call>{json}</tool_call>` text
  protocol and parsed into normal tool calls, so earnedroute's own tool loop and sandbox run them.
  agy's native tools are never allowed: the first native tool step kills the process and fails the call.
  Model ids are passed as written (`gemini-4-hydrogen`), with `--effort` only when a role sets one;
  agy accepts bare ids as well as its `-low/-medium/-high` suffixed names, so no suffix is added.
- **Billing.** Routes say `billing: subscription`. Cost shows as **0 USD, which is not free**: the
  plan's flat fee and usage limits apply. Token counts are still recorded. The cost-saving numbers
  in this README are for metered API prices and say nothing about subscription limits.
- **Terms.** Using subscription OAuth outside the vendor's own app may break that vendor's terms of
  service. These providers are opt-in; you decide whether to use them.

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

## 5. Workspace jobs: agent workers

A job with a `workspace:` folder runs its subtasks as tool-using agents. The smallest job gives
only a goal; the orchestrator route reads a listing of the folder and writes a brief per subtask:

```yaml
name: menu-line-total-fix
goal: >
  The test suite of the menu package fails. Find the bug in the package code, fix it
  without changing the tests, and make python3 -m pytest -q pass.
task_type: coding        # used if the plan falls back to one subtask
workspace: workspace     # relative to the job file
budget_usd: 0.10
max_iterations: 40
```

You can also declare the subtasks yourself. Each one may set `mode` (`agent`, the default in a
workspace job, or `call` for one model call that returns text), a `context` and a `done` list:

```yaml
subtasks:
  - id: fix_total
    task_type: coding
    mode: agent
    prompt: Fix the line total in menu/prices.py without changing the tests.
    context: menu/prices.py computes order line totals; tests/ holds the tests.
    done:
      - python3 -m pytest -q exits 0
      - no file under tests/ was changed
```

Write done criteria the reviewer can check itself: a command and its expected result, a file that
must or must not change, a value in an output file. The reviewer agent runs in its own throwaway
copy of the worker's folder with read tools and allowed commands, gets the brief, the list of files
the worker changed (found by comparing the folder before and after) and the worker's report, and
returns met or not met with evidence for each criterion. A worker that fails review gets one
revision with the findings; if that fails too, a stronger route continues from the same folder.

### Working copy, `--in-place` and `--runs-dir`

By default your folder is not changed. The run copies the workspace to
`earnedroute-runs/RUN_ID/workspace` (version control folders, virtual environments and caches are
left out), all subtasks work there one after another, and the run summary lists the files changed
against the original. Review the copy and take what you want to keep.

```
earnedroute run workspace_job.yaml --budget 0.10                      # working copy
earnedroute run workspace_job.yaml --budget 0.10 --runs-dir /tmp/runs   # copies made elsewhere
earnedroute run workspace_job.yaml --budget 0.10 --in-place             # agents edit the folder itself
earnedroute run job.yaml --workspace ./other-folder                     # override the job's workspace
```

Use `--in-place` only on a folder under version control, so you can see and undo what the agents
did.

### Commands and approval

Agents run commands through the `run_command` tool, without a shell, with a timeout and with an
environment that drops variables that look like secrets. The rules are in `policy.yaml`:

```yaml
commands:
  allow: [python, python3, pytest, ruff, ls, cat, git status, git diff]  # run without asking
  deny: [sudo, su, doas, dd, mkfs, shutdown, reboot, poweroff, halt]    # always refused
  allow_shell: false   # if true, shell syntax (pipes, ;, >) is allowed, always with approval
  timeout_s: 60
  env_allow: []        # extra environment variables to pass through
```

Entries in `allow` are command prefixes matched on whole words. Any other command needs approval:
you are asked on stdin, `--yes` approves and `--no-approve` refuses. The reviewer gets the same
command rules but no file-writing tools. Keep the allow list short: every entry is a program that
can do anything your user account can (see Limitations below).

### Agent limits in `policy.yaml`

```yaml
agent:
  max_steps: 20          # model calls per agent (worker or reviewer)
  context_chars: 60000   # above this, older tool results in the history are shortened
  max_tokens: 2048       # output limit of each agent model call
```

### Cost of agent runs

An agent run makes many model calls: the plan, every step of every worker, every step of every
reviewer, a revision and possibly an escalation. Each step resends the history so far, so input
tokens grow with the number of steps. Three limits bound it, and the run stops with status
`partial` at whichever comes first:

- `--budget` (or `budget_usd` in the job): the USD cap for every call in the run.
- `--max-iterations` (or `max_iterations` in the job): the cap on model calls for the run.
- `agent.max_steps` in `policy.yaml`: the cap on model calls of one agent.

Start with a small budget, for example `--budget 0.10 --max-iterations 30`, read the summary and
`earnedroute audit RUN_ID`, and raise the limits once you know what a typical run of your job costs.

## 6. Check access, then the first live run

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

## 7. Read the ledger

```
earnedroute ledger              # good, ok, bad and the last 4 outcomes per route and task type
earnedroute roster              # demoted routes are marked
earnedroute audit RUN_ID        # every assignment with its reason, every review and grade
earnedroute ledger --reset --route my-gateway-small --task-type coding
```

Reset a route's history after you change its model version or the prompts, so old outcomes do
not keep it demoted.

## 8. Use it from Python

See `examples/library_usage.py`: load a roster with `load_roster(find_config("roster"))`, build
providers with `build_providers(roster)`, run a job with `Orchestrator(...).run(parse_job(...))`
and read outcomes with `Ledger(memory).rows()`.

## Limitations

- File tools are confined to the workspace, but commands are not: an allowed command such as
  `python` can read other files on the machine and use the network. This is not a sandbox. Use a
  container or a throwaway machine for untrusted work.
- Workers run one at a time; there are no parallel workers.
- Agent mode was run live on 2026-12-18 on one job only, the bug-fix demo in `examples/agent_demo`:
  `claude-opus-5-5` planned and fixed the bug as an agent, and `gemini-4-hydrogen` on Vertex AI
  reviewed it by running the tests in its own copy and passed every criterion (7 model calls,
  about 0.07 USD at list prices). One job is not a measurement.
- Tool calling has been exercised live for Anthropic and Gemini only (Gemini API and Vertex AI).
  For OpenAI, OpenAI-compatible and Ollama it is unit-tested against hand-written shapes.
- Commands run with the PATH of the shell that started `earnedroute`. Activate the environment that
  has your test runner first, or the agents will not find it.
- In mock mode, agents without a script make no edits and the default mock reviewer passes them
  without running a command, so a mock run of your own workspace job shows the flow, not a result.

## What has not been verified

- Installing from the git URL in a clean environment was not run as part of the tests; the tests
  use the editable install and check that the packaged default configs are present.
- `init` key detection, `smoke` diagnostics and the OpenAI-compatible provider are tested only
  with mocks and hand-written response shapes.
