# -*- coding: utf-8 -*-
"""透過 docker exec 初始化 PostgreSQL automation / risk schema（不動既有表）。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
CONTAINER = "thesis-recovery-db-1"


def run_psql(sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker", "exec", "-i", CONTAINER,
            "psql", "-U", "thesis", "-d", "thesis_recovery",
            "-v", "ON_ERROR_STOP=1",
        ],
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )


def main() -> int:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    proc = run_psql(sql)
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr)
        return proc.returncode
    print(proc.stdout.strip() or "Schema initialized.")
    check = run_psql(
        "SELECT schemaname, tablename FROM pg_tables "
        "WHERE schemaname IN ('automation','risk') ORDER BY 1,2;"
    )
    print(check.stdout.strip())
    return check.returncode


if __name__ == "__main__":
    raise SystemExit(main())
