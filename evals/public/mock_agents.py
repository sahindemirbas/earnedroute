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
"""

from __future__ import annotations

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
}
REVIEWERS = {"mock-small-b": MockScenario(review_script=REVIEW), "mock-large-b": MockScenario(review_script=REVIEW)}


def scenarios_for(task_id: str) -> dict[str, MockScenario]:
    """Scenarios for one fixture exercise; unknown exercises get the default mock agent."""
    return {**WORKERS.get(task_id, {}), **REVIEWERS}
