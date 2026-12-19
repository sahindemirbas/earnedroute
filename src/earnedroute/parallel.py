"""Run independent subtasks of one job at the same time (policy `parallel: {max_workers: N}`).

The orchestrator calls run_parallel() instead of its one-after-another loop
when max_workers is above 1. A subtask starts as soon as every subtask it
depends on has finished (whatever the outcome; Orchestrator._run_subtask still
skips it when a dependency did not succeed), at most max_workers at a time, in
declared order among the ready ones.

Agent subtasks of a workspace job never share a folder: each one works in its
own copy of the run's working copy as it was when the subtask started. When it
finishes, its changes are merged back. If a file it changed was also changed
in the run's working copy since its copy was taken (by a subtask that finished
first), nothing of the later subtask is merged: it is marked `conflict` with an
error naming the files and a `merge_conflict` audit event. See
docs/parallel-and-sandbox.md.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .budget import BudgetExceeded, IterationLimitReached
from .providers.base import ToolCall
from .workcopy import copy_tree, diff_snapshots, tracked_snapshot

if TYPE_CHECKING:  # pragma: no cover
    from .orchestrator import Orchestrator, SubtaskResult
    from .planner import Job, Subtask

CONFLICT_STATUS = "conflict"
STOP_EXCEPTIONS = (BudgetExceeded, IterationLimitReached)


@dataclass
class IsolatedCopy:
    """The folder one parallel agent subtask works in. Only `path` is read by the agent code."""

    path: Path
    base: dict[str, str]  # tracked snapshot of the run's working copy when this copy was taken
    in_place: bool = False


class _Overrides(threading.local):
    work: IsolatedCopy | None = None


_local = _Overrides()


def current_override() -> IsolatedCopy | None:
    """The isolated copy of the subtask running on this thread, if any."""
    return _local.work


def _merge(run_root: Path, iso: IsolatedCopy) -> list[str]:
    """Copy the subtask's changes into the run's working copy. Returns the conflicting files (then merges none)."""
    mine = diff_snapshots(iso.base, tracked_snapshot(iso.path))
    theirs = diff_snapshots(iso.base, tracked_snapshot(run_root))
    clash = sorted(set(mine.all) & set(theirs.all))
    if clash:
        return clash
    for rel in mine.all:
        target = run_root / rel
        if rel in mine.deleted:
            if target.is_symlink() or target.is_file():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.exists():
            target.unlink()
        source = iso.path / rel
        if source.is_symlink():
            target.symlink_to(source.readlink())
        else:
            shutil.copy2(source, target)
    return []


def run_parallel(
    orch: Orchestrator,
    run_id: str,
    job: Job,
    plan: list[Subtask],
    results: dict[str, SubtaskResult],
    breaker: Any,
    demoted: list[str],
    notes: list[str],
    max_workers: int,
    plan_source: str = "declared",
) -> None:
    """Run the plan on up to max_workers threads. Raises the first budget or iteration stop after the
    subtasks already started have finished; subtasks not yet started stay not_run."""
    work = orch._work
    merge_lock = threading.Lock()
    sub_notes: dict[str, list[str]] = {s.id: [] for s in plan}
    sub_demoted: dict[str, list[str]] = {s.id: [] for s in plan}
    agent_ids = {s.id for s in plan if work is not None and s.tool is None and s.effective_mode(True) == "agent"}
    event_lock = threading.Lock()
    on_event = orch.on_event
    if on_event is not None:

        def locked_event(kind: str, data: dict[str, Any], _fn: Callable[..., None] = on_event) -> None:
            with event_lock:
                _fn(kind, data)

        orch.on_event = locked_event

    def isolate(subtask: Subtask) -> IsolatedCopy | None:
        """Take the subtask's copy when it is scheduled, so copies of subtasks started together predate any merge."""
        if subtask.id not in agent_ids or work is None:
            return None
        tmp = Path(tempfile.mkdtemp(prefix="earnedroute-parallel-"))
        with merge_lock:
            base = tracked_snapshot(work.path)
            return IsolatedCopy(copy_tree(work.path, tmp / "workspace"), base)

    # Route assignment (learned routing, the probe counter) happens in submission order, so a run gives the
    # same assignments whatever the thread timing. A subtask that ends without assigning releases its turn.
    submitted: list[str] = []
    assigned: set[str] = set()
    turn = threading.Condition()
    plain_assign = orch._assign

    def release_turn(sid: str) -> None:
        with turn:
            assigned.add(sid)
            turn.notify_all()

    def ordered_assign(run_id_: str, subtask: Subtask, *args: Any, **kwargs: Any) -> Any:
        with turn:
            if subtask.id in submitted:
                before = submitted[: submitted.index(subtask.id)]
                turn.wait_for(lambda: all(s in assigned for s in before))
            try:
                return plain_assign(run_id_, subtask, *args, **kwargs)
            finally:
                assigned.add(subtask.id)
                turn.notify_all()

    orch._assign = ordered_assign  # type: ignore[method-assign]

    def task(subtask: Subtask, iso: IsolatedCopy | None) -> None:
        try:
            run_task(subtask, iso)
        finally:
            release_turn(subtask.id)

    def run_task(subtask: Subtask, iso: IsolatedCopy | None) -> None:
        res = results[subtask.id]
        if iso is None or work is None:
            orch._run_subtask(run_id, job, subtask, results, breaker, sub_demoted[subtask.id], sub_notes[subtask.id])
            return
        try:
            orch._audit(run_id, "isolated_copy", subtask.id, path=str(iso.path))
            _local.work = iso
            try:
                orch._run_subtask(
                    run_id, job, subtask, results, breaker, sub_demoted[subtask.id], sub_notes[subtask.id]
                )
            except BaseException:
                # A stop (budget, interrupt) mid-subtask: its half-done files are dropped with the copy, so the
                # run's working copy stays as the last finished subtask left it and resume can restart it.
                _local.work = None
                orch._audit(run_id, "isolated_copy_dropped", subtask.id, reason="the subtask did not finish")
                raise
            else:
                _local.work = None
                with merge_lock:
                    clash = _merge(work.path, iso)
                if clash:
                    res.status = CONFLICT_STATUS
                    res.error = (
                        f"merge conflict: {', '.join(clash)} also changed by a parallel subtask that "
                        "finished first; this subtask's changes were not merged"
                    )
                    orch._audit(run_id, "merge_conflict", subtask.id, files=clash)
                else:
                    merged.add(subtask.id)
                    orch._audit(run_id, "isolated_copy_merged", subtask.id)
        finally:
            shutil.rmtree(iso.path.parent, ignore_errors=True)

    breaker.reserve_in_flight = True
    merged: set[str] = set()
    finished: set[str] = set()
    started: set[str] = set()
    running: dict[Future[None], str] = {}
    stop: BaseException | None = None
    interrupted = False
    try:
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="earnedroute-subtask") as pool:
            try:
                while True:
                    skipped = False
                    if stop is None and not breaker.tripped:
                        for subtask in plan:
                            if len(running) >= max_workers:
                                break
                            if subtask.id in started or not all(d in finished for d in subtask.depends_on):
                                continue
                            started.add(subtask.id)
                            # Same hook as the sequential loop: a subtask reloaded on resume, or one whose
                            # pre-check already passes, needs no worker. The pre-check runs commands in the
                            # run's working copy, so no merge may happen while it runs.
                            with merge_lock:
                                skip = orch._before_subtask(run_id, plan, plan_source, subtask, results)
                            if skip:
                                finished.add(subtask.id)
                                skipped = True
                                continue
                            with turn:
                                submitted.append(subtask.id)
                            running[pool.submit(task, subtask, isolate(subtask))] = subtask.id
                    if not running:
                        if skipped:
                            continue  # a skipped subtask may have unblocked its dependants
                        break
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in sorted(done, key=lambda f: [s.id for s in plan].index(running[f])):
                        sid = running.pop(future)
                        exc = future.exception()
                        if exc is None:
                            finished.add(sid)
                            orch._finish_subtask(run_id, results[sid])
                        else:  # a budget or iteration stop (STOP_EXCEPTIONS) or a bug: start nothing new
                            stop = stop or exc
            except KeyboardInterrupt:
                # The pool waits for running subtasks on exit: make each stop at its next model call.
                breaker.tripped = breaker.tripped or "the run was interrupted"
                interrupted = True
        if interrupted:  # record subtasks that ended while the pool shut down, then stop the run
            order = [s.id for s in plan]
            for future, sid in sorted(running.items(), key=lambda item: order.index(item[1])):
                if future.exception() is None:
                    finished.add(sid)
                    orch._finish_subtask(run_id, results[sid])
            raise KeyboardInterrupt
    finally:
        orch.on_event = on_event
        del orch._assign  # back to the class method
        for subtask in plan:  # notes and demotions in declared order, so output is deterministic
            for note in sub_notes[subtask.id]:
                notes.append(note)
            demoted.extend(sub_demoted[subtask.id])
            if subtask.id in finished and results[subtask.id].status in ("truncated", "step_limit"):
                notes.append(f"subtask {subtask.id}: {results[subtask.id].error}")
    if stop is not None:
        raise stop
    if work is not None:
        _merge_checks(orch, run_id, plan, results, work.path, merged)


def _merge_checks(
    orch: Orchestrator,
    run_id: str,
    plan: list[Subtask],
    results: dict[str, SubtaskResult],
    root: Path,
    merged: set[str],
) -> None:
    """Re-run, on the merged working copy, the commands that passed for subtasks reviewed in an isolated copy.

    Their receipts hash the isolated copy, which is never the final tree once other subtasks merge too. The
    merge checks are receipts of kind merge_check against the merged files (docs/parallel-and-sandbox.md).
    """
    from .receipts import PASSED, PendingCheck, path_digests, record_commands
    from .tools import build_toolset
    from .workcopy import throwaway_copy

    by_id = {s.id: s for s in plan}
    todo: list[tuple[str, str]] = []
    for subtask in plan:
        if subtask.id not in merged or results[subtask.id].status not in ("done", "unreviewed"):
            continue
        for receipt in orch.receipt_store.for_run(run_id, subtask.id):
            key = (subtask.id, receipt.command)
            if receipt.state == PASSED and receipt.kind == "review_command" and key not in todo:
                todo.append(key)
    for sid, command in todo:
        pending: list[PendingCheck] = []
        files = by_id[sid].reviewer_files  # the subtask's reviewer-only files take part in the re-run as well
        replace = path_digests(root, files) if files else None
        with throwaway_copy(root, overlay=files) as copy:
            toolset = record_commands(
                build_toolset(copy, commands=orch.gate.policy.commands, gate=orch.gate, subtask_id=sid, read_only=True),
                copy,
                pending,
                replace=replace,
            )
            toolset.execute(ToolCall(f"merge-check-{sid}", "run_command", {"command": command}))
        for receipt in orch._store_checks(run_id, sid, "merge_check", None, pending):
            if receipt.state != PASSED:
                orch._audit(run_id, "merge_check_failed", sid, command=command, state=receipt.state)
                results[sid].review_notes = (
                    (results[sid].review_notes or "") + f" After the merge, `{command}` "
                    f"was {receipt.state} on the combined files."
                ).strip()
