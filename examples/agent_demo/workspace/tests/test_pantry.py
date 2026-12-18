from pantry.invoice import invoice_total
from pantry.stock import Item, needs_reorder

FLOUR = Item("flour 1kg", 1.20, 4)
OLIVE_OIL = Item("olive oil 1l", 8.50, 12)
ORDER = [(FLOUR, 10), (OLIVE_OIL, 2)]


def test_reorder():
    assert needs_reorder(FLOUR, 5) and not needs_reorder(OLIVE_OIL, 5)


def test_total_without_discount():
    assert invoice_total(ORDER) == 31.9


def test_total_with_ten_percent_discount():
    assert invoice_total(ORDER, discount_pct=10) == 28.71
