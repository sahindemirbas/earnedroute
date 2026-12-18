# Parallel subtasks and the command sandbox

Two optional features, both off by default. With the shipped `policy.yaml` a job runs exactly as before: one subtask at a time, and commands run as plain processes.

## Parallel subtasks

### What it does

With `parallel.max_workers` above 1, subtasks whose dependencies have all finished run at the same time on a pool of threads, up to `max_workers` at once. Among the subtasks that are ready, the ones declared first start first. A subtask that depends on another still waits for it, and a failed, skipped or rejected dependency still skips its dependants with the same error as in a sequential run.

What is shared, and how it stays correct:

- Budget: one limit for the whole run. Before each model call the breaker checks the estimated cost against the money already spent plus the estimates of calls that other workers have in flight. When the limit is reached no new subtask starts; subtasks that had not started stay `not_run`, and subtasks that were running stop at their next model call.
- Iteration cap: one shared counter, as before.
- Ledger, run records and audit trail: one sqlite connection shared by all workers, every statement under one lock. No row is lost.
- Rate limits: each route's rate limiter hands out time slots under a lock, so parallel calls are spaced as configured.
- Approval prompts: only one prompt is shown at a time. A subtask that waits for a human answer blocks only itself; other subtasks keep running.
- Results: the result list, the stored subtask rows and the printed summary keep the declared subtask order, whatever order the subtasks finished in. Notes are also collected per subtask and reported in declared order.

### Switching it on

In `policy.yaml`:

```yaml
parallel:
  max_workers: 4
```

`max_workers` must be a whole number of 1 or more. 1 is the default and keeps the sequential loop.

### Working copies and conflicts

In a workspace job, every agent subtask in a parallel run gets its own copy of the run's working copy, taken when the subtask starts. The worker and its reviewer only see that copy. When the subtask finishes (whatever its outcome) its changes are merged back into the run's working copy. A subtask stopped part way by a budget stop or Ctrl-C is not merged: its copy is dropped, the audit trail shows `isolated_copy_dropped`, and resume runs it again from the start. Otherwise:

- Files it added, changed or deleted are applied to the run's working copy.
- If any of those files was also changed in the run's working copy since its copy was taken (by a parallel subtask that finished earlier), earnedroute does not try to merge the two. None of the later subtask's changes are applied. The subtask gets status `conflict`, an error that names the files, and a `merge_conflict` audit event. The changes of the subtask that finished first are kept.
- A subtask in `conflict` counts as not done: the run ends `partial`, and its dependants are skipped. The grade the route earned for the work itself stays in the ledger, because the conflict says nothing about the quality of the route.

The audit trail also shows `isolated_copy` when a copy is taken and `isolated_copy_merged` when it is merged. The copies live in temporary folders that are removed after the merge.

### Checks after the merge

The reviewer of a parallel subtask runs its commands in the subtask's own copy, so its check receipts carry the tree hash of that copy. Once other subtasks merge too, that tree no longer exists. After all merges, earnedroute therefore runs every review command that passed again, once, on a throwaway copy of the merged working copy. Each re-run gets its own receipt of kind `merge_check` with the tree hash of the merged files.

- `receipts --verify` reports an isolated-copy receipt as `valid` when a later `merge_check` receipt for the same subtask and command passed on the files now on disk. The reason names that receipt.
- When a re-run does not pass, the subtask keeps its status, a note is added to its review notes and a `merge_check_failed` event goes to the audit trail. The isolated-copy receipt then reports `stale`.
- The cost is the commands only: no model calls, no budget. Commands that failed or were blocked in the copy are not run again.
- Editing a file after the run still makes every receipt `stale`, as in a sequential run.

### Route assignment order

Subtasks run on several threads, but they get their routes in plan order: a subtask assigns its route only after every subtask submitted before it has. Learned routing and the probe counter therefore give the same assignments as long as the plan is the same, whatever the thread timing.

Workspace subtasks that must build on each other's files should say so with `depends_on`: a dependant only starts after its dependency has been merged, so it starts from the merged state and the two never conflict.

### Limitations

- Threads, not processes: model calls and commands wait in parallel, Python code does not run in parallel. This helps when time goes into waiting for providers or commands.
- Speed-up has only been measured on the mock provider with a simulated wait, not on live providers. `MockProvider(latency_s=0.2)` waits 0.2 seconds of wall time per call (the default is 0, no wait). `scripts/measure_parallel.py` runs 8 independent extraction subtasks (16 mock calls) with `max_workers` 1 and 4. One run gave 3.22 s with 1 worker and 0.81 s with 4. These figures are simulated latency on the mock provider. They are not a claim about live providers, where rate limits, retries and uneven latency change the picture.
- The pre-call check uses estimates. As in a sequential run, a call can cost more than its estimate, so the final spend can pass the limit by what the calls in flight at that moment cost above their estimates (at most `max_workers` calls). The overrun is reported in the run notes and the audit trail.
- Conflicts are detected per file. Two subtasks that change different files in ways that do not fit together are not detected; the reviewer and checks of later subtasks are what catch that.
- An in-place run (`--in-place`) merges into the original folder in the same way.

## Command sandbox

### What it does

With `commands.sandbox: bwrap`, every command an agent worker or the verifying reviewer runs through the `run_command` tool is started inside [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`):

- The whole file system is mounted read-only.
- The working copy (or the reviewer's throwaway copy) is the only host folder the command can write to. It also gets its own throwaway home folder and an empty private `/tmp`, both discarded afterwards.
- No network: the command gets its own network namespace with only a loopback interface (`--unshare-net`), unless `sandbox_network: true`.
- Its own PID namespace (`--unshare-pid`), so it cannot see or signal other processes, plus its own IPC and host name namespaces.
- It dies with earnedroute (`--die-with-parent`) and cannot reach the terminal (`--new-session`).

The command policy (allow and deny lists, approval, timeout, scrubbed environment) still applies first. The sandbox is an extra layer around the commands that the policy lets through.

### Switching it on

Install bubblewrap (Debian and Ubuntu: `apt install bubblewrap`, Fedora: `dnf install bubblewrap`), then in `policy.yaml`:

```yaml
commands:
  sandbox: bwrap          # off (default) or bwrap
  sandbox_network: false  # true keeps network access inside the sandbox
```

At the start of a workspace run earnedroute runs a test command in the sandbox. If `bwrap` is not on `PATH`, or it cannot create a sandbox (for example because unprivileged user namespaces are disabled), the run stops before anything is copied or called, with a message that says what to install or change. Commands are never run unsandboxed as a fallback: if the sandbox fails during a run, the command is refused and the agent sees the error.

### What it protects against

- An agent command that writes, deletes or changes files outside the working copy, by mistake or on purpose: for example `pip install --user`, editing files in your home folder, or a test suite that cleans the wrong folder.
- Commands that reach the network: downloading code, sending files elsewhere, calling services.
- Commands that look at or kill other processes on the machine.
- Processes left behind after a timeout or after earnedroute exits.

### What it does not protect against

- Reading: the command can read every file the user running earnedroute can read, including files in your home folder. Do not run earnedroute as a user that can read secrets the agents must not see.
- The kernel: this is not a virtual machine. The command runs on the host kernel, and a kernel bug can be used to escape. For untrusted code use a VM or a separate machine.
- Resource use: there is no limit on memory, CPU or disk space inside the working copy beyond the command timeout.
- The working copy itself: the command can still change or delete anything in it. With `--in-place` that is your real folder.
- Model calls: the sandbox only wraps commands. File tools are confined by earnedroute itself, and model calls go through the providers as usual.
- Other platforms: bubblewrap is Linux only. On macOS and Windows `sandbox: bwrap` fails at start.
