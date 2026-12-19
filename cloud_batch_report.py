"""Print recent business outcomes and fail a run with no successful tasks."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3


def describe_error(error: str | None) -> str:
    text = error or '(no error recorded)'
    for name in ('XROM_TOKEN', 'XROM_API_BASE', 'DATA_PASS'):
        secret = os.environ.get(name, '')
        if secret:
            text = text.replace(secret, '[REDACTED]')
    text = re.sub(r'https?://[^\s\'\"]+', '[URL]', text)
    if '{' in text:
        detail_text = ''
        try:
            node = ast.parse(text, mode='eval').body
            message = node.args[0].value
            detail = json.loads(message[message.index('{'):]).get('detail')
            if isinstance(detail, str):
                detail_text = ' detail=' + detail[:160]
            elif isinstance(detail, dict):
                allowed = {key: str(detail[key])[:100] for key in ('message', 'reason', 'code', 'kind') if key in detail}
                detail_text = ' detail=' + json.dumps(allowed, ensure_ascii=False)
        except (SyntaxError, AttributeError, IndexError, TypeError, ValueError):
            pass
        text = text[:text.index('{')] + '[response body omitted]' + detail_text
    return text[:300]


def summarize(db: Path, since: str) -> dict:
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as con:
        rows = con.execute('SELECT link_status, error FROM tasks WHERE fetched_at >= ?', (since,)).fetchall()
        pending = con.execute("SELECT COUNT(*) FROM tasks WHERE link_status='pending'").fetchone()[0]
    statuses = Counter(status for status, error in rows)
    errors = Counter(describe_error(error) for status, error in rows if status == 'failed')
    return {
        'run_since': since,
        'resolved': statuses['resolved'],
        'failed': statuses['failed'],
        'skipped': statuses['skipped'],
        'pending': pending,
        'failure_reasons': [{'error': error, 'count': count} for error, count in errors.most_common(8)],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--since-file', type=Path, required=True)
    args = parser.parse_args()
    report = summarize(args.db, args.since_file.read_text(encoding='utf-8').strip())
    has_progress = bool(report['resolved'] or report['skipped'])
    no_outcomes = not (report['resolved'] or report['failed'] or report['skipped'])
    if no_outcomes:
        report['stop_reason'] = 'no_completed_tasks_with_pending_queue' if report['pending'] else 'queue_empty'
    output_path = os.environ.get('GITHUB_OUTPUT')
    if output_path:
        with Path(output_path).open('a', encoding='utf-8') as stream:
            stream.write(f"has_progress={'true' if has_progress else 'false'}\n")
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if no_outcomes and report['pending']:
        return 3
    return 2 if report['failed'] and not report['resolved'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
