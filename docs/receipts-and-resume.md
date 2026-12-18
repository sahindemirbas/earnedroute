# Check receipts, check states, pre-check and resume

This page covers four related features:

- check receipts, which bind a passing check to the files it ran against
- check outcome states, which keep "could not run" apart from "failed"
- the pre-check, which skips a worker when the work is already done
- `earnedroute resume`, which continues a run that stopped half way

## Check receipts

A receipt is written for every check that counts toward acceptance in a workspace job:

- every command the reviewer agent runs with `run_command`
- every pre-check command (see below)

Each receipt records:

- the command
- the outcome state and the exit code (none when the command did not run)
- the reason, when the check did not pass
- a sha256 digest of the output (the output itself stays in the audit trail)
- the start and end time
- the route that ran it (the reviewer route, or none for a pre-check)
- the tree hash of the working tree the command ran against

The tree hash is a sha256 over the sorted relative paths and file contents of the folder. It skips the same folders that working copies skip (`.git`, `.venv`, `node_modules`, `__pycache__`, tool caches and so on). Empty folders do not count. Symlinks are hashed by their target text.

Receipts are stored in the `check_receipts` table. The receipts of one run form a chain: each receipt carries the hash of the one before it. Each receipt hash is authenticated with an HMAC-SHA256 under a per-installation key.

### The key file

The key is created on first use, next to the database, as `<database>.receipts-key`. With the default database that is `earnedroute.db.receipts-key`. It is written with owner-only permissions (0600). It is never printed. `*.receipts-key` is in `.gitignore`. An in-memory database uses a key that lives only as long as the process.

If the key file is lost, every existing receipt verifies as tampered, because the HMACs can no longer be checked.

### Commands

```
earnedroute receipts <run_id> [--db PATH] [--json]
earnedroute receipts <run_id> --verify [--workspace PATH] [--db PATH] [--json]
```

The first form lists the receipts. The second recomputes the chain and the HMACs. When a workspace is given, or the run has a known working copy, it also recomputes the tree hash. Each receipt is reported as:

- `valid`: the record is intact and, when a tree was checked, the tree is the one the check ran against
- `stale`: the record is intact but files changed since the check ran
- `tampered`: a stored field does not match the receipt hash, the HMAC does not match, or the chain is broken (a receipt was removed, added or reordered)

Exit codes: 0 when all receipts are valid, 3 when at least one is stale and none is tampered, 4 when at least one is tampered.

### Example

```
$ earnedroute receipts r1
Run r1: 1 check receipt(s)
    1  s0  review_command  passed  exit 0  b-small  tree 3f2a9c0d41b7  $ python3 check.py

$ earnedroute receipts r1 --verify
Run r1: verifying 1 receipt(s) against earnedroute-runs/r1/workspace
    1  valid    s0  passed  $ python3 check.py
       record intact; the tree is the one that was checked
```

After someone edits `calc.py` in the working copy, the same command reports `stale` and exits 3.

### Stale evidence in the run result

At the end of a workspace run, the last passing receipt of the last accepted subtask is compared with the final working copy. `RunResult.evidence` is `current` when they match and `stale` when they do not. When it is stale, a note is added to the run result and an `evidence_stale` event to the audit trail: the final files were not the ones that were checked. `evidence` is empty when there is no passing receipt to compare.

### Parallel runs

In a parallel run, a subtask's reviewer checks the subtask's own copy. After the merge, earnedroute runs each passing review command once more on a copy of the merged files and records a `merge_check` receipt. `--verify` counts the earlier receipt as `valid` when that re-run passed on the files now on disk. This costs command time only, no model calls. See [Checks after the merge](parallel-and-sandbox.md#checks-after-the-merge).

### Reviewer-only files

A subtask can carry files that only the reviewer gets, for example acceptance tests the worker must not see. In a job file:

```yaml
subtasks:
  - id: solve
    prompt: Implement the parser described in SPEC.md.
    done:
      - "`python3 -m pytest -q acceptance_test.py` exits 0"
    reviewer_files:
      - {path: hidden/acceptance_test.py, name: acceptance_test.py}   # read relative to the job file
      - {name: data/expected.json, content: "{}"}                     # or given inline
```

`name` is the path inside the workspace. It must be relative, must not leave the workspace and must not lie in a skipped folder such as `.git`. The rules:

- The files are written into the reviewer's throwaway copy only (the agent review, the pre-check and, in a parallel run, the merge check). They are never in the worker's copy and never merged back into the working copy or the source folder.
- If the worker created a file at the same path, the reviewer-only file replaces it in the reviewer's copy. The worker's file stays in the working copy, untouched.
- The receipt's tree hash counts each reviewer-only path as the worker's version of that path: the worker's file if there is one, and nothing if there is not. So the hash of a check run in the reviewer's copy equals the hash of the worker's tree, and `--verify` reports `valid` on the final files when they are unchanged. The receipt does not bind the content of the reviewer-only file itself; that content is fixed by the job.
- The content is part of the job, so it is stored with the run state for resume, in the same database as the receipts.

A valid receipt shows two things:

- the local record of the check was not edited, removed or reordered after it was written, by someone who did not have the key
- the files now in the workspace are byte for byte the files the check ran against (when the tree is checked)

It does not show:

- anything to a third party. The key lives on the same machine as the database. Anyone who can read the key can write new receipts that verify. This is integrity of a local record, not a signature.
- that the command tested the right thing. A receipt says `python3 check.py` exited 0 on this tree, not that `check.py` is a good test.
- that the output was what the digest suggests if the output is gone. Only the digest is stored in the receipt.
- anything about files the tree hash skips (for example a changed `.venv`).
- anything about the content of reviewer-only files. The tree hash counts the worker's version of those paths (see above).

## Check outcome states

Every check has one of four states:

- `passed`: the command ran and exited 0
- `failed`: the command ran and exited with another code
- `blocked`: policy or approval stopped it (command refused, denied, not approved)
- `not_executed`: it could not run (program missing, timeout, environment error, unreadable result)

The concrete reason is kept on the receipt and in the audit trail.

Only `passed` and `failed` are evidence about the work. Before this change a reviewer whose commands were all refused or timed out still returned a verdict, and that verdict graded the worker route in the ledger. Now, when none of the reviewer's commands ran and at least one was stopped, the verdict is set aside: the subtask's `review_status` is `blocked` or `not_executed`, the subtask is `unreviewed`, no ledger outcome is recorded, and a `review_skipped` event says why. When at least one command did run, the reviewer's verdict counts as before.

## A pass needs a receipt

A reviewer's reply is a claim. With `review.require_receipt: true` in the policy (the shipped default), an agent-mode pass is accepted only when this review left a check receipt that is `passed`, intact (not tampered) and not stale, that is, taken on the same files the worker left. When the done criteria are written as "`cmd` exits 0", the receipt must be for one of those commands (extra arguments after it are allowed); otherwise any passing command counts.

If the reviewer passes without such a receipt, it is asked once more, in a fresh throwaway copy, with a brief that names the done criteria commands. A `review_without_receipt` event with `attempt: 1` and `action: "asked again"` is written. If the second pass also has none, the subtask's `review_status` is `no_receipt`, the subtask is `unreviewed`, no ledger outcome is recorded for the worker's route (the omission is the reviewer's, not the worker's), and a second event with `attempt: 2` and `action: "unreviewed"` is written. A fail verdict is not affected: it is handled as before, and the reviewer's checks still count for it.

With `require_receipt: false` a pass with no command behind it is accepted on the reviewer's word, as in 0.2.0. A policy file without a `review` section, or a `Policy` built in code, has it off. Single-call mode is not affected: its reviewer has no tools and cannot run commands.

## Pre-check

Set `precheck: true` in the policy (default `false`). For a workspace subtask in agent mode whose done criteria are all command criteria (`` `cmd` exits 0 `` or `cmd exits 0`), earnedroute runs those commands once, on a throwaway copy of the working copy, before any worker is called.

- All pass: the subtask gets status `precheck_passed`. No worker ran, no model was called, nothing was spent and no ledger outcome is recorded. Dependents may use it like a `done` subtask.
- Any fails: the worker runs as usual.
- Any is blocked or not executed: the reason is kept on the receipt, in the `precheck` audit event and in the subtask's review notes, and the worker runs as usual. A pre-check that could not run is never counted as a pass.

Pre-check commands go through the same command policy as the reviewer's commands.

## Resume

```
earnedroute resume <run_id> [--budget USD] [--max-iterations N]
                   [--allow-config-change] [--accept-workspace-changes]
                   [--mock] [--yes | --no-approve] [--roster PATH] [--policy PATH] [--db PATH] [--json]
```

At run start earnedroute stores the job, a hash of the roster and of the policy, the iteration cap and the working copy location (`run_state` table). After every finished subtask it stores the full subtask result and the tree hash of the working copy (`subtask_state` table). The plan, once made, is stored too, so a resumed run does not plan again.

On resume:

- subtasks that finished with `done`, `unreviewed` or `precheck_passed` are reloaded from the database and not run again
- every other subtask runs, including one that was interrupted half way, which starts again from its beginning
- the run keeps its run id, a `run_resumed` event is written and `RunResult.resumed` is true
- spent money and model calls carry over. The budget is what the run had left; `--budget` adds that many dollars on top. `--max-iterations` adds that many calls to the cap.

### Interrupted and killed runs

Ctrl-C (SIGINT) stops a run like a budget stop. Subtasks that were running get status `interrupted`, the run record is written with stop reason `interrupted`, a `run_interrupted` event goes to the audit trail, and the command exits with code 130 without a traceback. In a parallel run, the subtasks still in flight stop at their next model call; any that end before that are recorded as usual.

A run whose process was killed (SIGKILL, power loss) has no final record and stays `running`. `resume` accepts it and adds a note that the earlier process did not finish cleanly.

What resume guarantees after either kind of stop:

- a subtask whose result was stored is not run again. A result is stored right after the subtask ends, before the next one starts.
- a subtask that was running restarts from its beginning: its earlier model calls are not replayed, and the money they cost stays spent.
- in a workspace job, files the interrupted subtask had already written stay in the working copy. If that changed the tree hash recorded after the last finished subtask, resume refuses unless `--accept-workspace-changes` is given. An agent subtask in a parallel run works in its own copy. When it is stopped (Ctrl-C or a budget stop) that copy is dropped with an `isolated_copy_dropped` audit event, so its half-done changes never reach the working copy. After SIGKILL the copy is left behind in the system temporary folder.

`tests/test_interrupt_resume.py` checks these points through the CLI, with SIGINT and SIGKILL, with 1 and 2 workers.

### Guards

Resume refuses, with a message and exit code 2, when:

- the run completed
- the run is unknown, or was started by an older version that stored no run state
- the roster or the policy changed since the run started. `--allow-config-change` continues with the current files and adds a note to the result.
- the working copy of a workspace run is gone
- the working copy's tree hash differs from the hash recorded after the last finished subtask. `--accept-workspace-changes` continues on the changed files and adds a note to the result.

## Limitations

- Receipts cover reviewer commands and pre-check commands. Worker commands and deterministic check functions of call-mode subtasks get no receipt.
- The tree hash reads every file in the working copy, once per check. On large trees this costs time.
- A crash between a subtask finishing and its state being saved means that subtask runs again on resume.
- Resume compares hashes, not contents: it can tell that the roster changed, not what changed.
- A run that was killed mid-way stays `running` in the database until it is resumed. Nothing tells a killed run from one that is still going: do not resume a run whose process is still alive.
