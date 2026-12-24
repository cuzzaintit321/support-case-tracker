"""Create and resolve a labeled exercise case against a running tracker."""
import argparse
import http.client
import json
from urllib.parse import urlsplit
import uuid


def _check(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(base):
    parsed = urlsplit(base)
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        raise ValueError(f'Unsupported base URL: {base}')
    prefix = parsed.path.rstrip('/')
    conn_cls = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection

    def request(path, payload=None):
        method = 'POST' if payload is not None else 'GET'
        body = json.dumps(payload).encode('utf-8') if payload is not None else None
        headers = {'Content-Type': 'application/json'} if payload is not None else {}
        conn = conn_cls(parsed.netloc, timeout=10)
        try:
            conn.request(method, prefix + path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw.decode('utf-8'))
        finally:
            conn.close()

    _check(request('/health')[0] == 200, 'Health check did not return 200')
    code, case = request(
        '/api/cases',
        {
            'title': 'Smoke test ' + uuid.uuid4().hex[:8],
            'description': 'Fictional automated test record.',
            'category': 'Other',
            'priority': 'low',
        },
    )
    _check(code == 201, f'Expected 201 creating case, got {code}')
    path = '/api/cases/' + str(case['id'])
    _check(request(path + '/notes', {'body': 'Verified note persistence'})[0] == 200, 'Note persistence failed')
    status_code, updated = request(
        path + '/status',
        {'status': 'resolved', 'resolution': 'Automated create, note, and resolve checks passed.'},
    )
    _check(status_code == 200 and updated['status'] == 'resolved', 'Case resolution failed')
    detail_code, detail = request(path)
    has_note = any(event['kind'] == 'note' for event in detail['events'])
    _check(detail_code == 200 and has_note, 'Note missing in case detail')
    export_code, exported = request('/api/export')
    _check(
        export_code == 200 and any(item['id'] == case['id'] for item in exported['cases']),
        'Created case missing from JSON export',
    )
    print('PASS: create, note, resolve, detail, and export; one labeled test case retained')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:8777')
    run(parser.parse_args().base_url)
