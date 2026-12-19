"""Export saved batch data without issuing service queries."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3


def export_data(root: Path, destination: Path, metadata: dict) -> dict:
    destination.mkdir(parents=True, exist_ok=False)
    source_db = root / 'all_targets_queue.db'
    output_db = destination / 'all_targets_queue.db'
    with closing(sqlite3.connect(source_db.resolve().as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(output_db)) as target:
            source.backup(target)
        source.row_factory = sqlite3.Row
        integrity = source.execute('PRAGMA quick_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError(f'Source database integrity check failed: {integrity}')
        statuses = dict(source.execute('SELECT link_status, COUNT(*) FROM tasks GROUP BY link_status'))
        resolved = [dict(row) for row in source.execute("SELECT * FROM tasks WHERE link_status='resolved' ORDER BY id")]

    fields = ['id', 'task_type', 'brand', 'model', 'type_name', 'version', 'source_db', 'catalog_id', 'download_url', 'primary_url', 'raw_download_url', 'backup_urls', 'link_domain', 'expires_at', 'fetched_at']
    with (destination / 'resolved_links.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in resolved:
            value = dict(row)
            try:
                combo = json.loads(value.get('combo_json') or '{}')
            except ValueError:
                combo = {}
            if isinstance(combo, dict):
                for key in ('brand', 'model', 'version'):
                    value[key] = value.get(key) or combo.get(key, '')
            writer.writerow(value)
    with (destination / 'resolved_records.jsonl').open('w', encoding='utf-8') as stream:
        for row in resolved:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    if (root / 'output').is_dir():
        shutil.copytree(root / 'output', destination / 'raw_output')

    manifest = {
        **metadata,
        'exported_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'database_integrity': integrity,
        'status_counts': statuses,
        'resolved_records': len(resolved),
        'resolved_with_url': sum(any(row.get(key) for key in ('download_url', 'primary_url', 'raw_download_url')) for row in resolved),
        'resolved_by_type': dict(Counter(row.get('task_type') for row in resolved)),
    }
    (destination / 'README.md').write_text(
        '# XRom 云端数据导出\n\n'
        f"来源 main 提交：`{metadata.get('source_main_sha', 'unknown')}`。\n\n"
        '- `all_targets_queue.db`：完整任务数据库，包含成功、失败、待处理和跳过记录。\n'
        '- `resolved_links.csv`：成功任务及下载链接，使用带 BOM 的 UTF-8，便于直接用 Excel 打开。\n'
        '- `resolved_records.jsonl`：全部成功任务的完整数据库记录，每行一个 JSON。\n'
        '- `raw_output/`：云端原始结果文件。\n'
        '- `export-manifest.json`：来源、统计及每个数据文件的 SHA-256。\n\n'
        '本次导出读取已保存数据，未重新查询或逐条访问下载链接。\n',
        encoding='utf-8',
    )
    manifest['files'] = [
        {'path': path.relative_to(destination).as_posix(), 'size': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in sorted(destination.rglob('*')) if path.is_file()
    ]
    (destination / 'export-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return manifest


if __name__ == '__main__':
    metadata = json.loads(Path('export-source.json').read_text(encoding='utf-8'))
    report = export_data(Path('/tmp/xrom-diagnose'), Path('/tmp/xrom-export'), metadata)
    print(json.dumps({key: report[key] for key in ('source_main_sha', 'database_integrity', 'status_counts', 'resolved_records', 'resolved_with_url', 'resolved_by_type')}, ensure_ascii=False))
