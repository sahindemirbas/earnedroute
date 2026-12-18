# Local proxy: `earnedroute serve`

`earnedroute serve` starts a small HTTP server on your machine. It speaks the OpenAI Chat Completions API, so a tool that already talks to OpenAI can use the earnedroute roster by changing one base URL.

## What it is and is not

It is a thin routing proxy in front of your own provider accounts. For each request it picks a route from your roster, calls that provider with your keys, and returns the answer in OpenAI shape.

It is not a trained router. The choice comes from the same rules as job runs: policy pins, the roster's `default_for` lists and tiers, and ledger demotions. It does not read the prompt to guess which model is best.

It is not a hosted service. It runs as one process on your machine, and nothing is sent anywhere except to the providers in your roster.

## Start it

```bash
earnedroute serve --mock                 # deterministic mock provider, no keys, no cost
earnedroute serve                        # live routes, keys from the environment
earnedroute serve --budget 2.50 --port 8787 --roster roster.yaml --policy policy.yaml
```

Options:

- `--host` - bind address, default `127.0.0.1`. Any other address needs an access token (see Security).
- `--port` - default `8787`. Use `0` for any free port.
- `--budget` - one budget in USD for the whole server process, default `1.0`.
- `--roster`, `--policy` - the same files and discovery rules as `earnedroute run`.
- `--mock` - use the mock provider only.
- `--db` - SQLite file for the audit trail and the ledger, default `earnedroute.db` or `$EARNEDROUTE_DB`.
- `--quiet` - do not log one line per request.

Stop it with Ctrl-C. It prints the run id and the money spent.

## Point a client at it

OpenAI Python SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="unused-locally")
reply = client.chat.completions.create(
    model="earnedroute/coding",
    messages=[{"role": "user", "content": "Write a function that reverses a list."}],
)
print(reply.choices[0].message.content)
```

The SDK needs some API key value. Locally any value works; if the server has a token, use the token.

curl:

```bash
curl -si http://127.0.0.1:8787/v1/chat/completions \
  -H "content-type: application/json" \
  -d '{"model": "earnedroute/auto", "messages": [{"role": "user", "content": "Say hello"}]}'
```

## Endpoints

- `POST /v1/chat/completions` - OpenAI Chat Completions.
- `POST /v1/messages` - Anthropic Messages, for clients that speak that API. Same routing, same headers.
- `GET /v1/models` - the virtual models and every enabled route.
- `GET /healthz` - liveness, run id, budget left. Needs no token.

## Model names

- `earnedroute/auto` - the selector chooses for the default task type. Set it with `serve.default_task_type` in policy.yaml (default `reasoning`).
- `earnedroute/<task type>` - the selector chooses for that task type, for example `earnedroute/coding` or `earnedroute/extraction`. The task types are the ones your roster knows.
- a route name from the roster, for example `mock-small-a` - that route only, passed through unchanged, no failover.

Any other name gets a 404 in OpenAI error shape with code `model_not_found`.

## Response headers

- `x-earnedroute-route` - the route that produced the answer.
- `x-earnedroute-reason` - why: `pin for coding`, `roster_default for reasoning`, `explicit route`, `..., failover from X`, `escalated from X (empty)`.
- `x-earnedroute-cost-usd` - cost of this request from roster prices, including retries and escalation.
- `x-earnedroute-escalated` - `true` when the cascade sent the request to a stronger route.
- `x-earnedroute-request-id` - the id used in the audit trail.

The `model` field of the response body is the route name, not the name you asked for.

## What happens around each call

- Retry, failover and rate limiting work as in job runs: retryable errors are retried with backoff, then the next candidate route is tried.
- Every attempt is charged to one server-wide budget. Before each call the estimated cost is checked; if it does not fit, the server answers 429 with code `budget_exhausted` and makes no upstream call. Restart with a larger `--budget` to continue.
- A reply cut off at the server's default output limit is retried once with double the limit (up to `max_output_tokens` in policy). If the client set `max_tokens` itself, that limit is respected and the reply comes back with `finish_reason: "length"`.
- Every request is written to the audit trail: endpoint, model asked for, route, reason, tokens, cost, latency, status and the attempts. The prompt and the reply text are not stored. To see it:

```bash
earnedroute audit <run id printed at start>
```

## Cascade (optional, off by default)

With this in policy.yaml:

```yaml
serve:
  verify: heuristic
  max_escalations: 1
```

each answer is checked by cheap deterministic rules:

- empty reply
- a refusal phrase at the start (for example "I can't help with")
- cut off at the output limit
- not valid JSON, when the request asked for `response_format` `json_object` or `json_schema`

If a rule fails, the request is sent to the route's `escalate_to` target, at most `max_escalations` steps per request. If the stronger route cannot be reached or the budget is used up, the first answer is returned. Requests for a named route are never escalated.

With the cascade on, each checked answer is also written to the ledger as good or bad, so routes that keep failing get demoted, as in job runs. A reply that was only cut off is not graded bad. These grades are weaker evidence than the grades of job runs: there a reviewer from another model family reads the answer, here only the simple rules above are checked. With the cascade off, nothing is written to the ledger.

## Policy settings

All are optional, under `serve:` in policy.yaml:

- `default_task_type` - task type for `earnedroute/auto`.
- `verify` - `off` or `heuristic`.
- `max_escalations` - escalation steps per request, default 1.
- `max_body_bytes` - largest request body, default 1000000.
- `default_max_tokens` - output limit when the client sets none, default 1024.
- `min_interval_s` - optional pacing per provider key, for example `{openai: 0.5}`.

Policy pins also apply to the proxy.

## Security

- The server binds to `127.0.0.1` by default and needs no token there.
- To bind to any other address, set `EARNEDROUTE_SERVE_TOKEN` in the environment. Without it the command refuses to start. Clients send the token as `Authorization: Bearer <token>` (or `x-api-key` for Anthropic-style clients). The comparison is constant-time.
- The token protects the endpoint, not the traffic: there is no TLS. Put a TLS-terminating reverse proxy in front if you expose it beyond one machine.
- Request bodies over `max_body_bytes` are refused with 413 before they are read.
- Upstream API keys stay on the server. Provider errors are returned as a short OpenAI-style error that names the routes and the kind of failure (for example `auth_error`, `rate_limited`), never the upstream message, a key or a stack trace. Key values from the environment are also masked in everything the server writes.
- Anyone who can reach the port can spend your budget. Keep `--budget` small.

## Limitations

- Streaming is simulated. With `stream: true` the server waits for the full answer, then sends it as server-sent events: one chunk with the whole content (and tool calls), one finish chunk, then `data: [DONE]` (and a usage chunk if `stream_options.include_usage` is set). Clients work, but nothing arrives token by token.
- One process, threads per request. The budget and the counters live in memory and start again with each server process.
- Text only. Image, audio and file content parts are refused with 400.
- Not supported from the Chat Completions API: `n` other than 1, `logprobs`, `seed`, `stop`, `presence_penalty`, `frequency_penalty`, `logit_bias`, `parallel_tool_calls` and forcing a specific tool with `tool_choice` (only `none` is honoured). Unknown fields are ignored. `response_format` is used only by the cascade check, it is not passed to the provider.
- No embeddings, completions (legacy), assistants, files or audio endpoints.
- The Anthropic endpoint supports text, `tool_use` and `tool_result` blocks only.
