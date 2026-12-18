# Dashboard

The dashboard is one local web page that shows what earnedroute did: which route each subtask went to and why, what the reviewers said, what it cost, the ledger, check receipts, lessons and the budget. It reads the run database and changes nothing.

## Opening it

With the proxy running, open `/dashboard` on the same address:

```
earnedroute serve --mock
# then open http://127.0.0.1:8787/dashboard
```

To look at runs made with `earnedroute run` or `earnedroute agent` without starting the proxy, point the dashboard at the database:

```
earnedroute dashboard --db earnedroute.db
# then open http://127.0.0.1:8788/dashboard
```

Options of `earnedroute dashboard`: `--db` (default `earnedroute.db` or `$EARNEDROUTE_DB`), `--host` (default `127.0.0.1`), `--port` (default 8788, 0 for any free port) and `--quiet`. It refuses a database file that does not exist, so a typo does not create an empty one.

The page polls the server every 5 seconds.

To open a run directly, add its id to the address: `http://127.0.0.1:8788/dashboard#run=RUN_ID`. Clicking a run updates the address the same way, so the link can be copied.

![Dashboard on the demo database](img/dashboard.png)

A dark version follows the system setting: [dashboard-dark.png](img/dashboard-dark.png).

## Demo data

`scripts/dashboard_demo.py` builds a database with the interesting cases, all on the mock provider (no API keys, no network): a workspace job whose first route is rejected by the reviewer and escalated, with a high risk level and check receipts; a planned job that runs in parallel with a plan verification verdict; small jobs that add ledger evidence; proxy requests; a pending and an approved lesson.

```
python scripts/dashboard_demo.py demo
earnedroute dashboard --db demo/dashboard-demo.db
# then open http://127.0.0.1:8788/dashboard#run=fix-calc
```

The screenshots in `docs/img` come from this database.

## What it shows

- Header: mode (mock or live; mock mode is marked "simulated, no real model calls") and cards for budget spent, budget left, the number of runs and proxy requests. Under `serve` the budget is the server's own; under `earnedroute dashboard` it is the budget of the newest run.
- Runs: every run in the database, newest first, with status, number of subtasks, cost and duration.
- Ledger, next to the runs: good, ok and bad counts per route and task type with a small bar and the demoted state. The evidence per difficulty bucket and the feedback labels are folded under it.
- Run detail (click a run or a request): the run figures in a compact grid, then one card per subtask that reads left to right: the task type and difficulty, the route it was assigned to and why, the reviewer and its verdicts with the findings, the escalation chain of routes, and the cost. Small labels under the card show the risk level, the review depth, the checks, the probe marker, merge conflicts, ledger grades and approval, only when present. Then the plan verification verdicts, merge conflicts and check receipts as compact rows, and the audit event timeline (the first 500 events), folded by default, with each event's fields as labels.
- Proxy requests: every request the proxy recorded, newest first, with status, the model the client asked for, the route used and why, escalation, tokens and cost.
- Lessons: pending and approved lessons with how often each was seen, how often it was used and the outcomes when used.

A section with no data shows a short note instead. Wide tables scroll sideways inside their card on a narrow window.

Token counts are shown for proxy requests. Job subtasks do not record token counts.

## Receipts

A receipt is checked against the key file next to the database (`<db>.receipts-key`). It shows `valid` when the record and its HMAC are intact and `tampered` when they are not. A stale receipt can only be found with the working tree, which the dashboard does not read: use `earnedroute receipts RUN_ID --verify --workspace DIR` for that. Without the key file the receipts are listed as `not checked`.

## Read-only and local

- Every dashboard path answers GET only. POST, PUT, PATCH and DELETE get 405. There is no approve, feedback or resume button.
- The access rule is the proxy's: a local bind (127.0.0.1, localhost, ::1) needs no token, any other address needs `EARNEDROUTE_SERVE_TOKEN`, and the dashboard and its API are covered by it. Send the token as `Authorization: Bearer ...`. In a browser, open `/dashboard?token=...` once: the page moves the token into session storage, removes it from the address bar and sends it as a header from then on. The API endpoints do not accept the token in the address.
- The Host header must name the address the server is bound to, so a page on another site cannot reach the dashboard through DNS rebinding. Requests with a foreign Origin header are refused, and no CORS headers are sent.

## Privacy and safety

- Prompt and reply text are not stored by the proxy and are not shown. Subtask output and other long text fields are left out of every response.
- Values of known key variables (provider keys, the server token) are replaced with `[redacted]`, and strings shaped like keys are masked, as in the lessons store. Long hashes are shortened, and workspace paths are reduced to the folder name.
- Audit data and lesson text can come from model output. The page inserts every value as plain text (`textContent`), never as HTML. The JSON responses also escape `<`, `>` and `&`.
- Responses carry `Content-Security-Policy` (`default-src 'none'`, with only the page's own inline script and style allowed by hash, and requests only to the same server), `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`.
- The page is one HTML file shipped in the package. It makes no requests to other servers: no fonts, scripts or analytics.

## API

All GET, all JSON:

| Path | Returns |
| --- | --- |
| `/dashboard/api/summary` | mode, budget, spent, left, counts |
| `/dashboard/api/runs` | runs and proxy requests, newest first (up to 200 each) |
| `/dashboard/api/run?id=RUN_ID` | subtasks with routing reasons, plan verdicts, merge conflicts, receipts, audit timeline |
| `/dashboard/api/receipts?id=RUN_ID` | receipts of one run with their state |
| `/dashboard/api/ledger` | ledger rows, bucket evidence, feedback labels |
| `/dashboard/api/lessons` | pending and approved lessons |

## Limitations

- The page polls every 5 seconds. There is no live push.
- One process serves the page. Each request opens its own short connection to the database, which is fine for one person looking at it, not for many.
- There are no history charts beyond what the database holds. The ledger bars show counts, not trends over time.
- Lists are capped at 200 rows and the timeline at 500 events.
- Stale receipts are not detected without the working tree (see above).
