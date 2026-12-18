# Learned routing, probes and feedback

earnedroute can use the outcomes it has recorded to choose routes per difficulty bucket, give a
demoted route a controlled second chance, and take a human label on any finished subtask. All
of this is off in the shipped `policy.yaml`. With the defaults, routing works exactly as described
in the README: pins, then the outcome ledger, then the roster defaults.

This is count-based routing on your own outcomes. It is not a trained classifier, it uses no
embeddings and it calls no model to decide. No accuracy or savings figure is claimed for it: it
has not been measured yet. Check the audit trail of your own runs before you rely on it.

## What it does

1. **Difficulty estimate.** Before a subtask runs, a small points score puts it into `simple`,
   `medium` or `complex`. Every run records the bucket and the signals behind it in the
   `assigned` audit event (`earnedroute audit RUN_ID`), whether learned routing is on or not.
2. **Outcomes per bucket.** Every ledger outcome is also stored with the subtask's bucket. The
   existing per task type ledger and its demotion rule are unchanged.
3. **Learned choice.** With `routing.learned: true`, the deterministic selector looks at the
   evidence for the task type and bucket before it falls back to the roster default.
4. **Probes.** With `routing.probe_every: N`, a demoted route gets every Nth eligible subtask, so
   it can earn its place back through the normal demotion rule.
5. **Feedback.** `earnedroute feedback` stores a human label for the route that produced a
   subtask. Labels are kept apart from the automatic outcomes and combined at decision time.

## Switching it on

In `policy.yaml`:

```
routing:
  learned: true          # choose per difficulty bucket from recorded outcomes
  min_samples: 8         # outcomes a route needs in a bucket before they count
  min_success_bound: 0.7 # Wilson lower bound its success rate must reach
  probe_every: 5         # every 5th eligible subtask tries a demoted route; 0 = off
```

`learned` and `probe_every` are independent: you can use probes without learned choice.

## Difficulty estimate

The score is the sum of these points (see `src/earnedroute/difficulty.py`):

| Signal | Points |
| --- | --- |
| brief (prompt and context) over 600 characters, over 1500 characters | +1, +2 |
| attached documents over 1500 characters, over 6000 (root subtasks only) | +1, +2 |
| 2 or 3 done criteria, 4 or more | +1, +2 |
| 2 or more dependencies | +1 |
| agent mode (tools in a workspace) | +1 |
| task type `reasoning` or `coding` | +1 |
| words that suggest hard work, such as refactor, debug, prove, migrate, security | +1 each, at most +2 |
| words that suggest routine work, such as extract, list, classify, only if no hard word matched | -1 |

A total of 0 or 1 is `simple`, 2 or 3 is `medium`, 4 or more is `complex`. The score never goes
below 0. It is a rule of thumb: it reads the brief, not the work, so a short brief for a hard
task lands in a low bucket.

## Decision rule

For a route, task type and bucket, successes are outcomes graded `good` or `ok` plus
`just-right` labels, and failures are outcomes graded `bad` plus `too-weak` labels. The evidence
is good enough when there are at least `min_samples` of them and the lower bound of the Wilson
score interval for the success rate, one-sided 95% (z = 1.645), is at least
`min_success_bound`.

With the defaults (8 and 0.7), some examples:

| Successes / outcomes | Lower bound | Good enough |
| --- | --- | --- |
| 5 / 5 | 0.65 | no, too few outcomes and bound too low |
| 8 / 8 | 0.75 | yes |
| 9 / 10 | 0.65 | no |
| 10 / 10 | 0.79 | yes |
| 18 / 20 | 0.74 | yes |

The selector applies these steps in order for every subtask it assigns itself (subtasks
without a route in the job file, and the fallback plan):

1. A pin in `policy.yaml` wins over everything below, probes included.
2. A usable, non-demoted route that is cheaper than the roster default (by list price) and has
   good enough evidence is chosen; the cheapest such route wins.
3. If the roster default itself has at least `min_samples` outcomes but a bound below
   `min_success_bound`, the cheapest more expensive route with good enough evidence is chosen.
4. Otherwise the roster default stays. The reason then says that there was not enough evidence
   and lists the counts it saw.

Routes named in the job file are kept as they are. When the orchestrator route writes the plan,
learned routing does not override its choices; instead its roster lines include each route's
successes and outcomes per task type and bucket, so it can weigh them itself.

The reason for every choice, with the counts and bounds, is in the `assigned` audit event and in
the Assignments section of the `earnedroute run` summary. The audit event also lists the evidence
for every route in the bucket.

## Probes

A route is demoted for a task type when 3 of its last 4 outcomes there are bad, and it is then
never chosen again by itself. With `probe_every: N`, an eligible subtask counts towards a probe.
A subtask is eligible when:

- the selector assigns it (no pin, and no valid route named in the job file or by the
  orchestrator plan),
- a usable route that lists the task type in `default_for` is demoted for that task type, and
- review is on and a reviewer of another family is available for the demoted route, so a wrong
  answer is caught and escalated as usual.

Every Nth eligible subtask per task type goes to the cheapest such demoted route. The counter is
stored in the database (table `routing_counters`), so there is no randomness and runs are
repeatable. A probe is graded and recorded like any other outcome: after three bad outcomes, two good
probes turn the last four into `bad bad good good` and lift the demotion through the usual
rule. A bad probe escalates like any bad result.

Probe assignments show `by probe` in the Assignments section, are listed under
`probe assignment` in the run summary and in `probes` of the JSON result, and carry `probe=true`
in the `assigned` and `ledger_outcome` audit events.

## Feedback

```
earnedroute feedback RUN_ID SUBTASK_ID too-strong|just-right|too-weak [--note TEXT]
earnedroute feedback --list
earnedroute feedback --remove ID
```

The label is stored for the route that produced the subtask's final output, with the subtask's
task type and difficulty bucket.

- `too-weak` counts as one failure for that route in that bucket.
- `just-right` counts as one success.
- `too-strong` asks for a cheaper route next time: the next subtask in that task type and
  bucket that would go to the labelled route is sent once, as a probe, to the next cheaper usable
  route by list price, with review on. Once that route has an outcome in the bucket after the
  label, the label has no further effect and the normal rule decides.

Labels only change routing when `routing.learned` is true. They never change the recorded
outcomes or the demotion rule. Removing a label with `--remove` removes its effect. Runs made
before this feature have no bucket, so labels on them are stored but do not affect routing.

## Database changes

- `route_outcomes` gets a `difficulty` column. Older databases are migrated on open; their rows
  keep an empty bucket, still count for the per task type ledger and demotion, and count for no
  bucket.
- New table `route_feedback` holds the labels.
- New table `routing_counters` holds the probe counters.

## Limitations

- The difficulty score is a hand-written rule over the brief. It has not been tuned or checked
  against real outcomes.
- Evidence builds slowly: with the defaults a route needs 8 recorded outcomes in one task type
  and bucket before it can be chosen by evidence. Until then the roster default is used.
- Outcomes are only as good as the review that grades them. A lenient reviewer makes every
  route look good.
- Price is the list price from the roster, not measured cost.
- Probes spend real calls on a route that did badly before. Keep `probe_every` large for
  expensive work, and note that a probe that fails also pays for the escalation.
- Learned choice applies only where the selector assigns the route; the orchestrator route
  still makes its own choices, informed by the evidence lines.
- No accuracy or savings claim is made until it has been measured on real runs.
