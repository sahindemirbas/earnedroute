# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Hidden acceptance tests mode for the public benchmark (`run_public.py --hidden-tests`), built on
  a new subtask field for reviewer-only files. A first live run is recorded in
  `evals/public/results/2026-12-18-hidden/`, and a three-repeat run that extends it in
  `evals/public/results/2026-12-19-hidden-3x/` (cheap_first 65/66, strongest 66/66, cheapest 31/66).

- Subscription providers without API keys: `openai-codex` (ChatGPT login of the Codex CLI;
  needs a plan that includes Codex), `anthropic-oauth` (Claude Code login) and `antigravity`
  (Google's `agy` CLI), with native or emulated tool calls. A missing or expired sign-in skips the
  routes with the command to run. New `billing: subscription` route field, `init --subscription`,
  and `evals/roster_subscription.yaml` (11 routes, cross-family reviewer fallback).

### Changed

- The README leads with the three-repeat hidden-tests result; the visible-tests run moved to
  `docs/benchmark-visible.md`.

- The code base is formatted with `ruff format`, CI checks the formatting, and the dev extra pins
  ruff to 0.17 so the check does not move with new ruff style releases. No behaviour change.

- `orchestrator.py` is split into assignment, escalation, review and run type modules, with no
  behaviour change. Old import paths still work.

- In agent mode a reviewer pass is accepted only with a valid passing check receipt on the
  reviewed files (`review.require_receipt`, on in the shipped policy). A reviewer that passes
  without one is asked once more to run the checks; if it still has none, the subtask is
  recorded as unreviewed and the worker's route is not graded for the reviewer's omission.

## [0.2.0] - 2026-12-18

First public release.

### Added

- Role roster, outcome ledger and orchestrator assignment in place of the static score matrix.
- Agent mode: confined workspace tools, native tool calling in all providers, an agent loop,
  workspace jobs with a verifying reviewer agent, and a keyless agent demo.
- Smoke and hard eval suites with partial scores and per task type tables.
- Public benchmark harness on pinned Aider polyglot Python exercises, with independent grading,
  a paired report and the `cheap_first` strategy. The first live run is recorded in
  `evals/public/results/2026-12-18/`.
- Learned routing (off by default), with difficulty buckets and probes for demoted routes.
- `earnedroute serve`, a local OpenAI-compatible proxy.
- Plan verifier, risk-triggered review depth, effort per role and a security reviewer.
- Lessons from review rejections, added to later briefs after operator approval.
- Check receipts bound to the working tree, explicit check states and a guarded `resume`.
- Parallel subtasks in isolated working copies and an optional bubblewrap sandbox.
- Read-only web dashboard for runs, routing reasons, ledger, receipts and lessons.
- Vertex AI base URL support for Gemini routes.

### Fixed

- Replies cut off at the output limit are detected, retried once with a larger limit, never
  reviewed or graded, and counted as errors in reports.
- Python 3.10 import of the packaged defaults.
- Eval tasks that failed every model for reasons unrelated to quality.

## [0.1.0] - 2026-12-17

### Added

- Core library, provider adapters, CLI and tests.
- Model-based planner for goal-only jobs.
- Food & Beverage supplier review demo.
- Evaluation harness with twelve fixed tasks.
- CI workflow with a README output check.

[Unreleased]: https://github.com/sahindemirbas/earnedroute/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/sahindemirbas/earnedroute/releases/tag/v0.2.0
[0.1.0]: https://github.com/sahindemirbas/earnedroute/commit/9ac79d0
