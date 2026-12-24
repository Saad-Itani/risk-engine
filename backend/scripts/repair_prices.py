# backend/scripts/repair_prices.py
"""
One-off repair: replace every symbol's price history with a fresh split-adjusted
download, so the whole table has one consistent basis.

Report only (changes nothing):
    python -m backend.scripts.repair_prices
Apply, after backing up the database into a folder of your choice:
    python -m backend.scripts.repair_prices --write --backup-dir <folder>

Symbols whose download fails a safety check keep their old data.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sqlite3
import statistics
import time
from pathlib import Path

from backend.app import create_app
from backend.app.db import db
from backend.app.models import Company, Price
from backend.app.services.price_update_service import (
    MIN_COVERAGE,
    fetch_history,
    price_rows,
    replace_history,
    stored_history,
)

# Tickers that changed name: old -> (new, new company name or None to keep it)
RENAMES = {
    "MMC": ("MRSH", None),
    "BK": ("BNY", None),
    "PSKY": ("SKYD", "Skydance Corporation"),
    "EQR": ("VMRK", "Vivmark Residential"),
}


def backup_database(backup_dir: Path) -> Path:
    """Copies the SQLite file with its backup API (safe while the app is running)."""
    source_path = Path(db.engine.url.database)
    backup_dir.mkdir(parents=True, exist_ok=True)
    target_path = backup_dir / f"{source_path.stem}-before-repair-{dt.datetime.now():%Y%m%d-%H%M%S}.db"
    if target_path.exists():
        raise SystemExit(f"Backup already exists, not overwriting: {target_path}")

    source = sqlite3.connect(source_path)
    target = sqlite3.connect(target_path)
    try:
        source.backup(target)
        count = "select count(*) from prices"
        if source.execute(count).fetchone() != target.execute(count).fetchone():
            raise SystemExit("Backup row count differs from the database; nothing was changed.")
    finally:
        source.close()
        target.close()
    return target_path


def rename_symbol(old: str, new: str, new_name: str | None, *, write: bool) -> str:
    """Moves a company to its new ticker with the history Yahoo holds under that ticker."""
    company = db.session.get(Company, old)
    if company is None:
        return "skipped, old ticker not in database"
    if db.session.get(Company, new) is not None:
        return "skipped, new ticker already in database"

    stored = stored_history(old)
    if not stored:
        return "skipped, nothing stored"
    fresh = fetch_history(new, min(stored), dt.date.today())
    closes = dict(zip(fresh["date"], fresh["close"]))

    coverage = len(closes.keys() & stored.keys()) / len(stored)
    if coverage < MIN_COVERAGE:
        return f"skipped, new ticker covers only {coverage:.1%} of stored dates"
    # Same company? Recent stored prices must match the new ticker's.
    recent = [d for d in sorted(stored) if d in closes][-60:]
    typical = statistics.median(stored[d] / closes[d] for d in recent)
    if abs(typical - 1) > 0.01:
        return f"skipped, recent prices differ (x{typical:.3f}), may be a different company"

    if write:
        try:
            db.session.add(Company(
                symbol=new,
                shortname=new_name or company.shortname,
                longname=new_name or company.longname,
                sector=company.sector,
                industry=company.industry,
                is_active=company.is_active,
            ))
            Price.query.filter(Price.symbol == old).delete(synchronize_session=False)
            db.session.bulk_save_objects(price_rows(new, fresh))
            db.session.delete(company)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    return f"{'renamed' if write else 'would rename'}, {len(fresh)} rows"


def main() -> None:
    parser = argparse.ArgumentParser(description="Repair stored price histories.")
    parser.add_argument("--write", action="store_true", help="apply changes (default: report only)")
    parser.add_argument("--backup-dir", type=Path, help="required with --write")
    parser.add_argument("--symbols", nargs="+", help="limit to these symbols")
    parser.add_argument("--pause", type=float, default=0.10, help="seconds between requests")
    args = parser.parse_args()

    if args.write and args.backup_dir is None:
        parser.error("--write requires --backup-dir")

    app = create_app()
    with app.app_context():
        if args.write:
            print(f"Backup written to {backup_database(args.backup_dir)}")

        symbols = sorted(c.symbol for c in Company.query.all())
        if args.symbols:
            wanted = {s.upper() for s in args.symbols}
            symbols = [s for s in symbols if s in wanted]

        verb = "replaced" if args.write else "would replace"
        done, broken, kept, renames, failures = [], [], [], [], []

        for idx, sym in enumerate(symbols, start=1):
            print(f"[{idx}/{len(symbols)}] {sym}", flush=True)
            try:
                if sym in RENAMES:
                    new, new_name = RENAMES[sym]
                    renames.append(f"{sym} -> {new}: {rename_symbol(sym, new, new_name, write=args.write)}")
                else:
                    result = replace_history(sym, write=args.write)
                    if not result.ok:
                        kept.append((sym, result.reason))
                    else:
                        done.append(result)
                        if result.breaks:
                            broken.append(result)
            except Exception as e:
                db.session.rollback()
                failures.append((sym, repr(e)))
            time.sleep(max(0.0, args.pause))

        print(f"\n=== {'REPAIR' if args.write else 'REPORT ONLY, nothing changed'} ===")
        print(f"{verb}: {len(done)} symbols, {sum(r.rows for r in done)} rows")
        print(f"stored dates Yahoo does not have (dropped): {sum(r.dropped for r in done)}")

        print(f"\nHistories with a break in them ({len(broken)}):")
        for r in broken:
            shown = ", ".join(f"{d} x{size}" for d, size in r.breaks[:4])
            more = f" (+{len(r.breaks) - 4} more)" if len(r.breaks) > 4 else ""
            print(f"  {r.symbol}: {shown}{more}")

        print(f"\nRenames ({len(renames)}):")
        for line in renames:
            print(f"  {line}")

        print(f"\nKept as they are ({len(kept)}):")
        for sym, reason in kept:
            print(f"  {sym}: {reason}")

        if failures:
            print(f"\nFAILED ({len(failures)}):")
            for sym, error in failures:
                print(f"  {sym}: {error}")
            raise SystemExit(1)


if __name__ == "__main__":
    main()
