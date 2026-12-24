# Support Case Tracker Architecture

Support Case Tracker is a zero-dependency Python standard-library web application and SQLite workspace designed for local single-operator incident tracking.

## Overview

```mermaid
flowchart LR
    Operator["Local Browser (127.0.0.1:8777 / SSH Tunnel)"] -->|"Host + Origin + Rate Limit"| Server["TrackerHTTPServer (server.py)"]
    Server -->|"Static Assets (/, /app.js, /style.css)"| UI["Accessible Vanilla JS UI"]
    Server -->|"Parameterized SQL (BEGIN IMMEDIATE)"| SQLite[("SQLite WAL (/data/cases.sqlite3)")]
```

## Components

1. **HTTP Server (`server.py` — `TrackerHTTPServer`, `handler_for`)**
   - Uses `ThreadingHTTPServer` with `daemon_threads = True` and a `BoundedSemaphore(64)` slot gate so slow or abusive local clients cannot exhaust threads.
   - Serves only three explicit static assets (`/`, `/app.js`, `/style.css`), JSON API routes (`/health`, `/api/cases`, `/api/cases/{id}`, `/api/cases/{id}/status`, `/api/cases/{id}/notes`, `/api/export`), and rejects all arbitrary file paths with `404`.
   - Enforces single `Host` allowlisting (`localhost` / `127.0.0.1`), `Origin` and `Sec-Fetch-Site` cross-origin blocking on writes, per-IP sliding-window rate limiting (`RateLimiter`), `64 KiB` JSON body caps, and strict security response headers.
   - Handles `SIGTERM` and `SIGINT` cleanly via `threading.Event` and `server.shutdown()`.

2. **SQLite Persistence (`Store`)**
   - Runs in `WAL` mode with `PRAGMA foreign_keys=ON` and `PRAGMA busy_timeout=5000`.
   - Tables `cases` and `events` enforce allowed `priority` and `status` values via SQL `CHECK` constraints and cascade deletions.
   - Updates acquire `BEGIN IMMEDIATE` before reading and recording transition history; JSON exports execute inside a read transaction so cases and events match a consistent snapshot.

3. **Frontend (`index.html`, `app.js`, `style.css`)**
   - Uses pure DOM element creation and `textContent` (zero `innerHTML` sinks) compliant with `script-src 'self'; style-src 'self'`.
   - Protects against stale async list/detail race conditions using monotonic request counters and `AbortController` timeouts.
