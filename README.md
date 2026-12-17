# earnedroute

Status: work in progress (phase 1: core library, providers, CLI and tests).

earnedroute is a small Python library and CLI for running a job across several
language models. A job is split into subtasks. Each subtask is routed to the
cheapest model whose capability score clears the subtask's difficulty
threshold, a model from a different provider family reviews the output, and a
shared budget breaker, an iteration cap, retries with backoff and provider
failover keep the run bounded. Actions marked as risky in a policy file wait
for human approval. Every step is written to a SQLite audit log.

It runs without any API key through a deterministic mock provider. Mock model
names start with `mock-` and their outputs, costs and latencies are simulated.

## Install

```
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Try it with the mock provider

```
.venv/bin/earnedroute run examples/sample_job.yaml --mock --yes
.venv/bin/earnedroute audit <run_id>
.venv/bin/earnedroute models
```

## Notes

- Capability scores in `config/models.yaml` are example priors, not measured
  results. Replace them with your own evaluation results.
- Live model ids and prices in `config/models.yaml` must be checked against
  the vendor pricing pages before use; entries are marked as unverified.
- Live providers (Anthropic, OpenAI, Gemini, Ollama) call the public HTTP APIs
  with httpx and read keys from environment variables. They are tested only
  against mocked HTTP transports.

## Licence

MIT
