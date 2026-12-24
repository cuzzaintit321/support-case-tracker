"""A local support case tracker backed by SQLite; no third-party packages."""
import argparse
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).parent
STATES = {'open', 'in_progress', 'waiting', 'resolved'}
PRIORITIES = {'low', 'normal', 'high', 'urgent'}
MAX_BODY_BYTES = 65536
MAX_QUERY_LEN = 200
DEFAULT_RATE_LIMIT_PER_MIN = 600
LOG = logging.getLogger('case-tracker')


def now():
    return datetime.now(UTC).isoformat(timespec='seconds')


def field(body, name, limit, required=True):
    value = body.get(name, '')
    if not isinstance(value, str):
        raise TypeError(f'{name} must contain {"1" if required else "0"}–{limit} characters')
    if '\x00' in value:
        raise ValueError(f'{name} contains invalid control characters')
    cleaned = value.strip()
    if len(cleaned) > limit or (required and not cleaned):
        raise ValueError(f'{name} must contain {"1" if required else "0"}–{limit} characters')
    return cleaned


def _reject_json_constant(token):
    raise ValueError(f'Invalid JSON constant: {token}')


def _parse_int_env(name, default):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f'Invalid integer for {name}: {raw}') from exc


class RateLimiter:
    """Thread-safe sliding-window rate limiter keyed by client address."""

    def __init__(self, max_requests=DEFAULT_RATE_LIMIT_PER_MIN, window_seconds=60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key):
        if self.max_requests <= 0:
            return True, 0
        cutoff = time.monotonic() - self.window_seconds
        current = time.monotonic()
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(bucket[0] - cutoff) + 1)
                return False, retry_after
            bucket.append(current)
            if len(self._hits) > 1024:
                stale = [ip for ip, times in self._hits.items() if not times or times[-1] <= cutoff]
                for ip in stale:
                    del self._hits[ip]
            return True, 0


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                category TEXT NOT NULL,
                priority TEXT NOT NULL CHECK(priority IN ('low','normal','high','urgent')),
                status TEXT NOT NULL CHECK(status IN ('open','in_progress','waiting','resolved')),
                resolution TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_case ON events(case_id, id);
            CREATE INDEX IF NOT EXISTS cases_updated ON cases(updated_at DESC, id DESC);
            CREATE INDEX IF NOT EXISTS cases_status ON cases(status);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA busy_timeout=5000')
            with db:
                yield db
        finally:
            db.close()

    def health(self):
        with self.connect() as db:
            db.execute('SELECT id FROM cases LIMIT 1').fetchall()
            db.execute('SELECT id FROM events LIMIT 1').fetchall()

    def list(self, query='', status='', priority=''):
        if status and status not in STATES:
            raise ValueError('Unknown status')
        if priority and priority not in PRIORITIES:
            raise ValueError('Unknown priority')
        if len(query) > MAX_QUERY_LEN:
            raise ValueError(f'Search must contain at most {MAX_QUERY_LEN} characters')
        with self.connect() as db:
            items = db.execute(
                '''SELECT * FROM cases
                WHERE (? = '' OR instr(
                    lower(title || ' ' || description || ' ' || category || ' ' || resolution),
                    lower(?)
                ) > 0)
                AND (? = '' OR status = ?) AND (? = '' OR priority = ?)
                ORDER BY updated_at DESC, id DESC LIMIT 200''',
                (query, query, status, status, priority, priority),
            ).fetchall()
            counts = {state: 0 for state in sorted(STATES)}
            for row in db.execute('SELECT status, count(*) AS n FROM cases GROUP BY status'):
                counts[row['status']] = row['n']
            return {'items': [dict(row) for row in items], 'counts': counts, 'limit': 200}

    def detail(self, case_id):
        with self.connect() as db:
            case = db.execute('SELECT * FROM cases WHERE id=?', (case_id,)).fetchone()
            if case is None:
                return None
            result = dict(case)
            result['events'] = [
                dict(row)
                for row in db.execute(
                    'SELECT id, kind, body, created_at FROM events WHERE case_id=? ORDER BY id',
                    (case_id,),
                )
            ]
            return result

    def create(self, body):
        title = field(body, 'title', 160)
        description = field(body, 'description', 8000)
        category = field(body, 'category', 80)
        priority = body.get('priority', 'normal')
        if not isinstance(priority, str) or priority not in PRIORITIES:
            raise ValueError('Unknown priority')
        timestamp = now()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            cursor = db.execute(
                '''INSERT INTO cases
                (title, description, category, priority, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'open', ?, ?)''',
                (title, description, category, priority, timestamp, timestamp),
            )
            case_id = cursor.lastrowid
            db.execute(
                "INSERT INTO events(case_id, kind, body, created_at) VALUES (?, 'created', 'Case opened', ?)",
                (case_id, timestamp),
            )
        return self.detail(case_id)

    def update(self, case_id, body):
        status = body.get('status')
        if not isinstance(status, str) or status not in STATES:
            raise ValueError('Unknown status')
        resolution = field(body, 'resolution', 8000, required=status == 'resolved')
        with self.connect() as db:
            # Acquire the write transaction before reading current status.
            db.execute('BEGIN IMMEDIATE')
            case = db.execute('SELECT status, resolution FROM cases WHERE id=?', (case_id,)).fetchone()
            if case is None:
                return None
            timestamp = now()
            db.execute(
                'UPDATE cases SET status=?, resolution=?, updated_at=? WHERE id=?',
                (status, resolution, timestamp, case_id),
            )
            if status != case['status']:
                db.execute(
                    "INSERT INTO events(case_id,kind,body,created_at) VALUES (?,'status',?,?)",
                    (case_id, f"{case['status']} → {status}", timestamp),
                )
            if resolution != case['resolution']:
                db.execute(
                    "INSERT INTO events(case_id,kind,body,created_at) VALUES (?,'resolution',?,?)",
                    (case_id, resolution or 'Resolution cleared', timestamp),
                )
        return self.detail(case_id)

    def note(self, case_id, body):
        text = field(body, 'body', 8000)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT id FROM cases WHERE id=?', (case_id,)).fetchone() is None:
                return None
            timestamp = now()
            db.execute(
                "INSERT INTO events(case_id,kind,body,created_at) VALUES (?,'note',?,?)",
                (case_id, text, timestamp),
            )
            db.execute('UPDATE cases SET updated_at=? WHERE id=?', (timestamp, case_id))
        return self.detail(case_id)

    def export(self):
        # A consistent read transaction includes cases and their events.
        with self.connect() as db:
            db.execute('BEGIN')
            cases = [dict(row) for row in db.execute('SELECT * FROM cases ORDER BY id')]
            for case in cases:
                case['events'] = [
                    dict(row)
                    for row in db.execute('SELECT * FROM events WHERE case_id=? ORDER BY id', (case['id'],))
                ]
        return {'schema_version': 1, 'exported_at': now(), 'cases': cases}


class TrackerHTTPServer(ThreadingHTTPServer):
    """Bounded threaded HTTP server with daemon worker threads and clean disconnect handling."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, request_handler_class, max_connections=64):
        self._conn_slots = threading.BoundedSemaphore(max_connections)
        super().__init__(server_address, request_handler_class)

    def process_request(self, request, client_address):
        if not self._conn_slots.acquire(timeout=2):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_slots.release()

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            LOG.debug('Client connection closed early')
            return
        LOG.exception('Unhandled server error')


def handler_for(store, rate_limiter=None):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def _allowed_hosts(self):
            port = self.server.server_port
            return {f'127.0.0.1:{port}', f'localhost:{port}', 'localhost', '127.0.0.1'}

        def trusted_host(self):
            hosts = self.headers.get_all('Host', [])
            if len(hosts) != 1 or hosts[0].lower() not in self._allowed_hosts():
                self.reply(403, {'error': 'Invalid Host'})
                return False
            return True

        def trusted_origin(self):
            fetch_sites = self.headers.get_all('Sec-Fetch-Site', [])
            if len(fetch_sites) > 1 or (fetch_sites and fetch_sites[0].strip().lower() not in {'same-origin', 'none'}):
                self.reply(403, {'error': 'Cross-origin request blocked'})
                return False
            origins = self.headers.get_all('Origin', [])
            if len(origins) > 1:
                self.reply(403, {'error': 'Untrusted Origin'})
                return False
            if origins:
                parsed = urlsplit(origins[0].strip())
                if parsed.scheme != 'http' or parsed.netloc.lower() not in self._allowed_hosts():
                    self.reply(403, {'error': 'Untrusted Origin'})
                    return False
            return True

        def reply(self, code, value, content_type='application/json; charset=utf-8', download=False, headers=None):
            data = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=()')
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
            self.send_header(
                'Content-Security-Policy',
                "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "base-uri 'none'; form-action 'self'; object-src 'none'; frame-ancestors 'none'",
            )
            if download:
                self.send_header('Content-Disposition', 'attachment; filename="support-cases.json"')
            if headers:
                for key, header_val in headers.items():
                    self.send_header(key, header_val)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                LOG.debug('Client disconnected before response completed')

        def do_GET(self):
            if not self.trusted_host():
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            try:
                assets = {
                    '/': ('index.html', 'text/html; charset=utf-8'),
                    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                    '/style.css': ('style.css', 'text/css; charset=utf-8'),
                }
                if path in assets:
                    filename, kind = assets[path]
                    self.reply(200, (ROOT / filename).read_bytes(), kind)
                elif path == '/api/cases':
                    args = parse_qs(parsed.query)
                    self.reply(
                        200,
                        store.list(
                            args.get('q', [''])[0],
                            args.get('status', [''])[0],
                            args.get('priority', [''])[0],
                        ),
                    )
                elif path == '/api/export':
                    self.reply(200, store.export(), download=True)
                elif path == '/health':
                    store.health()
                    self.reply(200, {'status': 'ready'})
                elif match := re.fullmatch(r'/api/cases/([1-9][0-9]{0,8})', path):
                    case = store.detail(int(match.group(1)))
                    self.reply(200 if case else 404, case or {'error': 'Case not found'})
                else:
                    self.reply(404, {'error': 'Not found'})
            except (ValueError, TypeError) as error:
                self.reply(400, {'error': str(error)})
            except (OSError, sqlite3.Error):
                LOG.exception('Read failed')
                self.reply(503, {'error': 'Storage unavailable'})

        def do_POST(self):
            if not self.trusted_host() or not self.trusted_origin():
                return
            if rate_limiter is not None:
                allowed, retry_after = rate_limiter.allow(self.client_address[0])
                if not allowed:
                    self.reply(429, {'error': 'Too many requests'}, headers={'Retry-After': str(retry_after)})
                    return
            self.connection.settimeout(5)
            # JSON content-type, Origin/Sec-Fetch-Site checks, and absent CORS block cross-origin writes.
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                self.reply(415, {'error': 'Use application/json'})
                return
            if 'Transfer-Encoding' in self.headers:
                self.reply(400, {'error': 'Transfer-Encoding is not supported'})
                return
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not lengths[0].strip().isdigit():
                self.reply(400, {'error': 'Valid Content-Length required'})
                return
            size = int(lengths[0].strip())
            if size == 0:
                self.reply(400, {'error': 'Request body must not be empty'})
                return
            if size > MAX_BODY_BYTES:
                self.reply(413, {'error': f'Request body must be 1–{MAX_BODY_BYTES} bytes'})
                return
            try:
                raw_body = self.rfile.read(size)
                if len(raw_body) != size:
                    self.reply(400, {'error': 'Incomplete request body'})
                    return
                body = json.loads(raw_body.decode('utf-8'), parse_constant=_reject_json_constant)
                if not isinstance(body, dict):
                    self.reply(400, {'error': 'JSON object required'})
                    return
            except (ValueError, UnicodeDecodeError, OSError):
                self.reply(400, {'error': 'Invalid JSON request'})
                return
            path = urlsplit(self.path).path
            try:
                if path == '/api/cases':
                    self.reply(201, store.create(body))
                elif match := re.fullmatch(r'/api/cases/([1-9][0-9]{0,8})/(status|notes)', path):
                    case = (
                        store.update(int(match.group(1)), body)
                        if match.group(2) == 'status'
                        else store.note(int(match.group(1)), body)
                    )
                    self.reply(200 if case else 404, case or {'error': 'Case not found'})
                else:
                    self.reply(404, {'error': 'Not found'})
            except (ValueError, TypeError) as error:
                self.reply(400, {'error': str(error)})
            except (OSError, sqlite3.Error):
                LOG.exception('Write failed')
                self.reply(503, {'error': 'Storage unavailable'})

        def log_message(self, fmt, *args):
            # Do not log search queries or customer details.
            LOG.info('HTTP response: %s', args[1] if len(args) > 1 else '')

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.environ.get('TRACKER_DB', 'data/cases.sqlite3'))
    parser.add_argument('--host', default=os.environ.get('TRACKER_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=_parse_int_env('TRACKER_PORT', 8777))
    parser.add_argument(
        '--rate-limit',
        type=int,
        default=_parse_int_env('TRACKER_RATE_LIMIT_PER_MIN', DEFAULT_RATE_LIMIT_PER_MIN),
        help='Maximum POST requests per minute per client IP (0 disables rate limiting).',
    )
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        raise SystemExit('Port must be between 0 and 65535')
    if args.rate_limit < 0:
        raise SystemExit('Rate limit must be non-negative')

    os.umask(0o077)
    log_level_name = os.environ.get('TRACKER_LOG_LEVEL', 'INFO').upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    logging.basicConfig(level=log_level, format='%(asctime)s %(levelname)s %(message)s')

    store = Store(args.db)
    limiter = RateLimiter(max_requests=args.rate_limit, window_seconds=60) if args.rate_limit > 0 else None
    server = TrackerHTTPServer((args.host, args.port), handler_for(store, rate_limiter=limiter))
    stop_event = threading.Event()

    def _request_shutdown(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f'Support Case Tracker: http://{args.host}:{server.server_port}', flush=True)
    try:
        stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


if __name__ == '__main__':
    main()
