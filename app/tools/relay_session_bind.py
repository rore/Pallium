"""Record the host profile on old Relay sessions, from a reviewed list of exact endpoints.

The list is JSON: [{"endpoint_id", "runtime", "session_ref", "scope_generation",
"session_namespace"}, ...]. All entries are written or none, and a repeated run changes
nothing. Without --apply the same checks run and nothing is written.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from typing import Sequence

from sqlalchemy.exc import SQLAlchemyError

from core.relay import RelayConflictError
from storage.sqlite import SQLiteStorageProvider


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relay_session_bind", description=__doc__)
    parser.add_argument("list", type=Path)
    parser.add_argument("--db-url", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        entries = json.loads(args.list.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise ValueError("the list must be a JSON array")
        storage = SQLiteStorageProvider.open_relay_maintenance(args.db_url)
        try:
            changed = storage.relay_bind_sessions(entries, check_only=not args.apply)
        finally:
            storage.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error, SQLAlchemyError, RelayConflictError) as exc:
        print(f"refusing, nothing changed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"entries": len(entries), "changed" if args.apply else "would_change": changed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
