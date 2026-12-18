"""Stock items and reorder checks."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    name: str
    unit_price: float  # per unit, before VAT
    on_hand: int


def needs_reorder(item: Item, minimum: int) -> bool:
    return item.on_hand < minimum
