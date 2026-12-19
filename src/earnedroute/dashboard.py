"""Read-only dashboard: one HTML page and JSON endpoints over the run database.

`earnedroute serve` answers GET /dashboard next to the proxy routes, and
`earnedroute dashboard` opens the same page over an existing database without
the proxy. Every endpoint is GET only and reads the database; nothing on the
page changes any state. See docs/dashboard.md.

Safety rules kept here:

- the same access rule as the proxy: a local bind needs no token, any other
  bind needs the token, and the dashboard and its API are covered by it
- the Host header must name the bound address (blunts DNS rebinding) and a
  request with a foreign Origin header is refused; no CORS headers are sent
- prompt, reply and output text are never served, and every string is passed
  through the known-key redaction and the key-shape masking of lessons.py
- the page inserts every value with textContent, and the Content-Security-Policy
  allows only the page's own inline script and style (by hash)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .ledger import Ledger
from .lessons import APPROVED, PENDING, LessonStore, mask_secrets
from .memory import Memory

PREFIX = "/dashboard"
API = PREFIX + "/api/"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_ROWS = 200
TIMELINE_MAX = 500
TEXT_MAX = 600
HIDDEN_KEYS = frozenset({"reply", "prompt", "output", "content", "text", "system", "brief", "messages_text"})
PATH_KEYS = frozenset({"workspace", "workspace_source", "path"})
HASH_KEYS = frozenset({"tree_hash", "prev_hash", "receipt_hash", "output_digest", "mac"})
_HASH_RE = re.compile(r"\b[0-9a-f]{40,}\b")


def known_secrets(env: Mapping[str, str] | None = None, extra: Iterable[str] = ()) -> list[str]:
    """Key values from the environment that must never appear in a response."""
    from .providers import LIVE_PROVIDER_ENV
    from .proxy import TOKEN_ENV

    env = os.environ if env is None else env
    names = set(LIVE_PROVIDER_ENV.values()) | {TOKEN_ENV}
    values = {env[n] for n in names if env.get(n)} | set(extra)
    return sorted({v for v in values if v and len(v) >= 6}, key=len, reverse=True)


class Sanitiser:
    def __init__(self, secrets: Iterable[str]) -> None:
        self.secrets = list(secrets)

    def redact(self, value: str) -> str:
        """Known key values only, for a whole response body."""
        for secret in self.secrets:
            value = value.replace(secret, "[redacted]")
        return value

    def text(self, value: str, limit: int = TEXT_MAX) -> str:
        value = self.redact(value)
        value = _HASH_RE.sub(lambda m: m.group(0)[:12], value)  # long hashes shortened, never mistaken for keys
        value = mask_secrets(value)
        return value if len(value) <= limit else value[:limit] + "..."

    def value(self, value: Any, key: str = "") -> Any:
        if isinstance(value, str):
            if key in HIDDEN_KEYS:
                return "[not shown]"
            if key in PATH_KEYS:
                return self.text(Path(value).name or value)  # folder names only, never the full path
            if key in HASH_KEYS:
                return value[:12]
            return self.text(value)
        if isinstance(value, Mapping):
            return {str(k): self.value(v, str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.value(v, key) for v in value[:MAX_ROWS]]
        if isinstance(value, float):
            return round(value, 6)
        return value


class DashboardData:
    """The queries behind the API. Each call opens its own short-lived connection."""

    def __init__(self, db_path: str, secrets: Iterable[str] = (), live: Any = None) -> None:
        self.db_path = str(db_path)
        self.clean = Sanitiser(secrets)
        self.live = live  # the running Proxy, when served by `earnedroute serve`

    def _memory(self) -> Memory:
        return Memory(self.db_path)

    def summary(self) -> dict[str, Any]:
        with self._memory() as memory:
            row = memory.conn.execute(
                "SELECT COUNT(*) AS runs, SUM(job_name != 'serve') AS jobs, COALESCE(SUM(spent_usd), 0) AS spent "
                "FROM runs"
            ).fetchone()
            requests = memory.conn.execute("SELECT COUNT(*) FROM audit_log WHERE event = 'proxy_request'").fetchone()[0]
            latest = memory.conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        out: dict[str, Any] = {
            "runs": int(row["runs"] or 0),
            "job_runs": int(row["jobs"] or 0),
            "proxy_requests": int(requests),
            "spent_all_runs_usd": float(row["spent"] or 0),
            "source": "serve" if self.live is not None else "database",
            "now": time.time(),
        }
        if self.live is not None:
            breaker = self.live.breaker
            out |= {
                "mode": self.live.mode,
                "run_id": self.live.run_id,
                "budget_usd": breaker.limit_usd,
                "spent_usd": breaker.spent_usd,
                "left_usd": max(breaker.remaining_usd, 0.0),
            }
        elif latest is not None:
            out |= {
                "mode": latest["mode"],
                "run_id": latest["run_id"],
                "budget_usd": latest["budget_usd"],
                "spent_usd": latest["spent_usd"],
                "left_usd": max(latest["budget_usd"] - latest["spent_usd"], 0.0),
            }
        else:
            out |= {"mode": None, "run_id": None, "budget_usd": None, "spent_usd": None, "left_usd": None}
        return self.clean.value(out)

    def runs(self) -> dict[str, Any]:
        with self._memory() as memory:
            runs = [
                dict(r)
                for r in memory.conn.execute(
                    "SELECT r.*, (SELECT COUNT(*) FROM subtask_results s WHERE s.run_id = r.run_id) AS subtasks "
                    "FROM runs r ORDER BY started_at DESC LIMIT ?",
                    (MAX_ROWS,),
                )
            ]
            rows = memory.conn.execute(
                "SELECT seq, run_id, ts, subtask_id, data_json FROM audit_log WHERE event = 'proxy_request' "
                "ORDER BY seq DESC LIMIT ?",
                (MAX_ROWS,),
            ).fetchall()
        now = time.time()
        for run in runs:
            if self.live is not None and run["run_id"] == self.live.run_id:
                run["spent_usd"] = self.live.breaker.spent_usd  # the runs row is written when serve stops
            end = run["finished_at"] or (now if run["status"] == "running" else None)
            run["duration_s"] = None if end is None else max(end - run["started_at"], 0.0)
        requests = []
        for r in rows:
            data = json.loads(r["data_json"])
            requests.append(
                {
                    "seq": r["seq"],
                    "run_id": r["run_id"],
                    "request_id": r["subtask_id"],
                    "ts": r["ts"],
                    **{
                        k: data.get(k)
                        for k in (
                            "endpoint",
                            "model",
                            "status",
                            "route",
                            "reason",
                            "error",
                            "cost_usd",
                            "latency_ms",
                            "input_tokens",
                            "output_tokens",
                            "escalated_from",
                            "checks",
                            "simulated",
                            "stream",
                        )
                    },
                }
            )
        return self.clean.value({"runs": runs, "requests": requests})

    def run(self, run_id: str) -> dict[str, Any] | None:
        from .orchestrator import PLAN_SUBTASK_ID

        with self._memory() as memory:
            run = memory.get_run(run_id)
            if run is None:
                return None
            subtasks = memory.get_subtasks(run_id)
            entries = memory.get_audit(run_id)
        details: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for s in subtasks:
            s.pop("output", None)  # model output is never served
            details[s["subtask_id"]] = {
                **s,
                "assigned": None,
                "risk": None,
                "reviews": [],
                "security_reviews": [],
                "escalations": [],
                "ledger": [],
                "checks": [],
                "merge_conflicts": [],
            }
            order.append(s["subtask_id"])
        plan_verdicts, conflicts, timeline, requests = [], [], [], 0
        for e in entries:
            d = e.data
            if e.event == "proxy_request":
                requests += 1
            if len(timeline) < TIMELINE_MAX:
                timeline.append({"seq": e.seq, "ts": e.ts, "event": e.event, "subtask_id": e.subtask_id, "data": d})
            if e.event == "plan_verdict":
                plan_verdicts.append({k: d.get(k) for k in ("round", "verifier", "verdict", "parsed", "notes")})
            if e.event == "merge_conflict":
                conflicts.append({"subtask_id": e.subtask_id, "files": d.get("files")})
            if not e.subtask_id or e.subtask_id == PLAN_SUBTASK_ID or e.event == "proxy_request":
                continue
            st = details.get(e.subtask_id)
            if st is None:
                st = details[e.subtask_id] = {
                    "subtask_id": e.subtask_id,
                    "status": "unfinished",
                    "assigned": None,
                    "risk": None,
                    "reviews": [],
                    "security_reviews": [],
                    "escalations": [],
                    "ledger": [],
                    "checks": [],
                    "merge_conflicts": [],
                }
                order.append(e.subtask_id)
            if e.event == "assigned":
                st["assigned"] = {
                    k: d.get(k)
                    for k in (
                        "route",
                        "task_type",
                        "assigned_by",
                        "reason",
                        "difficulty",
                        "difficulty_score",
                        "difficulty_signals",
                        "probe",
                        "evidence",
                    )
                }
            elif e.event in ("risk_assessed", "risk_raised"):
                st["risk"] = {
                    "level": d.get("risk"),
                    "source": d.get("source", e.event),
                    "reason": d.get("reason"),
                    "review_depth": d.get("review_depth", (st["risk"] or {}).get("review_depth")),
                    "security": d.get("security", (st["risk"] or {}).get("security")),
                }
            elif e.event == "review":
                st["reviews"].append({k: d.get(k) for k in ("reviewer", "verdict", "notes", "findings")})
            elif e.event == "review_skipped":
                st["reviews"].append({"reviewer": d.get("reviewer"), "verdict": "skipped", "notes": d.get("reason")})
            elif e.event == "security_review":
                st["security_reviews"].append({k: d.get(k) for k in ("reviewer", "verdict", "notes")})
            elif e.event == "escalated":
                st["escalations"].append({k: d.get(k) for k in ("from_route", "to_route", "reason")})
            elif e.event == "ledger_outcome":
                st["ledger"].append({k: d.get(k) for k in ("route", "grade", "difficulty", "probe")})
            elif e.event == "check":
                st["checks"].append({k: d.get(k) for k in ("check", "passed", "problem")})
            elif e.event == "merge_conflict":
                st["merge_conflicts"].append(d.get("files"))
        out = {
            "run": run,
            "subtasks": [details[i] for i in order],
            "plan_verdicts": plan_verdicts,
            "merge_conflicts": conflicts,
            "proxy_requests": requests,
            "timeline": timeline,
            "timeline_truncated": len(entries) > TIMELINE_MAX,
            "receipts": self._receipts(run_id),
        }
        return self.clean.value(out)

    def _receipts(self, run_id: str) -> dict[str, Any]:
        from .receipts import ReceiptStore, key_path_for

        with self._memory() as memory:
            key_path = key_path_for(self.db_path)
            store = ReceiptStore(memory, key_path)
            if key_path is not None and key_path.is_file():
                # No workspace here, so a receipt is valid or tampered; stale needs the files (CLI --verify).
                rows = store.verify(run_id, None)
                return {"checked": True, "receipts": rows}
            rows = [
                r.summary()
                | {"subtask_id": r.subtask_id, "status": "not checked", "reason": "no receipt key next to the database"}
                for r in store.for_run(run_id)
            ]
        return {"checked": False, "receipts": rows}

    def receipts(self, run_id: str) -> dict[str, Any] | None:
        with self._memory() as memory:
            if memory.get_run(run_id) is None:
                return None
        return self.clean.value({"run_id": run_id, **self._receipts(run_id)})

    def ledger(self) -> dict[str, Any]:
        with self._memory() as memory:
            rows = [
                {
                    "route": r.route,
                    "task_type": r.task_type,
                    "good": r.good,
                    "ok": r.ok,
                    "bad": r.bad,
                    "recent": list(r.recent),
                    "demoted": r.demoted,
                }
                for r in Ledger(memory).rows()
            ]
            buckets = [
                {
                    "route": r,
                    "task_type": t,
                    "difficulty": d,
                    "good": c.get("good", 0),
                    "ok": c.get("ok", 0),
                    "bad": c.get("bad", 0),
                }
                for r, t, d, c in memory.all_bucket_counts()
            ]
            feedback = [
                {
                    k: f.get(k)
                    for k in (
                        "feedback_id",
                        "run_id",
                        "subtask_id",
                        "route",
                        "task_type",
                        "difficulty",
                        "label",
                        "note",
                        "ts",
                    )
                }
                for f in memory.feedback()
            ][-MAX_ROWS:]
        return self.clean.value({"rows": rows, "buckets": buckets, "feedback": list(reversed(feedback))})

    def lessons(self) -> dict[str, Any]:
        with self._memory() as memory:
            store = LessonStore.for_memory(memory)
            out = {}
            for status in (PENDING, APPROVED):
                out[status] = [
                    {
                        "id": x.lesson_id,
                        "scope": x.scope(),
                        "task_type": x.task_type,
                        "route": x.route,
                        "lesson": x.text,
                        "source": x.source,
                        "seen": x.repeats,
                        "used": x.injected,
                        "uses": x.uses,
                        "updated_at": x.updated_at,
                    }
                    for x in store.entries(status)
                ]
        return self.clean.value(out)


# HTTP


def page_html() -> str:
    return resources.files("earnedroute").joinpath("dashboard.html").read_text(encoding="utf-8")


def _inline_hashes(html: str, tag: str) -> list[str]:
    blocks = re.findall(rf"<{tag}>(.*?)</{tag}>", html, re.DOTALL)
    return [f"'sha256-{base64.b64encode(hashlib.sha256(b.encode('utf-8')).digest()).decode()}'" for b in blocks]


def content_security_policy(html: str) -> str:
    return (
        "default-src 'none'; "
        f"script-src {' '.join(_inline_hashes(html, 'script')) or chr(39) + 'none' + chr(39)}; "
        f"style-src {' '.join(_inline_hashes(html, 'style')) or chr(39) + 'none' + chr(39)}; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cross-origin-resource-policy": "same-origin",
}


def is_dashboard_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


def allowed_hosts(bound_host: str, port: int) -> set[str]:
    names = (
        {"127.0.0.1", "localhost", "[::1]"}
        if bound_host in LOCAL_HOSTS
        else ({f"[{bound_host}]"} if ":" in bound_host else {bound_host})
    )
    return {f"{n}:{port}" for n in names} | ({n for n in names} if port == 80 else set())


def _token_ok(
    handler: BaseHTTPRequestHandler, token: str | None, query: Mapping[str, list[str]], allow_query: bool
) -> bool:
    if not token:
        return True
    auth = handler.headers.get("authorization", "")
    given = auth[7:].strip() if auth.lower().startswith("bearer ") else handler.headers.get("x-api-key", "")
    if not given and allow_query:
        given = (query.get("token") or [""])[0]
    return hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))


def _write(
    handler: BaseHTTPRequestHandler, status: int, body: bytes, content_type: str, extra: Mapping[str, str] | None = None
) -> None:
    handler.send_response(status)
    handler.send_header("content-type", content_type)
    handler.send_header("content-length", str(len(body)))
    for k, v in (SECURITY_HEADERS | dict(extra or {})).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(body)


def _json(handler: BaseHTTPRequestHandler, status: int, payload: Any, redact: Callable[[str], str]) -> None:
    text = redact(json.dumps(payload))
    # < > & as escapes: a body that is ever read as HTML by mistake still holds no markup
    body = text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").encode("utf-8")
    _write(
        handler,
        status,
        body,
        "application/json; charset=utf-8",
        {"content-security-policy": "default-src 'none'; frame-ancestors 'none'"},
    )


def handle_dashboard(
    handler: BaseHTTPRequestHandler, data: DashboardData, token: str | None, redact: Callable[[str], str] = lambda s: s
) -> None:
    """Answer one request to a /dashboard path. Only GET reaches here with a result; others get 405."""
    parts = urlsplit(handler.path)
    path, query = parts.path, parse_qs(parts.query)
    bound_host, port = handler.server.server_address[:2]
    host = handler.headers.get("host", "")
    if host not in allowed_hosts(str(bound_host), int(port)):
        handler.close_connection = True
        _json(handler, 421, {"error": "the Host header does not name this server"}, redact)
        return
    origin = handler.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != host or handler.headers.get("sec-fetch-site") == "cross-site":
        _json(handler, 403, {"error": "cross-origin requests are refused"}, redact)
        return
    if handler.command != "GET":
        handler.close_connection = True
        _json(handler, 405, {"error": "the dashboard is read-only: GET only"}, redact)
        return
    if not _token_ok(handler, token, query, allow_query=path in (PREFIX, PREFIX + "/")):
        _json(handler, 401, {"error": "missing or wrong access token"}, redact)
        return
    if path in (PREFIX, PREFIX + "/"):
        html = page_html()
        _write(
            handler,
            200,
            html.encode("utf-8"),
            "text/html; charset=utf-8",
            {"content-security-policy": content_security_policy(html)},
        )
        return
    name = path[len(API) :] if path.startswith(API) else ""
    run_id = (query.get("id") or query.get("run") or [""])[0]
    try:
        if name == "summary":
            payload: Any = data.summary()
        elif name == "runs":
            payload = data.runs()
        elif name == "ledger":
            payload = data.ledger()
        elif name == "lessons":
            payload = data.lessons()
        elif name in ("run", "receipts"):
            payload = data.run(run_id) if name == "run" else data.receipts(run_id)
            if payload is None:
                _json(handler, 404, {"error": "run not found"}, redact)
                return
        else:
            _json(handler, 404, {"error": "no such dashboard endpoint"}, redact)
            return
    except Exception as exc:  # noqa: BLE001 - never a stack trace to the browser
        sys.stderr.write(f"earnedroute dashboard: error in {name}: {type(exc).__name__}\n")
        _json(handler, 500, {"error": "the database could not be read; see the server log"}, redact)
        return
    _json(handler, 200, payload, redact)


class DashboardHandler(BaseHTTPRequestHandler):
    """The handler of `earnedroute dashboard`: the dashboard paths only, no proxy routes."""

    server_version = "earnedroute"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    data: DashboardData
    token: str | None
    quiet: bool = False

    def version_string(self) -> str:
        return "earnedroute"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - signature from the base class
        if not self.quiet:
            sys.stderr.write(self.data.clean.text(f"{self.address_string()} {format % args}", 2000) + "\n")

    def _any(self) -> None:
        path = urlsplit(self.path).path
        if is_dashboard_path(path):
            handle_dashboard(self, self.data, self.token, self.data.clean.redact)
        else:
            self.close_connection = True
            _json(self, 404, {"error": "not found; open /dashboard"}, self.data.clean.redact)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _any  # noqa: N815 - names from the base class


def make_dashboard_server(
    db_path: str,
    host: str = "127.0.0.1",
    port: int = 8788,
    *,
    token: str | None = None,
    quiet: bool = False,
    env: Mapping[str, str] | None = None,
) -> ThreadingHTTPServer:
    """Build (not start) a dashboard-only server. A non-local host needs a token."""
    if host not in LOCAL_HOSTS and not token:
        raise ValueError(f"binding to {host} needs an access token")
    data = DashboardData(db_path, known_secrets(env, [token] if token else []))
    handler = type("BoundDashboardHandler", (DashboardHandler,), {"data": data, "token": token or None, "quiet": quiet})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


# CLI: `earnedroute dashboard`


def _cmd_dashboard(args: Any) -> int:
    import signal

    from .proxy import TOKEN_ENV

    if not Path(args.db).is_file():
        print(f"error: database {args.db} not found", file=sys.stderr)
        return 2
    token = os.environ.get(TOKEN_ENV) or None
    if args.host not in LOCAL_HOSTS and not token:
        print(f"error: binding to {args.host} needs an access token: set {TOKEN_ENV}", file=sys.stderr)
        return 2
    server = make_dashboard_server(args.db, args.host, args.port, token=token, quiet=args.quiet)
    host, port = server.server_address[:2]
    shown = f"[{host}]" if ":" in str(host) else host
    print(
        f"earnedroute dashboard: http://{shown}:{port}{PREFIX}  database: {args.db}  read-only  "
        f"auth: {'token' if token else 'none (local only)'}"
    )
    sys.stdout.flush()

    def stop(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def add_parser(sub: Any, default_db: str) -> None:
    cmd = sub.add_parser("dashboard", help="read-only web dashboard over a run database (docs/dashboard.md)")
    cmd.add_argument("--db", default=default_db, help="SQLite file to show")
    cmd.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind address (default 127.0.0.1; any other address needs EARNEDROUTE_SERVE_TOKEN)",
    )
    cmd.add_argument("--port", type=int, default=8788, help="port (default 8788, 0 for any free port)")
    cmd.add_argument("--quiet", action="store_true", help="do not log one line per request to stderr")
    cmd.set_defaults(func=_cmd_dashboard)
