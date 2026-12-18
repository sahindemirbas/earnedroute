"""Invoice totals: line totals, a percentage discount, then VAT."""

from __future__ import annotations

from pantry.stock import Item

VAT_RATE = 0.10


def line_total(item: Item, quantity: int) -> float:
    return round(item.unit_price * quantity, 2)


def invoice_total(lines: list[tuple[Item, int]], discount_pct: float = 0.0) -> float:
    """Total with VAT. discount_pct is a percentage, for example 10 for 10 percent."""
    subtotal = sum(line_total(item, quantity) for item, quantity in lines)
    discounted = subtotal - subtotal * discount_pct
    return round(discounted * (1 + VAT_RATE), 2)
