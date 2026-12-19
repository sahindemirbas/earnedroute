# Visible tests benchmark, 2026-12-18

The first live run of the public benchmark harness, with the test file in the worker's
workspace. It is kept here as measured. The README now leads with the hidden acceptance tests
mode, which was added because in this run the cheap model alone solved 21 of 22 tasks and the
review and escalation path never fired. In the later hidden-tests runs it did fire; see the
README.

A live run of the public benchmark harness on 2026-12-18: 22 Python exercises from
Aider-AI/polyglot-benchmark, one repeat, real providers, 0.30 USD budget per run. The worker could
see and run the test file.

| Strategy | What runs | Solved | Total cost USD | Mean time per run |
|---|---|---|---|---|
| cheapest | `claude-haiku-5-5` alone, no review | 21/22 | 0.0641 | 10.9 s |
| strongest | `claude-opus-5-5` alone, no review | 22/22 | 1.7105 | 11.0 s |
| by_role | roster default for coding (the strongest route), plus cross-family review | 22/22 | 2.2306 | 21.2 s |
| cheap_first | cheapest route works, a cross-family reviewer runs the tests, rejection escalates | 21/22 | 0.4639 | 20.0 s |

What this shows, and what it does not:

- No pair of strategies differs significantly. The exact sign test gives p = 1.0 for every pair
  and the Wilson intervals overlap. It is 22 tasks and one repeat.
- The benchmark does not separate the models. The cheapest model alone solved 21 of 22 at about
  1/27 of the strongest model's cost. On this task set a single cheap model is the cheapest good
  answer.
- `by_role` with this roster cost more than the strongest model alone for the same result.
  Sending coding to the strongest route by default and reviewing on top cannot save money. That is
  a finding about the roster default, and it is why `cheap_first` was added.
- `cheap_first` cost 27% of strongest-alone and 21% of `by_role`, with one task fewer solved. 85%
  of its cost was the reviewer. The reviewer never rejected anything and no escalation fired in
  any strategy, so the review and escalation path was not exercised by live data, and its value is
  unproven here. All 21 accepted `cheap_first` runs had a passing check receipt on the final files,
  and there were no false accepts.
- Neither failure was a wrong answer. Both were replies from `claude-haiku-5-5` cut off at the
  output limit: bowling under `cheap_first` and paasio under `cheapest`. Each run stopped there,
  without review or escalation, and the same model solved each task under the other strategy. So
  the cheap model solved every task on which its reply was complete, and the two misses measure
  an output limit in the harness configuration, not model quality.

The whole live run cost about 4.47 USD. The raw rows, the report and the exact commands are in
[evals/public/results/2026-12-18](../evals/public/results/2026-12-18/README.md); the harness is
described in [evals/public/README.md](../evals/public/README.md). After this run, a reply cut off at
the output limit can move to the next route (`agent.escalate_on_truncation`, on for `cheap_first`).
The recorded run predates that change and was not repeated.
