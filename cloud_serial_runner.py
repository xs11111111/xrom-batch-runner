"""Run the existing batch helpers with one durable authorized client."""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import secrets
import shutil
import sys
import time

from cloud_batch_report import describe_error


class BatchPaused(RuntimeError):
    pass


def retry_after(exc, now):
    headers = getattr(exc.__cause__, 'headers', None)
    value = headers.get('Retry-After') if headers is not None else None
    if value is None:
        return 0
    try:
        return max(0, float(value))
    except (TypeError, ValueError):
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - now)
        except (TypeError, ValueError, OverflowError):
            return 0


def prepare_click_support(root: Path) -> None:
    source_helper, target_helper = Path(__file__).with_name('click_captcha.py'), root / 'click_captcha.py'
    if source_helper.resolve() != target_helper.resolve():
        shutil.copyfile(source_helper, target_helper)
    path = root / 'xrom_cli.py'
    source = path.read_text(encoding='utf-8')
    lines = source.splitlines(keepends=True)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "detail.get('kind') != 'slide'":
            indent = ' ' * node.col_offset
            lines[node.lineno - 1:node.end_lineno] = [
                indent + 'if detail.get("kind") != "slide":\n',
                indent + '    if detail.get("kind") in ("text", "shape", "drag"):\n',
                indent + '        from click_captcha import solve_click_challenge\n',
                indent + '        return _send({"id": detail["id"], "values": solve_click_challenge(detail)})\n',
                indent + '    raise last_exc\n',
            ]
            updated = ''.join(lines)
            compile(updated, str(path), 'exec')
            if updated != source:
                path.write_text(updated, encoding='utf-8')
            return
    raise RuntimeError('Supported verification handler was not found')


class SerialClient:
    def __init__(self, root, batch, clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
        self.root = Path(root)
        self.batch = batch
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.path = self.root / 'recovery_state.json'
        self.state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {'device_id': secrets.token_hex(32)}
        self.state.setdefault('results', {})
        if self.state.get('pending') and 'key' not in self.state['pending']:
            task = self.state.get('task')
            if task:
                combo = self.batch.combo_from_row(task)
                self.state['pending'].update({'key': str(task['id']) + ':' + str(combo.get('partition', 'rom')), 'task': task, 'combo': combo})
        self.api = None
        self.verification_requests = 0
        self.halt_event = None
        self.stop_reason = None
        self.save()

    def save(self):
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.state, ensure_ascii=False), encoding='utf-8')
        temporary.replace(self.path)

    def pause(self, reason, exc=None, seconds=0):
        self.stop_reason = reason
        self.state['last_stop'] = {'reason': reason, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        if exc is not None:
            message = describe_error(repr(exc))
            for name in ('session_token', 'handshake_token', 'device_id'):
                if self.state.get(name):
                    message = message.replace(self.state[name], '[REDACTED]')
            self.state['last_stop']['error'] = message
            seconds = max(seconds, retry_after(exc, self.clock()))
        if seconds:
            self.state['cooldown_until'] = self.clock() + seconds
        if self.halt_event is not None:
            self.halt_event.set()
        self.save()
        print(json.dumps({'event': 'BATCH_PAUSED', **self.state['last_stop'], 'cooldown_until': self.state.get('cooldown_until')}, ensure_ascii=False), flush=True)
        raise BatchPaused(reason)

    def connect(self, token, api_base, timeout):
        if self.api is not None:
            return
        self.api = self.batch.core.XRomApi(token, self.state['device_id'], api_base, self.batch.core.DEFAULT_EXE, timeout=timeout)
        original_request = self.api._request

        def bounded_request(method, path, *args, **kwargs):
            if method == 'POST' and path == '/client/query':
                if self.verification_requests >= 2:
                    self.state.pop('pending', None)
                    self.pause('human_verification_required', seconds=900)
                self.verification_requests += 1
            return original_request(method, path, *args, **kwargs)

        self.api._request = bounded_request
        if self.state.get('pending') and self.state.get('handshake_token') and self.state.get('session_token'):
            self.api.handshake_token = self.state['handshake_token']
            self.api.session_token = self.state['session_token']
            return
        if self.state.get('pending'):
            self.pause('authentication_state_missing_for_pending_task')
        def authenticate(method):
            try:
                return method()
            except Exception as exc:
                if not re.search(r'HTTP (500|502|503|504)\b', str(exc)):
                    raise
                delay = max(30, retry_after(exc, self.clock()))
                if delay > 60:
                    self.pause('authentication_backoff_required', exc, seconds=delay)
                self.sleep(delay)
                return method()

        authenticate(self.api.handshake)
        account = authenticate(self.api.verify_token)
        self.state['usage'] = account.get('usage', {}) if isinstance(account, dict) else {}
        authenticate(self.api.start_session)
        self.state.update({'handshake_token': self.api.handshake_token, 'session_token': self.api.session_token})
        self.save()

    def query_one(self, task, token, device_id, api_base, timeout, poll_timeout, combo_override=None):
        if self.halt_event is not None and self.halt_event.is_set():
            raise BatchPaused(self.stop_reason or 'batch_halted')
        if self.state.get('cooldown_until', 0) > self.clock():
            self.pause('cooldown_active')
        combo = combo_override if combo_override is not None else self.batch.combo_from_row(task)
        key = str(task['id']) + ':' + str(combo.get('partition', 'rom'))
        if key in self.state['results']:
            return self.state['results'][key]
        phase = 'authenticate'
        try:
            self.connect(token, api_base, timeout)
            pending = self.state.get('pending')
            if pending and pending.get('key', key) != key:
                self.pause('unfinished_task_must_be_resumed')
            if pending and not pending.get('task_id'):
                self.pause('submission_outcome_unknown')
            if not pending:
                usage = self.state.get('usage', {})
                counter = 'image' if task['task_type'] == 'image' else 'rom'
                limit, used = usage.get(counter + '_limit'), usage.get(counter + '_count', 0)
                if isinstance(limit, (int, float)) and limit >= 0 and used >= limit:
                    self.pause('account_quota_reached')
                wait = self.state.get('next_submit_at', 0) - self.clock()
                if wait > 0:
                    self.sleep(wait)
                self.state['next_submit_at'] = self.clock() + 15
                self.state['pending'] = {'key': key, 'task': task, 'combo': combo, 'task_id': None}
                self.save()
                phase = 'submit'
                self.verification_requests = 0
                result = self.api.query(int(task['catalog_id']), task['source_db'], combo, task_type=task['task_type'])
                usage[counter + '_count'] = used + 1
                remote_id = result.get('task_id')
                if remote_id:
                    self.state['pending']['task_id'] = str(remote_id)
                elif str(result.get('status', '')).lower() != 'ready':
                    self.state.pop('pending', None)
                    self.pause('query_did_not_return_a_task')
                self.save()
            else:
                remote_id = pending['task_id']
                result = {'status': 'queued'}
            phase = 'poll'
            if str(result.get('status', '')).lower() != 'ready':
                deadline = self.monotonic() + poll_timeout
                while self.monotonic() < deadline:
                    result = self.api._request('GET', '/client/result/' + str(remote_id), headers=self.api.auth_headers())
                    if str(result.get('status', '')).lower() in ('ready', 'failed', 'error'):
                        break
                    try:
                        delay = max(1, float(result.get('poll_after', 2)))
                    except (TypeError, ValueError):
                        delay = 2
                    if self.monotonic() + delay >= deadline:
                        break
                    self.sleep(delay)
            status = str(result.get('status', '')).lower()
            if status not in ('ready', 'failed', 'error'):
                self.pause('remote_task_still_pending')
            if status in ('failed', 'error'):
                self.state.pop('pending', None)
                self.pause('server_rejected_task', RuntimeError(str(result.get('message') or result.get('error') or status)), seconds=900)
            payload = result.get('payload') or {}
            if not any(payload.get(name) for name in ('download_url', 'primary_url', 'raw_download_url')):
                self.state.pop('pending', None)
                self.pause('ready_result_has_no_url')
            self.state['results'][key] = payload
            self.state.pop('pending', None)
            self.save()
            return payload
        except BatchPaused:
            raise
        except Exception as exc:
            current, status = exc, None
            for _ in range(5):
                match = re.search(r'HTTP (\d{3})', str(current))
                if match:
                    status = int(match[1])
                    break
                current = current.__cause__ or current.__context__
                if current is None:
                    break
            if phase == 'submit' and status is not None and status < 500:
                self.state.pop('pending', None)
            seconds = 900 if status in (403, 409, 429) else 300
            self.pause('upstream_error_during_' + phase, current or exc, seconds=seconds)


def install_serial_client(batch, client):
    original_process = batch.process_task
    original_append = batch.append_jsonl
    written = {}

    def append(path, event, **fields):
        path = Path(path)
        if path not in written:
            keys = set()
            if path.exists():
                for line in path.read_text(encoding='utf-8').splitlines():
                    try:
                        row = json.loads(line)
                        payload = row.get('payload') or {}
                        keys.add((row.get('event'), str(row.get('task_id')), row.get('partition', ''), payload.get('download_url') or payload.get('primary_url') or payload.get('raw_download_url')))
                    except ValueError:
                        continue
            written[path] = keys
        payload = fields.get('payload') or {}
        key = (event, str(fields.get('task_id')), fields.get('partition', ''), payload.get('download_url') or payload.get('primary_url') or payload.get('raw_download_url'))
        if key not in written[path]:
            original_append(path, event, **fields)
            written[path].add(key)

    def process(*args, **kwargs):
        client.halt_event = kwargs.get('halt_event', args[-1] if args else None)
        result = original_process(*args, **kwargs)
        if result[0] or result[2]:
            row = kwargs.get('task', args[0] if args else None)
            prefix = str(row['id']) + ':'
            client.state['results'] = {key: value for key, value in client.state['results'].items() if not key.startswith(prefix)}
            client.save()
        return result

    batch.query_one = client.query_one
    batch.process_task = process
    batch.append_jsonl = append


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=2)
    parser.add_argument('--interval', type=float, default=15)
    parser.add_argument('--processes', type=int, default=1)
    args = parser.parse_args()
    if args.processes != 1:
        print(json.dumps({'event': 'SERIAL_TOKEN_PROCESSING', 'requested_processes': args.processes, 'effective_processes': 1}), flush=True)
    prepare_click_support(args.root)
    sys.path.insert(0, str(args.root))
    import xrom_batch_standalone as batch
    client = SerialClient(args.root, batch)
    install_serial_client(batch, client)
    sys.argv = [batch.__file__, '--db', str(args.root / 'all_targets_queue.db'), '--rom-jsonl', str(args.root / 'output/rom.jsonl'), '--image-jsonl', str(args.root / 'output/image.jsonl'), '--limit', str(args.limit), '--processes', '1', '--interval', str(max(15, args.interval)), '--poll-timeout', '120', '--stop-on-429']
    code = batch.main()
    return 4 if client.stop_reason else code


if __name__ == '__main__':
    raise SystemExit(main())
