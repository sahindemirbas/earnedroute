import unittest

from initials import (
    initials,
)


class InitialsTest(unittest.TestCase):
    def test_two_words(self):
        self.assertEqual(initials("Ada Lovelace"), "AL")

    def test_lower_case_words(self):
        self.assertEqual(initials("grace brewster hopper"), "GBH")

    def test_empty(self):
        self.assertEqual(initials(""), "")
