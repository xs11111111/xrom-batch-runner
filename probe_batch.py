"""Validate the HTTP response fix against one task in a temporary snapshot."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from diagnose_cloud import safe_error


root = Path('/tmp/xrom-diagnose')
source_path = root / 'xrom_cli.py'
source = source_path.read_text(encoding='utf-8')
old = 'raise ApiError(f"{method} {path} -> HTTP {exc.code}: {text[:1000]}") from exc'
new = 'raise ApiError(f"{method} {path} -> HTTP {exc.code}: {text if exc.code == 428 else text[:1000]}") from exc'
assert source.count(old) == 1, 'Expected HTTP error handler was not found exactly once'
source = source.replace(old, new, 1)
old_send = '            pl = dict(payload)\n'
new_send = old_send + '            pl["timestamp"] = int(time.time())\n            pl["nonce"] = secrets.token_hex(16)\n'
assert source.count(old_send) == 1, 'Expected retry payload builder was not found exactly once'
source = source.replace(old_send, new_send, 1)
source_path.write_text(source, encoding='utf-8')
compile(source_path.read_text(encoding='utf-8'), str(source_path), 'exec')

db = root / 'all_targets_queue.db'
with sqlite3.connect(db) as con:
    row = con.execute("SELECT id FROM tasks WHERE link_status='failed' AND error LIKE '%HTTP 428:%' ORDER BY id LIMIT 1").fetchone()
    assert row, 'No saved HTTP 428 failure is available for validation'
    task_id = row[0]
    con.execute("UPDATE tasks SET link_status='diagnostic_hold' WHERE link_status='pending'")
    con.execute("UPDATE tasks SET link_status='pending', error='' WHERE id=?", (task_id,))

try:
    process = subprocess.run([
        sys.executable, '-u', str(root / 'xrom_batch_standalone.py'),
        '--db', str(db), '--rom-jsonl', str(root / 'probe-rom.jsonl'),
        '--image-jsonl', str(root / 'probe-image.jsonl'),
        '--limit', '1', '--processes', '1', '--interval', '4.0',
        '--timeout', '15', '--poll-timeout', '30', '--stop-on-429',
    ], timeout=180, check=False)
    return_code = process.returncode
except subprocess.TimeoutExpired:
    return_code = 'timeout'

with sqlite3.connect(db) as con:
    row = con.execute('SELECT link_status, error FROM tasks WHERE id=?', (task_id,)).fetchone()
result = {'probe_task_id': task_id, 'return_code': return_code, 'link_status': row[0], 'error': safe_error(row[1])}
try:
    expression = ast.parse(row[1], mode='eval').body
    message = expression.args[0].value
    body = message[message.index('{'):]
    detail = json.loads(body).get('detail')
    if isinstance(detail, str):
        result['error_detail'] = safe_error(detail)
    elif isinstance(detail, dict):
        result['error_detail'] = {k: safe_error(str(detail[k])) for k in ('message', 'error', 'reason', 'code', 'kind') if k in detail}
except (SyntaxError, AttributeError, IndexError, TypeError, ValueError):
    result['error_detail'] = 'structured detail unavailable'
Path('probe-report.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(result, ensure_ascii=False), flush=True)
