import unittest

from leap_year import (
    leap_year,
)


class LeapYearTest(unittest.TestCase):
    def test_divisible_by_4(self):
        self.assertIs(leap_year(2024), True)

    def test_not_divisible_by_4(self):
        self.assertIs(leap_year(2023), False)

    def test_divisible_by_100_not_400(self):
        self.assertIs(leap_year(1900), False)

    def test_divisible_by_400(self):
        self.assertIs(leap_year(2000), True)
