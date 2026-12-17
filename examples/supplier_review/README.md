# Supplier document review (Food & Beverage demo)

An operations analyst at a Food & Beverage business receives supplier invoices,
delivery notes and a price list. This demo checks them, summarises what is wrong,
drafts dispute emails and puts the outbound step behind human approval.

All documents in `data/` are small synthetic files written for this demo. The
supplier names (Valfiore Dairy, Northmill Bakery Supplies), products, prices, lot
numbers and invoice numbers are invented.

## Run it

From the repository root, with the package installed:

```
python examples/supplier_review/run_demo.py --mock          # prompts before the outbound step
python examples/supplier_review/run_demo.py --mock --yes    # approve it
python examples/supplier_review/run_demo.py --mock --no-approve
```

Artifacts go to `examples/supplier_review/output/` (ignored by git): `findings.json`,
the run result as JSON, the SQLite audit log `demo.db` and, if approved, the email
drafts in `outbox/`.

## How the work is split

1. `check_docs` is a tool step: plain Python in `checks.py`. It compares invoice
   prices with the agreed price list, invoice quantities with delivery notes, looks for
   duplicate invoices and for missing lot or allergen information. No model is involved,
   so these findings are real results on the synthetic data, in mock mode too.
2. `summarise` and `draft_emails` are model steps. They are routed through the model
   roster (roster default for the task type) and reviewed by a model from a different family.
3. `queue_emails` is the outbound step. Its action type `supplier_email` is marked
   `needs_approval` in `config/policy.yaml`, so a human sees the draft and can approve,
   reject or edit it. Approval only writes a local draft file. Nothing is sent.

The synthetic data contains five anomalies: one price above the agreed list, one
quantity mismatch, one duplicate invoice, one missing lot number and one missing
allergen declaration. A test checks that exactly these are found.

## What mock mode does and does not show

With `--mock`, the summary and email text are produced by the deterministic mock
provider. They are placeholder text, not real model output, and the costs and
latencies are simulated. The findings come from `checks.py` and are not simulated.
Running without `--mock` uses whichever live providers are configured; that path has
not been tested against real APIs.
