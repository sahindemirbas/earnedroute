# Live smoke of the subscription roster, 2026-12-19

All runs on a Raspberry Pi 5. Claude Code was not signed in on this machine
(`~/.claude/.credentials.json` holds empty tokens), and the ChatGPT account has no paid plan.

## 1. Whole roster, subscription sign-ins

`earnedroute smoke --roster evals/roster_subscription.yaml`, before `gemini-4-argon` was disabled:

| Route | Result | Detail |
|---|---|---|
| gemini-4-hydrogen | ok | 13087+71 tokens, reply OK |
| gemini-4-neon | ok | 12370+27 tokens, reply OK |
| gemini-4-carbon | ok | 12365+30 tokens, reply OK |
| gemini-4-argon | failed | agy 1.6.1: `model gemini-4-argon is not recognized as a known model or custom model in settings` |
| gpt-6-luna | ok | 29+5 tokens, reply OK |
| gpt-6.1-terra | failed | HTTP 400 `model_not_found`: "The 'gpt-6.1-terra' model is not supported when using Codex with a ChatGPT account." |
| gpt-6.1-sol | failed | same HTTP 400 `model_not_found` |
| gpt-6.3-astra | failed | same HTTP 400 `model_not_found` |
| claude-sonnet-5-5 | skipped | Claude Code not signed in (`~/.claude/.credentials.json` has no token) |
| claude-opus-5-5 | skipped | same |
| claude-fable-5-2 | skipped | same |

After this run `gemini-4-argon` was set to `enabled: false`, and `gemini-4-carbon` became the
GPT-free reviewer of Claude work. The GPT routes stay enabled; their failures fail over at run time.

## 2. Cheap routes again, after the change

Gemini routes and `gpt-6-luna` only (a throwaway roster with those 4 routes): 4 ok, 0 failed.

| Route | Result | Detail |
|---|---|---|
| gemini-4-hydrogen | ok | 13063+27 tokens |
| gpt-6-luna | ok | 29+5 tokens |
| gemini-4-neon | ok | 12378+73 tokens |
| gemini-4-carbon | ok | 12375+2 tokens |

## 3. Claude over the paid API key, not the subscription

The `anthropic-oauth` path could not be tested live here (no Claude Code sign-in). To exercise the
Claude routes anyway, the user approved one small test over the **paid Anthropic API key**: a
throwaway copy of `roster_subscription.yaml`, outside git, with the three Claude routes switched to
`provider: anthropic` and metered prices (sonnet 2/10, opus 4/20 USD per Mtok from
`roster_live.yaml`; fable is not listed there, so the opus price was assumed). This tests the Claude
models and the mixed-family run, **not** the Claude subscription provider.

Smoke, one call each:

| Route | Result | Detail |
|---|---|---|
| claude-sonnet-5-5 | ok | 18+4 tokens, 0.000076 USD |
| claude-opus-5-5 | ok | 18+4 tokens, 0.000152 USD |
| claude-fable-5-2 | ok | 18+5 tokens, 0.000172 USD (assumed price), but the reply text was empty |

Agent run of `examples/agent_demo` (run `f24028d8772e`, `--yes`, budget 0.40 USD, working copy only):

- The orchestrator `claude-opus-5-5` assigned `fix_bug` to `claude-opus-5-5` (agent mode). It ran
  pytest, read the files, fixed `pantry/invoice.py` (+1 -1, `discount_pct / 100`), and the tests passed.
- Review chain `gpt-6.1-sol`, then `gemini-4-carbon`. `gpt-6.1-sol` failed with the HTTP 400
  `model_not_found` above, and the call failed over to `gemini-4-carbon`. carbon reviewed as an
  agent through agy, using the text tool protocol (pytest, three `read_file`, `list_dir`), and
  passed all 4 criteria with a passing check receipt.
- 7 model calls. Ledger cost **0.060548 USD** (all Claude: planning 0.016292, worker 0.044256;
  Gemini 0 USD, subscription).

Total API-key spend for section 3: 0.000400 + 0.060548 = **0.060948 USD**.

Subscription costs are shown as 0 USD: paid by the plans, not free. The Gemini input counts
(about 12k tokens for "Say OK") include agy's own system prompt.
