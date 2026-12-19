"""The read-only dashboard: real servers on ephemeral localhost ports, mock data only."""

from __future__ import annotations

import http.client
import json
import re
import threading
from importlib import resources

import pytest

from earnedroute.approval import Policy
from earnedroute.cli import main
from earnedroute.dashboard import make_dashboard_server
from earnedroute.lessons import APPROVED, LessonStore
from earnedroute.memory import Memory
from earnedroute.proxy import Proxy, ServeConfig, make_server
from earnedroute.receipts import PASSED, ReceiptStore, key_path_for, load_or_create_key

from .test_proxy import Scripted, roster

KEY_LIKE = "sk-" + "abcdefghijklmnopqrstuvwxyz0123456789"  # shaped like a key, not a real one
SCRIPT = "<script>alert(1)</script>"
ENDPOINTS = ("summary", "runs", "ledger", "lessons")


def seed(db, run_id="job-1"):
    """A finished mock run with a subtask, audit events, a receipt and a lesson, holding hostile values."""
    with Memory(db) as memory:
        memory.start_run(run_id, "demo job", 0.5, "mock")
        memory.audit(
            run_id,
            "assigned",
            "s1",
            task_type="coding",
            route="small",
            assigned_by="ledger",
            reason=f"cheapest route {SCRIPT}",
            difficulty="hard",
            difficulty_score=4,
            difficulty_signals=["long brief"],
            probe=True,
            evidence={"good": 2},
        )
        memory.audit(
            run_id,
            "risk_assessed",
            "s1",
            risk="high",
            source="policy",
            reason="touches auth",
            review_depth="full",
            security=True,
        )
        memory.audit(run_id, "review", "s1", reviewer="large", verdict="reject", notes=f"leaked {KEY_LIKE}")
        memory.audit(run_id, "escalated", "s1", from_route="small", to_route="large", reason="rejected")
        memory.audit(
            run_id, "plan_verdict", "_plan", round=1, verifier="large", verdict="ready", parsed=True, notes="fine"
        )
        memory.audit(run_id, "merge_conflict", "s2", files=["app.py"])
        memory.record_subtask(
            run_id,
            {
                "subtask_id": "s1",
                "task_type": "coding",
                "status": "completed",
                "route": "large",
                "reviewer": "large",
                "review_status": "approved",
                "cost_usd": 0.01,
                "calls": 3,
                "output": "SECRET OUTPUT TEXT",
                "error": SCRIPT,
            },
        )
        memory.add_outcome("small", "coding", "bad", run_id, "s1", difficulty="hard")
        memory.add_outcome("large", "coding", "good", run_id, "s1", difficulty="hard")
        memory.add_feedback(run_id, "s1", "large", "coding", "hard", "good", f"note {SCRIPT}")
        memory.finish_run(run_id, "completed", 0.01, 3, "done")
        load_or_create_key(key_path_for(str(db)))
        ReceiptStore(memory).add(
            run_id,
            subtask_id="s1",
            kind="command",
            command=f"pytest {SCRIPT}",
            state=PASSED,
            exit_code=0,
            reason="",
            output="",
            started_at=1.0,
            finished_at=2.0,
            route="large",
            tree=None,
        )
        store = LessonStore.for_memory(memory)
        lesson_id, _ = store.add_candidate("coding", "Run the tests first.", source="review")
        store.set_status(lesson_id, APPROVED)
        store.add_candidate("coding", f"Pending {SCRIPT}", source="review")
    return run_id


def get(port, path, method="GET", headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    text = resp.read().decode()
    conn.close()
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, text


class Serve:
    def __init__(self, tmp_path, token=None, env=None):
        self.db = tmp_path / "serve.db"
        self.provider = Scripted()
        self.proxy = Proxy(
            roster(),
            {"mock": self.provider},
            policy=Policy(),
            config=ServeConfig(),
            db_path=self.db,
            budget_usd=1.0,
            mode="mock",
            sleep=lambda s: None,
            env=env or {},
        )
        self.httpd = make_server(self.proxy, "127.0.0.1", 0, token=token, quiet=True)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, args=(0.05,), daemon=True).start()

    def chat(self, content="Hello", headers=None):
        body = json.dumps({"model": "earnedroute/auto", "messages": [{"role": "user", "content": content}]})
        return get(
            self.port, "/v1/chat/completions", "POST", {"content-type": "application/json", **(headers or {})}, body
        )

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve(tmp_path):
    servers = []

    def factory(**kwargs):
        servers.append(Serve(tmp_path, **kwargs))
        return servers[-1]

    yield factory
    for s in servers:
        s.close()


@pytest.fixture
def dash(tmp_path):
    servers = []

    def factory(db, **kwargs):
        httpd = make_dashboard_server(str(db), "127.0.0.1", 0, quiet=True, env={}, **kwargs)
        threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True).start()
        servers.append(httpd)
        return httpd.server_address[1]

    yield factory
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def api(port, name, headers=None):
    status, _, text = get(port, "/dashboard/api/" + name, headers=headers)
    assert status == 200, text
    return json.loads(text)


def test_page_is_served_with_security_headers(serve):
    s = serve()
    status, headers, html = get(s.port, "/dashboard")
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    csp = headers["content-security-policy"]
    assert csp.startswith("default-src 'none'") and "'sha256-" in csp and "unsafe-inline" not in csp
    assert "frame-ancestors 'none'" in csp
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"
    assert not any(k.startswith("access-control-") for k in headers)
    assert "earnedroute dashboard" in html


def test_html_file_has_no_external_urls_and_no_html_injection_sinks():
    html = resources.files("earnedroute").joinpath("dashboard.html").read_text(encoding="utf-8")
    assert not re.search(r"https?://", html)
    assert "innerHTML" not in html and "insertAdjacentHTML" not in html and "document.write" not in html


def test_endpoints_on_an_empty_database(serve):
    s = serve()
    summary = api(s.port, "summary")
    assert summary["mode"] == "mock" and summary["runs"] == 1 and summary["proxy_requests"] == 0
    assert summary["budget_usd"] == 1.0 and summary["left_usd"] == 1.0
    runs = api(s.port, "runs")
    assert runs["requests"] == [] and runs["runs"][0]["job_name"] == "serve"
    assert api(s.port, "ledger") == {"rows": [], "buckets": [], "feedback": []}
    assert api(s.port, "lessons") == {"pending": [], "approved": []}
    detail = api(s.port, "run?id=" + s.proxy.run_id)
    assert detail["subtasks"] == [] and detail["receipts"]["receipts"] == []
    assert get(s.port, "/dashboard/api/run?id=nope")[0] == 404
    assert get(s.port, "/dashboard/api/nothing")[0] == 404


def test_endpoints_with_a_mock_run_requests_a_receipt_and_a_lesson(serve, tmp_path):
    s = serve()
    assert s.chat()[0] == 200
    assert s.chat()[0] == 200
    seed(s.db)
    summary = api(s.port, "summary")
    assert summary["proxy_requests"] == 2 and summary["runs"] == 2 and summary["spent_usd"] > 0
    runs = api(s.port, "runs")
    assert [r["run_id"] for r in runs["runs"]][0] == "job-1"  # newest first
    assert runs["runs"][0]["duration_s"] is not None
    request = runs["requests"][0]
    assert request["status"] == 200 and request["route"] and request["input_tokens"] == 10
    detail = api(s.port, "run?id=job-1")
    sub = detail["subtasks"][0]
    assert sub["assigned"]["difficulty"] == "hard" and sub["assigned"]["probe"] is True
    assert sub["risk"]["level"] == "high" and sub["risk"]["review_depth"] == "full"
    assert sub["escalations"] == [{"from_route": "small", "to_route": "large", "reason": "rejected"}]
    assert sub["reviews"][0]["verdict"] == "reject" and "output" not in sub
    assert detail["plan_verdicts"][0]["verdict"] == "ready"
    assert detail["merge_conflicts"] == [{"subtask_id": "s2", "files": ["app.py"]}]
    assert [e["event"] for e in detail["timeline"]][:2] == ["assigned", "risk_assessed"]
    receipts = api(s.port, "receipts?id=job-1")
    assert receipts["checked"] is True and receipts["receipts"][0]["status"] == "valid"
    ledger = api(s.port, "ledger")
    assert {(r["route"], r["good"], r["bad"]) for r in ledger["rows"]} == {("small", 0, 1), ("large", 1, 0)}
    assert ledger["buckets"] and ledger["feedback"][0]["label"] == "good"
    lessons = api(s.port, "lessons")
    assert lessons["approved"][0]["lesson"] == "Run the tests first." and len(lessons["pending"]) == 1


def test_receipts_without_key_are_not_checked(dash, tmp_path):
    db = tmp_path / "run.db"
    seed(db)
    key_path_for(str(db)).unlink()
    port = dash(db)
    receipts = api(port, "receipts?id=job-1")
    assert receipts["checked"] is False and receipts["receipts"][0]["status"] == "not checked"


def test_hostile_values_are_escaped_or_masked_everywhere(serve):
    s = serve(env={"OPENAI_API_KEY": "live-key-value-123456"})
    seed(s.db)
    with Memory(s.db) as memory:
        memory.audit("job-1", "note", "s1", detail="live-key-value-123456 used")
    bodies = [get(s.port, "/dashboard")[2]]
    bodies += [get(s.port, "/dashboard/api/" + name)[2] for name in ENDPOINTS + ("run?id=job-1", "receipts?id=job-1")]
    for body in bodies:
        assert KEY_LIKE not in body
        assert "live-key-value-123456" not in body
        assert "SECRET OUTPUT TEXT" not in body
        assert "<script>alert" not in body  # JSON escapes < as text, the HTML never holds data


def test_json_bodies_escape_angle_brackets(serve):
    s = serve()
    seed(s.db)
    text = get(s.port, "/dashboard/api/run?id=job-1")[2]
    assert "<" not in text and ">" not in text
    assert json.loads(text)["subtasks"][0]["error"] == SCRIPT  # the value survives, escaped


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_writes_to_dashboard_paths_are_refused(serve, method):
    s = serve()
    for path in ("/dashboard", "/dashboard/api/runs", "/dashboard/api/lessons"):
        status, headers, _ = get(s.port, path, method, {"content-type": "application/json"}, b"{}")
        assert status == 405, (method, path)
        assert headers["cache-control"] == "no-store"


def test_token_is_required_and_checked(serve):
    s = serve(token="tok-123456789")
    assert get(s.port, "/dashboard")[0] == 401
    assert get(s.port, "/dashboard/api/summary")[0] == 401
    assert get(s.port, "/dashboard/api/summary", headers={"authorization": "Bearer wrong-token"})[0] == 401
    assert get(s.port, "/dashboard/api/summary?token=tok-123456789")[0] == 401  # only the page takes ?token
    assert get(s.port, "/dashboard/api/summary", headers={"authorization": "Bearer tok-123456789"})[0] == 200
    status, _, html = get(s.port, "/dashboard?token=tok-123456789")
    assert status == 200 and "tok-123456789" not in html


def test_non_local_bind_needs_a_token(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("EARNEDROUTE_SERVE_TOKEN", raising=False)
    with pytest.raises(ValueError):
        make_dashboard_server(str(tmp_path / "x.db"), "0.0.0.0", 0)
    db = tmp_path / "run.db"
    seed(db)
    assert main(["dashboard", "--db", str(db), "--host", "0.0.0.0", "--port", "0"]) == 2
    assert "needs an access token" in capsys.readouterr().err


def test_wrong_host_and_cross_origin_are_refused(serve, dash, tmp_path):
    s = serve()
    assert get(s.port, "/dashboard", headers={"host": "evil.example"})[0] == 421
    assert get(s.port, "/dashboard/api/runs", headers={"host": f"attacker.test:{s.port}"})[0] == 421
    assert get(s.port, "/dashboard/api/runs", headers={"host": f"localhost:{s.port}"})[0] == 200
    origin = {"origin": "null"}
    assert get(s.port, "/dashboard/api/runs", headers=origin)[0] == 403
    assert get(s.port, "/dashboard/api/runs", headers={"origin": f"http://127.0.0.1:{s.port}"})[0] == 200
    db = tmp_path / "run.db"
    seed(db)
    port = dash(db)
    assert get(port, "/dashboard", headers={"host": "rebind.example"})[0] == 421


def test_dashboard_only_server_has_no_proxy_routes(dash, tmp_path):
    db = tmp_path / "run.db"
    seed(db)
    port = dash(db)
    assert get(port, "/dashboard")[0] == 200
    assert api(port, "summary")["mode"] == "mock" and api(port, "summary")["source"] == "database"
    assert get(port, "/v1/chat/completions", "POST", {"content-type": "application/json"}, b"{}")[0] == 404
    assert get(port, "/healthz")[0] == 404


def test_cli_refuses_a_missing_database(tmp_path, capsys):
    assert main(["dashboard", "--db", str(tmp_path / "missing.db"), "--port", "0"]) == 2
    assert "not found" in capsys.readouterr().err
    assert not (tmp_path / "missing.db").exists()
