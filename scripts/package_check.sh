#!/usr/bin/env bash
# Packaging check: build the sdist and wheel, install the wheel into a clean
# virtual environment and run the CLI from it, outside the source tree, so that
# missing package data shows up. Nothing is uploaded anywhere.
#
# Needs the `build` package for the Python given in $PYTHON (default: python).
set -euo pipefail
unset PYTHONPATH  # the check must use only what the wheel installs

PYTHON="${PYTHON:-python}"
PORT="${PORT:-18787}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
SERVER=""
cleanup() {
    if [ -n "$SERVER" ]; then kill "$SERVER" 2>/dev/null || true; fi
    rm -rf "$WORK"
}
trap cleanup EXIT

"$PYTHON" -m build --sdist --wheel --outdir "$WORK/dist" "$ROOT"
ls "$WORK/dist"
"$PYTHON" -m venv "$WORK/venv"
"$WORK/venv/bin/python" -m pip install --quiet "$WORK"/dist/*.whl
BIN="$WORK/venv/bin/earnedroute"
cd "$WORK"

"$BIN" --help
"$BIN" smoke --mock
"$BIN" init --dir proj --mock-only
(cd proj && "$BIN" run job.yaml --mock --yes --db "$WORK/run.db")

"$BIN" serve --mock --port "$PORT" --db "$WORK/serve.db" --quiet > "$WORK/serve.log" &
SERVER=$!
for _ in $(seq 50); do
    curl -sf "http://127.0.0.1:$PORT/healthz" > /dev/null && break
    sleep 0.2
done
curl -sf "http://127.0.0.1:$PORT/v1/chat/completions" -H "content-type: application/json" \
    -d '{"model": "earnedroute/auto", "messages": [{"role": "user", "content": "Say OK"}]}' \
    | "$WORK/venv/bin/python" -c 'import json, sys; r = json.load(sys.stdin); assert r["choices"][0]["message"]["content"]; print("serve ok, route:", r["model"])'
# the dashboard page ships in the wheel and its API answers
curl -sf "http://127.0.0.1:$PORT/dashboard" | grep -q "earnedroute dashboard"
curl -sf "http://127.0.0.1:$PORT/dashboard/api/runs" \
    | "$WORK/venv/bin/python" -c 'import json, sys; r = json.load(sys.stdin); assert r["requests"]; print("dashboard ok")'
kill "$SERVER"
wait "$SERVER" || true
SERVER=""
cat "$WORK/serve.log"
echo "package check passed"
