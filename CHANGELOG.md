# Changelog

All notable changes to Support Case Tracker are documented in this file.

## [Unreleased]

### Security
- Added strict `Host`, `Origin`, and `Sec-Fetch-Site` validation blocking cross-site and untrusted-host requests (`403`).
- Added strict HTTP response security headers (`Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`, `Cross-Origin-Resource-Policy`, `Cache-Control: no-store`).
- Added bounded sliding-window rate limiting (`RateLimiter`, `TRACKER_RATE_LIMIT_PER_MIN`, `429` + `Retry-After`), `Transfer-Encoding` rejection, non-standard JSON constant rejection (`NaN`/`Infinity`), NUL-byte field rejection, and `0o077` umask for SQLite creation.
- Hardened `Dockerfile` and `compose.yaml` (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `/tmp` `tmpfs`, resource/PID limits, and `/health` `HEALTHCHECK`).

### Reliability & Quality
- Converted `TrackerHTTPServer` to bounded concurrency (`BoundedSemaphore(64)`), daemon worker threads, socket timeouts, and graceful `SIGTERM`/`SIGINT` shutdown.
- Updated `Store` to SQLite `WAL` mode, `foreign_keys=ON`, `busy_timeout=5000`, `BEGIN IMMEDIATE` atomic status updates, consistent transactional JSON exports, and `SELECT` `/health` probes.
- Improved UI accessibility (`skip-link`, ARIA live regions, `:focus-visible`, modal dialog semantics, `15s` request timeouts, stale-state notifications).
- Expanded test suite (`tests/test_tracker.py`) to 16 tests covering security headers, CSRF/Host validation, rate limiting, concurrency, SIGTERM shutdown, and smoke verification; added `ruff` and `bandit` checks to CI.
- Added `.env.example`, `.ruff.toml`, `docs/ARCHITECTURE.md`, `CHANGELOG.md`, and updated `README.md`.

## [Initial Release]
- Initial release of Support Case Tracker with SQLite persistence, timeline history, search/filter workspace, and JSON export.
