"""One serialized request, preserving its identity and pending task state."""
from __future__ import annotations

from datetime import datetime, timezone
import ast
import base64
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import time

from diagnose_cloud import safe_error


ROOT = Path('/tmp/xrom-diagnose')


def error_report(exc: Exception) -> dict:
    text = str(exc)
    match = re.search(r'HTTP (\d{3})', text)
    result = {'exception': type(exc).__name__, 'http_status': int(match[1]) if match else None, 'summary': safe_error(text)}
    try:
        body = json.JSONDecoder().raw_decode(text[text.index('{'):])[0]
        detail = body.get('detail', body.get('message', body.get('error')))
        if isinstance(detail, str):
            result['detail'] = safe_error(detail)
        elif isinstance(detail, dict):
            result['detail'] = {key: safe_error(str(detail[key])) for key in ('message', 'reason', 'code', 'kind', 'error') if key in detail}
        elif isinstance(detail, list):
            result['detail'] = [{key: item[key] for key in ('loc', 'msg', 'type') if key in item} for item in detail[:3] if isinstance(item, dict)]
    except (ValueError, AttributeError):
        pass
    headers = getattr(exc.__cause__, 'headers', None)
    if headers is not None:
        result['response_limits'] = {key: headers.get(key) for key in ('Retry-After', 'X-RateLimit-Limit', 'X-RateLimit-Remaining', 'X-RateLimit-Reset') if headers.get(key) is not None}
    return result


def main() -> None:
    shutil.copyfile(Path(__file__).with_name('click_captcha.py'), ROOT / 'click_captcha.py')
    source_path = ROOT / 'xrom_cli.py'
    source = source_path.read_text(encoding='utf-8')
    original_fields = sorted({key.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef) and node.name == 'query' for dictionary in ast.walk(node) if isinstance(dictionary, ast.Dict) for key in dictionary.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)})
    if '            pl = dict(payload)\n' in source and '            pl["token"] = self.token\n' not in source:
        source = source.replace('            pl = dict(payload)\n', '            pl = dict(payload)\n            pl["token"] = self.token\n            pl["fingerprint"] = self.device_secret\n', 1)
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and 'detail.get' in ast.unparse(node.test) and "'kind'" in ast.unparse(node.test) and "'slide'" in ast.unparse(node.test):
            indent = ' ' * node.col_offset
            lines[node.lineno - 1:node.end_lineno] = [
                indent + 'if detail.get("kind") != "slide":\n',
                indent + '    if detail.get("kind") in ("text", "drag"):\n',
                indent + '        from click_captcha import solve_click_challenge\n',
                indent + '        return _send({"id": detail["id"], "values": solve_click_challenge(detail)})\n',
                indent + '    raise last_exc\n',
            ]
            source_path.write_text(''.join(lines), encoding='utf-8')
            break
    sys.path.insert(0, str(ROOT))
    import xrom_batch_standalone as batch
    core = batch.core
    state_path = ROOT / 'recovery_state.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'device_id': secrets.token_hex(32), 'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    report = {'stages': [], 'resolved': 0, 'pending_remote_task': bool(state.get('pending')), 'original_query_fields': original_fields}
    state_path.write_text(json.dumps(state), encoding='utf-8')
    api = core.XRomApi(os.environ['XROM_TOKEN'], state['device_id'], core.DEFAULT_API_BASE, core.DEFAULT_EXE, timeout=20)
    phase = 'initialize'
    try:
        if state.get('pending'):
            api.handshake_token = state['handshake_token']
            api.session_token = state['session_token']
            task = state['task']
            remote_id = state['pending']['task_id']
            report['stages'].append('resume_existing_task')
        else:
            for phase, method in (('handshake', api.handshake), ('verify_token', api.verify_token), ('start_session', api.start_session)):
                try:
                    value = method()
                except Exception as auth_error:
                    metadata = error_report(auth_error)
                    if metadata.get('http_status') not in (500, 502, 503, 504):
                        raise
                    report['stages'].append({'phase': phase, 'transient_error': metadata, 'retry_after_seconds': 30})
                    time.sleep(30)
                    value = method()
                report['stages'].append(phase + ':ok')
                if phase == 'verify_token' and isinstance(value, dict):
                    report['account'] = {key: value[key] for key in ('status', 'remaining_devices', 'usage', 'rom_count', 'rom_limit', 'image_count', 'image_limit') if key in value}
            tasks = batch.load_tasks(ROOT / 'all_targets_queue.db', 1)
            state.update({'handshake_token': api.handshake_token, 'session_token': api.session_token})
            state_path.write_text(json.dumps(state), encoding='utf-8')
            try:
                schema = api._request('GET', '/openapi.json', headers=api.auth_headers())
                request_schema = schema['paths']['/client/query']['post']['requestBody']['content']['application/json']['schema']
                selected = {'request': request_schema, 'models': {}}
                refs = [request_schema['$ref'].split('/')[-1]] if '$ref' in request_schema else []
                while refs and len(selected['models']) < 8:
                    name = refs.pop()
                    if name in selected['models']:
                        continue
                    model = schema['components']['schemas'][name]
                    selected['models'][name] = model
                    def visit(value):
                        if isinstance(value, dict):
                            if '$ref' in value:
                                refs.append(value['$ref'].split('/')[-1])
                            for child in value.values():
                                visit(child)
                        elif isinstance(value, list):
                            for child in value:
                                visit(child)
                    visit(model)
                Path('captcha-images').mkdir(exist_ok=True)
                Path('captcha-images/client-query-schema.json').write_text(json.dumps(selected,ensure_ascii=False,indent=2),encoding='utf-8')
                report['schema_inspected'] = True
            except Exception as schema_error:
                report['schema_inspected'] = False
                report['schema_status'] = error_report(schema_error).get('http_status')
            if not tasks:
                report['outcome'] = 'no_selected_tasks'
                return
            task = tasks[0]
            report['local_task_id'] = task['id']
            combo = batch.combo_from_row(task)
            if task.get('type_name') in ('工厂包', '全字库'):
                combo['delivery_preference'] = 'cloud'
            phase = 'query'
            result = api.query(int(task['catalog_id']), task['source_db'], combo, task_type=task['task_type'])
            remote_id = result.get('task_id')
            if remote_id:
                state.update({'task': task, 'pending': {'task_id': str(remote_id)}, 'handshake_token': api.handshake_token, 'session_token': api.session_token})
                state_path.write_text(json.dumps(state), encoding='utf-8')
            report['stages'].append('query:accepted')
            if str(result.get('status', '')).lower() == 'ready':
                remote_id = None
        if remote_id:
            phase = 'poll_existing_task'
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                result = api._request('GET', '/client/result/' + str(remote_id), headers=api.auth_headers())
                status = str(result.get('status', '')).lower()
                if status in ('ready', 'failed', 'error'):
                    break
                try:
                    delay = max(1, float(result.get('poll_after', 2)))
                except (TypeError, ValueError):
                    delay = 2
                if time.monotonic() + delay >= deadline:
                    break
                time.sleep(delay)
        phase = 'inspect_result'
        status = str(result.get('status', '')).lower()
        payload = result.get('payload') or {}
        if any(payload.get(key) for key in ('download_url', 'primary_url', 'raw_download_url')):
            batch.update_task(ROOT / 'all_targets_queue.db', int(task['id']), task['task_type'], 'resolved', payload=payload)
            combo = batch.combo_from_row(task)
            output = ROOT / 'output' / ('image.jsonl' if task['task_type'] == 'image' else 'rom.jsonl')
            batch.append_jsonl(output, 'RESOLVED', payload=payload, combo=combo, task_id=str(task['id']), task_type=task['task_type'], source_db=task['source_db'], catalog_id=task['catalog_id'], brand=combo.get('brand', ''), model=combo.get('model', ''), version=combo.get('version', ''))
            state.pop('pending', None)
            report.update({'resolved': 1, 'outcome': 'resolved', 'pending_remote_task': False})
        else:
            report.update({'outcome': status or 'unknown', 'message': safe_error(str(result.get('message') or result.get('error') or '')), 'pending_remote_task': bool(state.get('pending'))})
            if status in ('failed', 'error'):
                state.pop('pending', None)
                report['pending_remote_task'] = False
    except Exception as exc:
        report.update({'outcome': 'stopped', 'phase': phase, 'error': error_report(exc)})
        if report['error']['http_status'] == 428:
            try:
                text = str(exc)
                detail = json.JSONDecoder().raw_decode(text[text.index('{'):])[0]['detail']
                (ROOT / 'captcha').mkdir(exist_ok=True)
                (ROOT / 'captcha' / 'challenge.json').write_text(json.dumps(detail), encoding='utf-8')
                images = Path('captcha-images')
                images.mkdir(exist_ok=True)
                metadata = {}
                for key, value in detail.items():
                    if key in ('image', 'piece') and isinstance(value, str):
                        data = base64.b64decode(value.split(',', 1)[-1])
                        (images / (key + '.png')).write_bytes(data)
                        metadata[key] = {'bytes': len(data)}
                    elif key not in ('id',):
                        metadata[key] = value
                report['challenge_metadata'] = metadata
            except (ValueError, KeyError, TypeError):
                report['challenge_capture'] = 'unavailable'
    finally:
        state_path.write_text(json.dumps(state), encoding='utf-8')
        Path('recovery-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
