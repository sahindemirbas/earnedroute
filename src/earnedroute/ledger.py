"""Outcome ledger: how each route actually did on each task type.

After a subtask has been verified, the route that produced it gets one grade
for that task type:

- good: accepted on the first try
- ok:   accepted after one fix round
- bad:  rejected, failed, or escalated to a stronger route

Demotion rule: if at least DEMOTE_BAD of the last WINDOW outcomes for a route
on a task type are bad, the route is demoted for that task type only. The
orchestrator and the deterministic fallback stop choosing it there; it keeps
its other task types. A user pin in policy.yaml still wins over a demotion.
Outcomes live in the same SQLite file as runs and the audit log.
"""

from __future__ import annotations

from dataclasses import dataclass

from .memory import Memory

GOOD, OK, BAD = "good", "ok", "bad"
GRADES = (GOOD, OK, BAD)
WINDOW = 4
DEMOTE_BAD = 3


@dataclass(frozen=True)
class LedgerRow:
    route: str
    task_type: str
    good: int
    ok: int
    bad: int
    recent: tuple[str, ...]  # newest last, at most WINDOW grades
    demoted: bool

    @property
    def total(self) -> int:
        return self.good + self.ok + self.bad


def is_demoted(recent: list[str] | tuple[str, ...]) -> bool:
    """Apply the rule to grades in time order (oldest first)."""
    return sum(1 for g in list(recent)[-WINDOW:] if g == BAD) >= DEMOTE_BAD


class Ledger:
    def __init__(self, memory: Memory) -> None:
        self.memory = memory

    def record(
        self,
        route: str,
        task_type: str,
        grade: str,
        *,
        run_id: str = "",
        subtask_id: str = "",
        difficulty: str | None = None,
    ) -> bool:
        """Store one outcome. Returns True if this outcome newly demoted the route.

        difficulty is the subtask's difficulty bucket (simple, medium, complex), used by learned routing.
        """
        if grade not in GRADES:
            raise ValueError(f"grade must be one of {GRADES}")
        before = self.is_demoted(route, task_type)
        self.memory.add_outcome(route, task_type, grade, run_id, subtask_id, difficulty)
        return not before and self.is_demoted(route, task_type)

    def recent(self, route: str, task_type: str) -> list[str]:
        return self.memory.recent_outcomes(route, task_type, WINDOW)

    def is_demoted(self, route: str, task_type: str) -> bool:
        return is_demoted(self.recent(route, task_type))

    def demotions(self) -> dict[str, set[str]]:
        """Route name to the set of task types it is demoted for."""
        out: dict[str, set[str]] = {}
        for row in self.rows():
            if row.demoted:
                out.setdefault(row.route, set()).add(row.task_type)
        return out

    def rows(self) -> list[LedgerRow]:
        rows = []
        for route, task_type, counts in self.memory.outcome_counts():
            recent = tuple(self.recent(route, task_type))
            rows.append(
                LedgerRow(
                    route,
                    task_type,
                    counts.get(GOOD, 0),
                    counts.get(OK, 0),
                    counts.get(BAD, 0),
                    recent,
                    is_demoted(recent),
                )
            )
        return rows

    def reset(self, route: str | None = None, task_type: str | None = None) -> int:
        return self.memory.delete_outcomes(route, task_type)

    def summary_lines(self) -> list[str]:
        """Short plain-text summary for the orchestrator prompt."""
        lines = []
        for row in self.rows():
            flag = " DEMOTED" if row.demoted else ""
            lines.append(
                f"{row.route} on {row.task_type}: good {row.good}, ok {row.ok}, bad {row.bad}, "
                f"last {WINDOW}: {' '.join(row.recent)}{flag}"
            )
        return lines


def format_ledger(ledger: Ledger) -> str:
    rows = ledger.rows()
    if not rows:
        return "Ledger is empty: no verified outcomes recorded yet."
    header = f"{'Route':<22} {'Task type':<15} {'Good':>5} {'Ok':>4} {'Bad':>4}  {'Last ' + str(WINDOW):<20} Status"
    lines = [header, "-" * len(header)]
    for row in rows:
        lines.append(
            f"{row.route:<22} {row.task_type:<15} {row.good:>5} {row.ok:>4} {row.bad:>4}  "
            f"{' '.join(row.recent):<20} {'demoted' if row.demoted else 'active'}"
        )
    lines.append("")
    lines.append(
        f"Rule: a route is demoted for a task type when at least {DEMOTE_BAD} of its last "
        f"{WINDOW} outcomes there are bad."
    )
    return "\n".join(lines)
