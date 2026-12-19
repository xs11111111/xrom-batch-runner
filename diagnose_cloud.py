"""Inspect a decrypted batch snapshot without making API requests."""
from __future__ import annotations

import ast
import collections
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3


def safe_error(value: str) -> str:
    text = str(value or "")
    for key in ("DATA_PASS", "XROM_TOKEN", "XROM_API_BASE"):
        secret = os.environ.get(key, "")
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"https?://[^\s'\"]+", "[URL]", text)
    if "{" in text:
        text = text[:text.index("{")] + "[response body omitted]"
    return text[:400]


def response_summary(error: str | None) -> dict:
    if not error or '{' not in error:
        return {}
    try:
        node = ast.parse(error, mode='eval').body
        message = node.args[0].value
        value = json.loads(message[message.index('{'):])
    except (SyntaxError, AttributeError, IndexError, TypeError, ValueError):
        return {'parse_status': 'unavailable_or_truncated'}

    def selected(item, depth=0):
        if depth > 3:
            return '[nested value omitted]'
        if isinstance(item, dict):
            allowed = ('status', 'error', 'message', 'reason', 'code', 'detail', 'kind', 'payload', 'delivery_mode', 'partition')
            return {key: selected(item[key], depth + 1) for key in allowed if key in item}
        if isinstance(item, list):
            return [selected(child, depth + 1) for child in item[:5]]
        if isinstance(item, str):
            return safe_error(item)
        return item

    return selected(value) if isinstance(value, dict) else {'result': selected(value)}


def inspect(root: Path) -> dict:
    db = root / "all_targets_queue.db"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        statuses = dict(con.execute("SELECT link_status, COUNT(*) FROM tasks GROUP BY link_status"))
        errors = con.execute("SELECT error, COUNT(*) AS n FROM tasks WHERE link_status='failed' GROUP BY error ORDER BY n DESC LIMIT 1000").fetchall()
        response_checks = []
        for row in errors:
            if 'HTTP 428:' not in (row['error'] or ''):
                continue
            stored = row['error']
            try:
                node = ast.parse(stored, mode='eval').body
                message = node.args[0].value
            except (SyntaxError, AttributeError, IndexError):
                message = stored
            body = message.split('HTTP 428:', 1)[1].strip()
            check = {'body_length': len(body), 'count': row['n']}
            try:
                value = json.loads(body)
                check['valid_json'] = True
                detail = value.get('detail')
                check['kind'] = detail.get('kind') if isinstance(detail, dict) else None
            except (ValueError, AttributeError):
                check['valid_json'] = False
            response_checks.append(check)
        grouped = collections.Counter()
        for row in errors:
            grouped[safe_error(row["error"])] += row["n"]
        columns = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
        fields = [k for k in ("id", "task_type", "brand", "type_name", "version", "fetched_at", "error") if k in columns]
        recent = [dict(row) for row in con.execute(f"SELECT {','.join(fields)} FROM tasks WHERE link_status='failed' ORDER BY fetched_at DESC, id DESC LIMIT 12")]
        for row in recent:
            if "error" in row:
                row['response_summary'] = response_summary(row['error'])
                row["error"] = safe_error(row["error"])
    sources = {}
    for name in ("xrom_batch_standalone.py", "xrom_cli.py"):
        source = (root / name).read_text(encoding="utf-8")
        tree = ast.parse(source)
        sources[name] = {
            "functions": [node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))],
            "logging_lines": [safe_error(line.strip()) for line in source.splitlines() if any(word in line for word in ("print(", "add_argument(", "except ", "write_text(", "last_err ="))],
        }
        if name == 'xrom_cli.py':
            sources[name]['request_source'] = next(ast.get_source_segment(source, node) for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == '_request')
        else:
            sources[name]['batch_control_flow'] = {node.name: ast.get_source_segment(source, node) for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in ('process_task', 'main')}
    return {"status_counts": statuses, "failed_errors": grouped.most_common(20), "recent_failed": recent, "response_checks": response_checks[:5], "sources": sources}


if __name__ == "__main__":
    report = inspect(Path("/tmp/xrom-diagnose"))
    output = json.dumps(report, ensure_ascii=False, indent=2)
    Path("diagnostic-report.json").write_text(output, encoding="utf-8")
    print(output)
