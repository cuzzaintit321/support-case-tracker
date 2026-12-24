from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest

import server
import smoke_test


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'cases.sqlite3'
        self.store = server.Store(self.path)
        self.http = server.TrackerHTTPServer(('127.0.0.1', 0), server.handler_for(self.store))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.port = self.http.server_port
        self.base = f'http://127.0.0.1:{self.port}'

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.tmp.cleanup()

    def request(self, path, payload=None, raw=None, kind='application/json', headers=None, method=None):
        if method is None:
            method = 'POST' if (payload is not None or raw is not None) else 'GET'
        body = json.dumps(payload).encode('utf-8') if payload is not None else raw
        req_headers = {}
        if body is not None:
            req_headers['Content-Type'] = kind
        if headers:
            req_headers.update(headers)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            response = conn.getresponse()
            raw_resp = response.read()
            resp_headers = {k.lower(): v for k, v in response.getheaders()}
            parsed = (
                json.loads(raw_resp.decode('utf-8'))
                if 'application/json' in resp_headers.get('content-type', '')
                else raw_resp
            )
            return response.status, parsed, resp_headers
        finally:
            conn.close()

    def raw_http(self, raw_request):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        conn.connect()
        try:
            conn.sock.sendall(raw_request.encode('ascii'))
            chunks = []
            while chunk := conn.sock.recv(4096):
                chunks.append(chunk)
            return b''.join(chunks).decode('utf-8', errors='replace')
        finally:
            conn.close()

    def create(self, **extra):
        case = {
            'title': 'DNS lookup failure',
            'description': 'IP works; hostname does not.',
            'category': 'Networking',
            'priority': 'high',
        }
        case.update(extra)
        code, item, _ = self.request('/api/cases', case)
        self.assertEqual(code, 201)
        return item

    def test_create_note_resolve_and_history(self):
        case = self.create()
        path = f"/api/cases/{case['id']}"
        self.assertEqual(self.request(path + '/notes', {'body': 'Compared DNS server settings.'})[0], 200)
        self.assertEqual(self.request(path + '/status', {'status': 'in_progress'})[0], 200)
        code, item, _ = self.request(
            path + '/status',
            {'status': 'resolved', 'resolution': 'Corrected DNS setting and verified lookup.'},
        )
        self.assertEqual(code, 200)
        self.assertEqual(item['status'], 'resolved')
        self.assertEqual([e['kind'] for e in item['events']], ['created', 'note', 'status', 'status', 'resolution'])

    def test_resolution_required_and_invalid_state_unchanged(self):
        case = self.create()
        path = f"/api/cases/{case['id']}/status"
        self.assertEqual(self.request(path, {'status': 'resolved', 'resolution': '  '})[0], 400)
        self.assertEqual(self.request(path, {'status': 'deleted'})[0], 400)
        self.assertEqual(self.store.detail(case['id'])['status'], 'open')

    def test_search_filters_and_global_counts(self):
        self.create()
        self.create(title='Slow boot', category='Linux', priority='low')
        code, result, _ = self.request('/api/cases?q=DNS&priority=high&status=open')
        self.assertEqual(code, 200)
        self.assertEqual(len(result['items']), 1)
        self.assertEqual(result['counts']['open'], 2)
        self.assertEqual(self.request('/api/cases?status=broken')[0], 400)
        self.assertEqual(self.request('/api/cases?priority=critical')[0], 400)
        self.assertEqual(self.request('/api/cases?q=' + ('a' * 201))[0], 400)

    def test_search_is_literal_and_sql_is_parameterized(self):
        self.create(title="Literal % quote ' and <script>text</script>")
        self.assertEqual(len(self.request('/api/cases?q=%25')[1]['items']), 1)
        self.assertEqual(len(self.request('/api/cases?q=%27%20OR%201%3D1--')[1]['items']), 0)
        self.assertEqual(len(self.store.list()['items']), 1)

    def test_persistence_and_export_include_notes(self):
        case = self.create()
        self.store.note(case['id'], {'body': 'Verified settings'})
        reopened = server.Store(self.path)
        self.assertEqual(reopened.detail(case['id'])['title'], case['title'])
        code, exported, headers = self.request('/api/export')
        self.assertEqual(code, 200)
        self.assertEqual(exported['schema_version'], 1)
        self.assertEqual(exported['cases'][0]['events'][-1]['body'], 'Verified settings')
        self.assertEqual(headers.get('content-disposition'), 'attachment; filename="support-cases.json"')

    def test_input_limits_content_type_and_json(self):
        self.assertEqual(self.request('/api/cases', raw=b'{')[0], 400)
        self.assertEqual(self.request('/api/cases', raw=b'')[0], 400)
        self.assertEqual(self.request('/api/cases', payload=[])[0], 400)
        self.assertEqual(self.request('/api/cases', raw=b'{"title": NaN}')[0], 400)
        self.assertEqual(
            self.request(
                '/api/cases',
                payload={'title': 'bad\x00byte', 'description': 'desc', 'category': 'Other'},
            )[0],
            400,
        )
        self.assertEqual(self.request('/api/cases', raw=b'x' * 65537)[0], 413)
        self.assertEqual(self.request('/api/cases', payload={}, kind='text/plain')[0], 415)
        self.assertEqual(self.request('/api/cases', payload={'title': 'a' * 161})[0], 400)
        self.assertEqual(
            self.request(
                '/api/cases',
                payload={'title': 'ok', 'description': 'desc', 'category': 'Other', 'priority': 123},
            )[0],
            400,
        )
        chunked_req = (
            'POST /api/cases HTTP/1.1\r\n'
            'Host: 127.0.0.1\r\n'
            'Content-Type: application/json\r\n'
            'Transfer-Encoding: chunked\r\n'
            'Connection: close\r\n\r\n'
            '0\r\n\r\n'
        )
        self.assertIn('400', self.raw_http(chunked_req).splitlines()[0])
        self.assertEqual(len(self.store.list()['items']), 0)

    def test_missing_cases_and_file_paths(self):
        self.assertEqual(self.request('/api/cases/42')[0], 404)
        self.assertEqual(self.request('/api/cases/42/notes', {'body': 'note'})[0], 404)
        self.assertEqual(self.request('/api/cases/0')[0], 404)
        self.assertEqual(self.request('/api/cases/-1')[0], 404)
        self.assertEqual(self.request('/server.py')[0], 404)
        self.assertEqual(self.request('/../server.py')[0], 404)
        self.assertEqual(self.request('/%2e%2e/server.py')[0], 404)
        self.assertEqual(self.request('/data/cases.sqlite3')[0], 404)

    def test_reopen_keeps_original_resolution_in_history(self):
        case = self.create()
        self.store.update(case['id'], {'status': 'resolved', 'resolution': 'Temporary fix'})
        reopened = self.store.update(case['id'], {'status': 'open', 'resolution': ''})
        self.assertEqual(reopened['resolution'], '')
        self.assertIn('Temporary fix', [x['body'] for x in reopened['events']])

    def test_health_reads_database(self):
        self.assertEqual(self.request('/health')[0], 200)
        with self.store.connect() as db:
            db.execute('DROP TABLE cases')
        self.assertEqual(self.request('/health')[0], 503)

    def test_static_assets_and_security_headers(self):
        for route, content_prefix in [
            ('/', 'text/html'),
            ('/app.js', 'text/javascript'),
            ('/style.css', 'text/css'),
        ]:
            code, body, headers = self.request(route)
            self.assertEqual(code, 200)
            self.assertTrue(body)
            self.assertTrue(headers['content-type'].startswith(content_prefix))
            self.assertEqual(headers.get('x-content-type-options'), 'nosniff')
            self.assertEqual(headers.get('x-frame-options'), 'DENY')
            self.assertEqual(headers.get('referrer-policy'), 'no-referrer')
            self.assertEqual(headers.get('cache-control'), 'no-store')
            self.assertEqual(headers.get('cross-origin-resource-policy'), 'same-origin')
            self.assertIn("frame-ancestors 'none'", headers.get('content-security-policy', ''))
            self.assertIn("base-uri 'none'", headers.get('content-security-policy', ''))
            self.assertIn('camera=()', headers.get('permissions-policy', ''))

    def test_untrusted_host_origin_and_sec_fetch_site_rejected(self):
        self.assertEqual(self.request('/health', headers={'Host': f'evil.example:{self.port}'})[0], 403)
        raw_dup_host = (
            f'GET /health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nHost: evil.example\r\nConnection: close\r\n\r\n'
        )
        self.assertIn('403', self.raw_http(raw_dup_host).splitlines()[0])

        payload = {'title': 'Valid', 'description': 'Desc', 'category': 'Other'}
        self.assertEqual(
            self.request('/api/cases', payload, headers={'Origin': 'https://evil.example'})[0],
            403,
        )
        self.assertEqual(
            self.request('/api/cases', payload, headers={'Origin': 'http://127.0.0.1:9999'})[0],
            403,
        )
        self.assertEqual(
            self.request('/api/cases', payload, headers={'Sec-Fetch-Site': 'cross-site'})[0],
            403,
        )
        self.assertEqual(
            self.request('/api/cases', payload, headers={'Sec-Fetch-Site': 'same-site'})[0],
            403,
        )
        self.assertEqual(
            self.request(
                '/api/cases',
                payload,
                headers={'Origin': f'http://127.0.0.1:{self.port}', 'Sec-Fetch-Site': 'same-origin'},
            )[0],
            201,
        )

    def test_rate_limiting_enforced_with_retry_after(self):
        limited_server = server.TrackerHTTPServer(
            ('127.0.0.1', 0),
            server.handler_for(self.store, rate_limiter=server.RateLimiter(max_requests=2, window_seconds=60)),
        )
        threading.Thread(target=limited_server.serve_forever, daemon=True).start()
        try:
            port = limited_server.server_port
            payload = json.dumps({'title': 'Rate test', 'description': 'Body', 'category': 'Other'}).encode('utf-8')
            statuses = []
            retry_header = None
            for _ in range(3):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    conn.request('POST', '/api/cases', body=payload, headers={'Content-Type': 'application/json'})
                    resp = conn.getresponse()
                    resp.read()
                    statuses.append(resp.status)
                    retry_header = resp.getheader('Retry-After')
                finally:
                    conn.close()
            self.assertEqual(statuses, [201, 201, 429])
            self.assertTrue(retry_header and int(retry_header) >= 1)
        finally:
            limited_server.shutdown()
            limited_server.server_close()

    def test_concurrent_writes_preserve_integrity(self):
        def worker(idx):
            case = self.create(title=f'Concurrent {idx}')
            code, _, _ = self.request(f"/api/cases/{case['id']}/notes", {'body': f'Note {idx}'})
            self.assertEqual(code, 200)
            return case['id']

        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(worker, range(12)))
        self.assertEqual(len(set(ids)), 12)
        exported = self.store.export()
        self.assertEqual(len(exported['cases']), 12)
        self.assertTrue(all(len(c['events']) == 2 for c in exported['cases']))

    def test_list_limit_and_global_counts(self):
        for i in range(205):
            self.store.create({'title': f'Case {i}', 'description': 'Bulk record', 'category': 'Linux'})
        code, result, _ = self.request('/api/cases')
        self.assertEqual(code, 200)
        self.assertEqual(len(result['items']), 200)
        self.assertEqual(result['counts']['open'], 205)

    def test_smoke_script_runs_and_validates_scheme(self):
        smoke_test.run(self.base)
        with self.assertRaises(ValueError):
            smoke_test.run('file:///etc/passwd')

    def test_server_sigterm_graceful_shutdown(self):
        env = os.environ.copy()
        env['TRACKER_DB'] = str(Path(self.tmp.name) / 'subproc.sqlite3')
        env['TRACKER_PORT'] = '0'
        proc = subprocess.Popen(
            [sys.executable, 'server.py'],
            cwd=str(server.ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = proc.stdout.readline()
            self.assertIn('Support Case Tracker: http://127.0.0.1:', line)
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


if __name__ == '__main__':
    unittest.main()
