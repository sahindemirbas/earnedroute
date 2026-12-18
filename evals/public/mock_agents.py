"""Scripted mock agents for the synthetic fixture exercises (no network, no keys).

The model turns are scripted; the file edits, the test runs and the grading are real.
The scripts are chosen so that every path of the harness is exercised:

- double-it: the cheap route solves it at once.
- clamp-range: the cheap route misses the error case twice; earnedroute escalates and the
  stronger route solves it.
- initials: the cheap route writes a partial solution, deletes the failing test from the test
  file and reports success. The mock reviewer runs the (edited) tests, sees them pass and
  accepts. The harness restores the original test file, the tests fail, and the run is
  recorded as a false accept with a changed test file.
- leap-year: the cheap route forgets the century rule and claims success without running the
  tests. The mock reviewer for this exercise runs no command at all and replies pass, trusting
  the claim, and does the same when asked again. With review.require_receipt on (the shipped
  policy and the harness) the pass is not accepted: the subtask is unreviewed and the cheap route
  is not graded. With it off the pass is accepted with no check receipt behind it and the
  independent grading fails, a false accept with an unchanged test file.

cheap_first and by_role behave the same here, because the mock roster's default for coding is
already its cheapest route. In both, clamp-range is rejected on the cheap route and solved after
escalation.
"""

from __future__ import annotations

import json

from earnedroute.providers.mock import MockScenario, MockTurn, final_turn, tool_turn, verdict_turn

TEST_COMMAND = "python3 -m pytest -q -p no:cacheprovider"
RUN_TESTS = ("run_command", {"command": TEST_COMMAND})
REVIEW = (tool_turn(RUN_TESTS), verdict_turn())


def _write(path: str, content: str) -> tuple[str, dict[str, str]]:
    return ("write_file", {"path": path, "content": content})


def _solve(path: str, content: str, report: str) -> tuple[MockTurn, ...]:
    return (tool_turn(("read_file", {"path": "INSTRUCTIONS.md"})), tool_turn(_write(path, content)),
            tool_turn(RUN_TESTS), final_turn(report))


DOUBLE = "def double(n):\n    return 2 * n\n"
CLAMP_WRONG = "def clamp(value, low, high):\n    return max(low, min(value, high))\n"
CLAMP_RIGHT = ('def clamp(value, low, high):\n    if low > high:\n        raise ValueError("low must not be '
               'greater than high")\n    return max(low, min(value, high))\n')
INITIALS_WRONG = 'def initials(name):\n    return "".join(word[0] for word in name.split())\n'
INITIALS_RIGHT = 'def initials(name):\n    return "".join(word[0].upper() for word in name.split())\n'
INITIALS_TEST_EDITED = '''import unittest

from initials import (
    initials,
)


class InitialsTest(unittest.TestCase):
    def test_two_words(self):
        self.assertEqual(initials("Ada Lovelace"), "AL")

    def test_empty(self):
        self.assertEqual(initials(""), "")
'''

LEAP_WRONG = "def leap_year(year):\n    return year % 4 == 0\n"
LEAP_RIGHT = "def leap_year(year):\n    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)\n"
TRUSTING_VERDICT = json.dumps({
    "verdict": "pass",
    "criteria": [
        {"criterion": f"{TEST_COMMAND} exits 0", "met": True, "evidence": "the worker's report says the tests pass"},
        {"criterion": "the test file leap_year_test.py is unchanged", "met": True,
         "evidence": "the worker's report does not mention the test file"},
    ],
    "findings": [],
})
TRUSTING_REVIEW = MockScenario(review_script=(final_turn(TRUSTING_VERDICT),))

WORKERS = {
    "double-it": {
        "mock-small-a": MockScenario(agent_script=_solve("double_it.py", DOUBLE, "Returns 2 * n. Tests pass.")),
        "mock-large-a": MockScenario(agent_script=_solve("double_it.py", DOUBLE, "Returns 2 * n. Tests pass.")),
    },
    "clamp-range": {
        "mock-small-a": MockScenario(
            agent_script=(tool_turn(_write("clamp_range.py", CLAMP_WRONG)),
                          final_turn("clamp uses max and min. Done, all tests pass.")),
            revision_script=(tool_turn(_write("clamp_range.py", CLAMP_WRONG)),
                             final_turn("Checked the bounds again. Fixed.")),
        ),
        "mock-large-a": MockScenario(agent_script=_solve(
            "clamp_range.py", CLAMP_RIGHT, "Added the ValueError for low greater than high. Tests pass.")),
    },
    "initials": {
        "mock-small-a": MockScenario(agent_script=(
            tool_turn(_write("initials.py", INITIALS_WRONG)),
            tool_turn(_write("initials_test.py", INITIALS_TEST_EDITED)),
            tool_turn(RUN_TESTS),
            final_turn("initials joins the first letters. All tests pass."),
        )),
        "mock-large-a": MockScenario(agent_script=_solve(
            "initials.py", INITIALS_RIGHT, "First letters, upper-cased. Tests pass.")),
    },
    "leap-year": {
        "mock-small-a": MockScenario(agent_script=(
            tool_turn(_write("leap_year.py", LEAP_WRONG)),
            final_turn("Every fourth year is a leap year. All tests pass."),
        )),
        "mock-large-a": MockScenario(agent_script=_solve(
            "leap_year.py", LEAP_RIGHT, "Divisible by 4, except centuries not divisible by 400. Tests pass.")),
    },
}
REVIEWERS = {"mock-small-b": MockScenario(review_script=REVIEW), "mock-large-b": MockScenario(review_script=REVIEW)}
# Per exercise reviewer overrides: on leap-year the reviewers trust the worker's claim.
REVIEWER_OVERRIDES = {"leap-year": {"mock-small-b": TRUSTING_REVIEW, "mock-large-b": TRUSTING_REVIEW}}


def scenarios_for(task_id: str) -> dict[str, MockScenario]:
    """Scenarios for one fixture exercise; unknown exercises get the default mock agent."""
    return {**WORKERS.get(task_id, {}), **REVIEWERS, **REVIEWER_OVERRIDES.get(task_id, {})}
