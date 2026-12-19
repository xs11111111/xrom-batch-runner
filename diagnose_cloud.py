"""Inspect a decrypted batch snapshot without making API requests."""
from __future__ import annotations

import ast
import collections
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


def inspect(root: Path) -> dict:
    db = root / "all_targets_queue.db"
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as con:
        con.row_factory = sqlite3.Row
        statuses = dict(con.execute("SELECT link_status, COUNT(*) FROM tasks GROUP BY link_status"))
        errors = con.execute("SELECT error, COUNT(*) AS n FROM tasks WHERE link_status='failed' GROUP BY error ORDER BY n DESC LIMIT 1000").fetchall()
        grouped = collections.Counter()
        for row in errors:
            grouped[safe_error(row["error"])] += row["n"]
        columns = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
        fields = [k for k in ("id", "task_type", "brand", "type_name", "fetched_at", "error") if k in columns]
        recent = [dict(row) for row in con.execute(f"SELECT {','.join(fields)} FROM tasks WHERE link_status='failed' ORDER BY fetched_at DESC, id DESC LIMIT 12")]
        for row in recent:
            if "error" in row:
                row["error"] = safe_error(row["error"])
    sources = {}
    for name in ("xrom_batch_standalone.py", "xrom_cli.py"):
        source = (root / name).read_text(encoding="utf-8")
        tree = ast.parse(source)
        sources[name] = {
            "functions": [node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))],
            "logging_lines": [safe_error(line.strip()) for line in source.splitlines() if any(word in line for word in ("print(", "add_argument(", "except ", "write_text(", "last_err ="))],
        }
    return {"status_counts": statuses, "failed_errors": grouped.most_common(20), "recent_failed": recent, "sources": sources}


if __name__ == "__main__":
    report = inspect(Path("/tmp/xrom-diagnose"))
    output = json.dumps(report, ensure_ascii=False, indent=2)
    Path("diagnostic-report.json").write_text(output, encoding="utf-8")
    print(output)
