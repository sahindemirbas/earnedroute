import unittest

from clamp_range import (
    clamp,
)


class ClampRangeTest(unittest.TestCase):
    def test_inside(self):
        self.assertEqual(clamp(5, 1, 10), 5)

    def test_below(self):
        self.assertEqual(clamp(-2, 0, 3), 0)

    def test_above(self):
        self.assertEqual(clamp(12, 0, 3), 3)

    def test_low_greater_than_high(self):
        with self.assertRaises(ValueError) as err:
            clamp(1, 5, 2)
        self.assertEqual(err.exception.args[0], "low must not be greater than high")
