# Evaluation harness

`run_eval.py` runs the twelve fixed tasks in `tasks/` under three strategies and
reports success rate, total cost and total latency per strategy:

- `most_expensive`: always the enabled model with the highest list price
- `cheapest`: always the enabled model with the lowest list price
- `routed`: the earnedroute router's choice for each task

Each task file states a capability, a difficulty, the input, a reference answer
and programmatic checks (expected JSON fields, expected flagged items, required
phrases, word limits). Tests make sure every reference answer passes its own checks.

```
python evals/run_eval.py --mock   # writes evals/report.md and evals/results.json
python evals/run_eval.py          # live: writes evals/report_live.md and evals/results_live.json
```

## Read this before quoting any number

In mock mode a simulated provider answers correctly with a probability derived
from the example capability scores in `config/models.yaml`, and costs and latencies
are simulated. The committed `report.md` therefore shows the simulator's designed
behaviour. It demonstrates that the harness runs and reports. It is not evidence
about any real model, and it does not show that routing saves money in practice.

Live results are pending. A live run uses whatever models are enabled in the
matrix and whose provider is configured through environment variables; prices come
from the matrix and must be verified by the user first.
