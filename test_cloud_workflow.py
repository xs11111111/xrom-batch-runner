from contextlib import closing, redirect_stdout
import ast
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import cloud_batch_report


def preparation_source() -> str:
    workflow = Path('.github/workflows/run.yml').read_text(encoding='utf-8')
    return textwrap.dedent(workflow.split("python - <<'PY'\n", 1)[1].split('\n          PY', 1)[0])


def fixture_client(existing_solver: bool) -> str:
    constants = [node.value for node in ast.walk(ast.parse(preparation_source())) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    if existing_solver:
        body = next(value for value in constants if 'def _send(verif=None):' in value)
    else:
        body = next(value for value in constants if 'serialized = json.dumps(payload' in value and 'def _send' not in value)
    solver = 'def solve_slide_x(*args):\n    return 0\n' if existing_solver else ''
    return (
        'import json, hmac, hashlib, secrets, time\n'
        + solver
        + 'class ApiError(RuntimeError):\n    pass\n'
        + 'class Client:\n'
        + '    session_token = "unit-test-session"\n'
        + '    def auth_headers(self):\n        return {}\n'
        + '    def _legacy_error(self, method, path, exc, text):\n'
        + '        raise ApiError(f"{method} {path} -> HTTP {exc.code}: {text[:1000]}") from exc\n'
        + '    def query(self):\n'
        + '        payload = {"nonce": secrets.token_hex(16), "timestamp": int(time.time()), "catalog_id": 1}\n'
        + textwrap.indent(textwrap.dedent(body), '        ')
        + '\n'
    )


class WorkflowPreparationTests(unittest.TestCase):
    def check_preparation(self, existing_solver: bool):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = root / 'xrom_cli.py'
            client.write_text(fixture_client(existing_solver), encoding='utf-8')
            db = root / 'all_targets_queue.db'
            with closing(sqlite3.connect(db)) as con:
                con.execute('CREATE TABLE tasks (id INTEGER, link_status TEXT, error TEXT, fetched_at TEXT)')
                con.executemany('INSERT INTO tasks VALUES (?, ?, ?, NULL)', [(1, 'failed', 'HTTP 428: challenge'), (2, 'failed', 'HTTP 401: expired')])
                con.commit()
            preparation = preparation_source().replace('/tmp/work', root.as_posix())
            with redirect_stdout(io.StringIO()):
                exec(compile(preparation, '<workflow preparation>', 'exec'), {})
            prepared = client.read_text(encoding='utf-8')
            self.assertIn('text if exc.code == 428 else text[:1000]', prepared)
            namespace = {}
            exec(compile(prepared, str(client), 'exec'), namespace)
            instance = namespace['Client']()
            requests = []

            def request(method, path, payload, headers):
                requests.append(dict(payload))
                if len(requests) == 1:
                    raise namespace['ApiError']('POST /client/query -> HTTP 428: ' + json.dumps({'detail': {'kind': 'refresh'}}))
                return {'status': 'ready'}

            instance._request = request
            self.assertEqual(instance.query(), {'status': 'ready'})
            self.assertEqual(len(requests), 2)
            self.assertNotEqual(requests[0]['nonce'], requests[1]['nonce'])
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute('SELECT link_status FROM tasks ORDER BY id').fetchall(), [('pending',), ('failed',)])
                con.execute("UPDATE tasks SET link_status='failed', error='HTTP 428: still blocked' WHERE id=1")
                con.commit()
            with redirect_stdout(io.StringIO()):
                exec(compile(preparation, '<workflow preparation>', 'exec'), {})
            self.assertEqual(prepared, client.read_text(encoding='utf-8'))
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute('SELECT link_status FROM tasks WHERE id=1').fetchone()[0], 'failed')

    def test_existing_solver_gets_response_and_nonce_fix(self):
        self.check_preparation(existing_solver=True)

    def test_initial_injection_also_gets_response_and_nonce_fix(self):
        self.check_preparation(existing_solver=False)


class BatchReportTests(unittest.TestCase):
    def test_no_progress_stops_chain_and_empty_queue_finishes_cleanly(self):
        cases = [
            ('pending', None, 3, 'false', 'no_completed_tasks_with_pending_queue'),
            (None, None, 0, 'false', 'queue_empty'),
            ('skipped', '2026-12-19T07:01:00+00:00', 0, 'true', None),
        ]
        for status, fetched_at, expected_code, progress, reason in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                db = root / 'queue.db'
                since = root / 'since.txt'
                github_output = root / 'github-output.txt'
                since.write_text('2026-12-19T07:00:00+00:00', encoding='utf-8')
                with closing(sqlite3.connect(db)) as con:
                    con.execute('CREATE TABLE tasks (link_status TEXT, error TEXT, fetched_at TEXT)')
                    if status:
                        con.execute('INSERT INTO tasks VALUES (?, NULL, ?)', (status, fetched_at))
                    con.commit()
                output = io.StringIO()
                with patch.object(sys, 'argv', ['report', '--db', str(db), '--since-file', str(since)]), patch.dict(os.environ, {'GITHUB_OUTPUT': str(github_output)}), redirect_stdout(output):
                    self.assertEqual(cloud_batch_report.main(), expected_code)
                self.assertEqual(github_output.read_text(encoding='utf-8').strip(), 'has_progress=' + progress)
                self.assertEqual(json.loads(output.getvalue()).get('stop_reason'), reason)
                with closing(sqlite3.connect(db)) as con:
                    self.assertEqual(con.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], int(status is not None))

    def test_structured_failure_reason_is_visible_without_challenge_data(self):
        error = repr(RuntimeError('POST /client/query -> HTTP 409: ' + json.dumps({'detail': 'nonce_reused'})))
        self.assertIn('nonce_reused', cloud_batch_report.describe_error(error))

    def test_all_failed_run_returns_nonzero_and_excludes_old_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / 'queue.db'
            since = root / 'since.txt'
            since.write_text('2026-12-19T07:00:00+00:00', encoding='utf-8')
            with closing(sqlite3.connect(db)) as con:
                con.execute('CREATE TABLE tasks (link_status TEXT, error TEXT, fetched_at TEXT)')
                con.executemany('INSERT INTO tasks VALUES (?, ?, ?)', [('resolved', '', '2026-12-18T07:00:00+00:00'), ('failed', 'HTTP 428: {"image":"large private image"}', '2026-12-19T07:00:00+00:00')])
                con.commit()
            output = io.StringIO()
            with patch.object(sys, 'argv', ['report', '--db', str(db), '--since-file', str(since)]), redirect_stdout(output):
                self.assertEqual(cloud_batch_report.main(), 2)
            report = json.loads(output.getvalue())
            self.assertEqual((report['resolved'], report['failed']), (0, 1))
            self.assertNotIn('large private image', output.getvalue())
            with closing(sqlite3.connect(db)) as con:
                con.execute("INSERT INTO tasks VALUES ('resolved', '', '2026-12-19T07:01:00+00:00')")
                con.commit()
            with patch.object(sys, 'argv', ['report', '--db', str(db), '--since-file', str(since)]), redirect_stdout(io.StringIO()):
                self.assertEqual(cloud_batch_report.main(), 0)


if __name__ == '__main__':
    unittest.main()
