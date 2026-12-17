"""Food & Beverage supplier review demo.

Usage (no API keys needed):
    python examples/supplier_review/run_demo.py --mock            # asks before queueing emails
    python examples/supplier_review/run_demo.py --mock --yes      # approve the outbound step
    python examples/supplier_review/run_demo.py --mock --no-approve

Anomalies are found by the deterministic checks in checks.py. Models only
summarise the findings and draft the emails. The outbound step needs human
approval and only writes the drafts to a local outbox file; nothing is sent.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from checks import check_documents  # noqa: E402

from earnedroute.approval import approve_all, deny_all, load_policy, make_stdin_approver  # noqa: E402
from earnedroute.cli import format_run_summary  # noqa: E402
from earnedroute.matrix import load_matrix  # noqa: E402
from earnedroute.memory import Memory  # noqa: E402
from earnedroute.orchestrator import Orchestrator, ToolCall  # noqa: E402
from earnedroute.planner import load_job  # noqa: E402
from earnedroute.providers import MockProvider, build_provider, configured_live_providers  # noqa: E402


def make_tools(out_dir: Path, simulated: bool):
    def supplier_checks(call: ToolCall):
        tolerance = float(call.payload.get("price_tolerance_pct", 0))
        findings = check_documents(((d.name, d.content) for d in call.documents), tolerance)
        return {"findings": [f.to_dict() for f in findings], "count": len(findings)}

    def outbox_writer(call: ToolCall) -> str:
        body = str(call.payload.get("body") or next(iter(call.inputs.values()), ""))
        outbox = out_dir / str(call.payload.get("outbox", "outbox"))
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"supplier_emails_{call.run_id}.md"
        header = "DRAFT ONLY, NOT SENT.\n"
        if simulated:
            header += "Generated in mock mode: the email text is simulated and is not real model output.\n"
        path.write_text(header + "\n" + body + "\n", encoding="utf-8")
        return f"queued drafts in {outbox.name}/{path.name}"

    return {"supplier_checks": supplier_checks, "outbox_writer": outbox_writer}


def format_findings(findings: list[dict]) -> str:
    lines = [f"Deterministic findings ({len(findings)}), computed in plain Python, not simulated:"]
    for f in findings:
        lines.append(f"  {f['kind']:<22} {f['invoice']:<12} {f['sku'] or 'n/a':<10} {f['detail']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mock", action="store_true", help="use the deterministic mock provider")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--yes", action="store_true", help="approve the outbound step")
    group.add_argument("--no-approve", action="store_true", help="deny the outbound step")
    parser.add_argument("--out", default=str(HERE / "output"), help="folder for the outbox and artifacts")
    parser.add_argument("--models", default=str(ROOT / "config" / "models.yaml"))
    parser.add_argument("--policy", default=str(ROOT / "config" / "policy.yaml"))
    parser.add_argument("--run-id", help="use this run id instead of a random one")
    args = parser.parse_args(argv)

    matrix = load_matrix(args.models)
    if args.mock:
        providers = {"mock": MockProvider()}
    else:
        names = configured_live_providers() & {m.provider for m in matrix.models if m.enabled}
        if not names:
            print("error: no live provider is configured; use --mock", file=sys.stderr)
            return 2
        providers = {name: build_provider(name) for name in sorted(names)}
    if args.yes:
        approval = approve_all
    elif args.no_approve or not sys.stdin.isatty():
        approval = deny_all
    else:
        approval = make_stdin_approver()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    job = load_job(HERE / "job.yaml")
    with Memory(str(out_dir / "demo.db")) as memory:
        orch = Orchestrator(matrix, providers, memory=memory, policy=load_policy(args.policy),
                            approval=approval, tools=make_tools(out_dir, simulated=args.mock))
        result = orch.run(job, run_id=args.run_id)

    check = result.get("check_docs")
    findings = json.loads(check.output)["findings"] if check.status == "done" else []
    (out_dir / "findings.json").write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")
    (out_dir / f"run_{result.run_id}.json").write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")

    print(format_findings(findings))
    print()
    summary = format_run_summary(result, "mock" if args.mock else "live")
    print("\n".join(line for line in summary.splitlines() if not line.startswith("Audit trail:")))
    queue = result.get("queue_emails")
    print()
    if queue.status == "done":
        print(f"Outbound step approved: {queue.output}")
    else:
        print(f"Outbound step not executed (status: {queue.status}); nothing was written to the outbox.")
    db = os.path.relpath(out_dir / "demo.db")
    print(f"Audit log for this demo: earnedroute audit {result.run_id} --db {db}")
    return 0 if result.status == "completed" else 3


if __name__ == "__main__":
    raise SystemExit(main())
