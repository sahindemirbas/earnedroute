"""Deterministic supplier document checks for the Food & Beverage demo.

These checks are plain Python. They do not call a model, so the findings
they return are real results on the synthetic documents, in mock mode too.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass

DN_LINE = re.compile(r"^([A-Z]{2}-[A-Z]+-\d+)\s+(\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True)
class Finding:
    kind: str  # price_above_list, quantity_mismatch, duplicate_invoice, missing_lot, missing_allergen_info
    supplier: str
    invoice: str
    sku: str | None
    detail: str

    def to_dict(self) -> dict:
        return asdict(self)


def parse_price_list(text: str) -> dict[str, dict]:
    rows = {}
    for row in csv.DictReader(io.StringIO(text)):
        rows[row["sku"]] = {
            "price": float(row["agreed_price_eur"]),
            "supplier": row["supplier"],
            "allergen_info_required": row["allergen_info_required"].strip().lower() == "yes",
        }
    return rows


def parse_delivery_note(text: str) -> tuple[str, dict[str, float]]:
    number = ""
    quantities: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("DELIVERY NOTE "):
            number = line.removeprefix("DELIVERY NOTE ").strip()
        match = DN_LINE.match(line.strip())
        if match:
            quantities[match.group(1)] = quantities.get(match.group(1), 0.0) + float(match.group(2))
    return number, quantities


def check_documents(documents: Iterable[tuple[str, str]], price_tolerance_pct: float = 0.0) -> list[Finding]:
    """Run every check over (name, content) pairs and return findings in a stable order."""
    prices: dict[str, dict] = {}
    invoices: list[tuple[str, dict]] = []
    notes: dict[str, dict[str, float]] = {}
    for name, content in documents:
        if name.endswith("price_list.csv"):
            prices = parse_price_list(content)
        elif name.startswith("invoices/") and name.endswith(".json"):
            invoices.append((name, json.loads(content)))
        elif name.startswith("delivery_notes/"):
            number, quantities = parse_delivery_note(content)
            notes[number] = quantities

    findings: list[Finding] = []
    seen: dict[tuple[str, str], str] = {}
    for name, invoice in invoices:
        supplier, number = invoice["supplier"], invoice["invoice_number"]
        key = (supplier, number)
        if key in seen:
            findings.append(
                Finding(
                    "duplicate_invoice",
                    supplier,
                    number,
                    None,
                    f"{name} repeats invoice {number} already received as {seen[key]}",
                )
            )
            continue  # line checks run once per invoice
        seen[key] = name
        delivered = notes.get(invoice.get("delivery_note", ""))
        for line in invoice["lines"]:
            sku = line["sku"]
            agreed = prices.get(sku)
            if agreed is None:
                findings.append(Finding("not_on_price_list", supplier, number, sku, "SKU is not on the price list"))
            elif line["unit_price"] > agreed["price"] * (1 + price_tolerance_pct / 100) + 1e-9:
                extra = (line["unit_price"] - agreed["price"]) * line["quantity"]
                findings.append(
                    Finding(
                        "price_above_list",
                        supplier,
                        number,
                        sku,
                        f"invoiced {line['unit_price']:.2f} EUR, agreed {agreed['price']:.2f} EUR, "
                        f"{line['quantity']} units, {extra:.2f} EUR above list",
                    )
                )
            if delivered is None:
                findings.append(Finding("quantity_mismatch", supplier, number, sku, "no delivery note found"))
            elif abs(delivered.get(sku, 0.0) - line["quantity"]) > 1e-9:
                findings.append(
                    Finding(
                        "quantity_mismatch",
                        supplier,
                        number,
                        sku,
                        f"invoiced {line['quantity']}, delivery note shows {delivered.get(sku, 0.0):g}",
                    )
                )
            if not str(line.get("lot") or "").strip():
                findings.append(Finding("missing_lot", supplier, number, sku, "no lot number on the invoice line"))
            if agreed is not None and agreed["allergen_info_required"] and not line.get("allergens"):
                findings.append(
                    Finding(
                        "missing_allergen_info",
                        supplier,
                        number,
                        sku,
                        "allergen information is required for this SKU but missing",
                    )
                )
    return findings
