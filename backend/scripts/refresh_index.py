# backend/scripts/refresh_index.py
"""
Updates which companies are in the S&P 500 and the Nasdaq-100, and adds new members
with their price history. Nothing is ever deleted.

Report only (changes nothing):
    python -m backend.scripts.refresh_index
Apply:
    python -m backend.scripts.refresh_index --write
The first run on an older database adds the two index columns and needs a backup folder:
    python -m backend.scripts.refresh_index --write --backup-dir <folder>
"""

from __future__ import annotations

import argparse
from pathlib import Path

from backend.app import create_app
from backend.app.services.index_service import add_missing_columns, missing_columns, refresh_indexes
from backend.scripts.repair_prices import backup_database


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh index membership.")
    parser.add_argument("--write", action="store_true", help="apply changes (default: report only)")
    parser.add_argument("--backup-dir", type=Path, help="back up the database into this folder first")
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        if args.write:
            if missing_columns() and args.backup_dir is None:
                parser.error("this database has no index columns yet; the first --write needs --backup-dir")
            if args.backup_dir:
                print(f"Backup written to {backup_database(args.backup_dir, label='index')}")
            add_missing_columns()

        result = refresh_indexes(write=args.write)

    print(f"\n=== {'INDEX REFRESH' if args.write else 'REPORT ONLY, nothing changed'} ===")
    for name, symbols in result.joined.items():
        print(f"{name}: {len(symbols)} joined, {len(result.left[name])} left")
        if 0 < len(symbols) <= 60:
            print(f"  joined: {', '.join(symbols)}")
        if result.left[name]:
            print(f"  left: {', '.join(result.left[name])}")
    for name, reason in result.skipped.items():
        print(f"{name}: NOT CHANGED, {reason}")

    print(f"\nCompanies added ({len(result.added)}):")
    for symbol, count, first in result.added:
        print(f"  {symbol}: {count} prices from {first}")
    for title, rows in (
        ("Hidden, stopped trading (symbol, last price)", result.hidden),
        ("CHECK: index member without recent prices", result.stopped_members),
        ("CHECK: possible rename (old, new)", result.possible_renames),
        ("NOT ADDED", result.not_added),
    ):
        if rows:
            print(f"\n{title} ({len(rows)}):")
            for row in rows:
                print("  " + ", ".join(str(v) for v in row))

    if result.skipped or result.not_added:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
