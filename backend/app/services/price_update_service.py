# backend/app/services/price_update_service.py

from __future__ import annotations

import datetime as dt
import math
import time
from dataclasses import dataclass, field
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from backend.app.db import db
from backend.app.models import Company, Price

# Prices are split-adjusted but NOT dividend-adjusted (yfinance auto_adjust=False).
# A past close therefore only changes when Yahoo rewrites history (split, spin-off).

# A new symbol gets its prices from this date on, like the rest of the database.
HISTORY_START = dt.date(2021, 1, 11)
# How far a stored close may differ from Yahoo's close for the same date.
PRICE_TOLERANCE = 0.005
# Each refresh re-checks this many calendar days before the last stored one, so a
# split that Yahoo lists or applies a few days late is still noticed.
OVERLAP_DAYS = 14
# No new price for longer than this (weekends and holidays are shorter) means stale.
STALE_AFTER_DAYS = 7
# A replacement download must contain at least this share of the dates already stored.
MIN_COVERAGE = 0.99
# A step larger than this between stored and downloaded prices is reported as a break.
BREAK_THRESHOLD = 0.02


@dataclass(frozen=True)
class PriceUpdateResult:
    symbols_total: int
    symbols_updated: int
    rows_inserted: int
    symbols_skipped_up_to_date: int
    symbols_failed: int
    stopped_early: bool
    errors: list[dict]
    replaced: list[str] = field(default_factory=list)   # history re-downloaded
    stale: list[str] = field(default_factory=list)      # Yahoo has no recent prices
    rejected: list[dict] = field(default_factory=list)  # replacement failed a safety check


@dataclass(frozen=True)
class ReplaceResult:
    symbol: str
    ok: bool
    reason: str = ""
    rows: int = 0
    dropped: int = 0                # stored dates Yahoo does not have
    breaks: tuple = ()              # (date, size) where the stored history was inconsistent


def last_complete_day() -> dt.date:
    """Latest date whose US session is over; today's price is not a close until then."""
    now = dt.datetime.now(ZoneInfo("America/New_York"))
    return now.date() if now.hour >= 17 else now.date() - dt.timedelta(days=1)


def fetch_history(symbol: str, start_date: dt.date, end_date: dt.date) -> pd.DataFrame:
    """
    Returns DataFrame with columns: date, close, split, for [start_date, end_date].
    `split` is Yahoo's split factor on that date, 0 when there is none.
    """
    # Yahoo writes share classes with a dash (BRK.B -> BRK-B); end is exclusive.
    hist = yf.Ticker(symbol.replace(".", "-")).history(
        start=start_date.strftime("%Y-%m-%d"),
        end=(end_date + dt.timedelta(days=1)).strftime("%Y-%m-%d"),
        auto_adjust=False,
        raise_errors=False,
    )

    if hist is None or hist.empty:
        return pd.DataFrame(columns=["date", "close", "split"])

    df = pd.DataFrame({
        # Index may be timezone-aware; keep the plain exchange date
        "date": pd.to_datetime(hist.index).tz_localize(None).date,
        "close": pd.to_numeric(hist["Close"], errors="coerce").to_numpy(),
        "split": hist["Stock Splits"].fillna(0).to_numpy() if "Stock Splits" in hist else 0.0,
    })
    df = df[(df["close"] > 0) & (df["date"] >= start_date) & (df["date"] <= end_date)]
    # Yahoo can list the latest day twice
    return df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)


def stored_history(symbol: str, since: dt.date = dt.date.min) -> dict[dt.date, float]:
    rows = (
        db.session.query(Price.date, Price.close)
        .filter(Price.symbol == symbol, Price.date >= since)
        .all()
    )
    return {d: float(c) for d, c in rows}


def price_rows(symbol: str, df: pd.DataFrame) -> list[Price]:
    return [
        Price(symbol=symbol, date=d, close=float(c), source="yfinance")
        for d, c in zip(df["date"], df["close"])
    ]


def split_not_applied(fresh: pd.DataFrame) -> Optional[dt.date]:
    """
    Returns the date of a listed split that the downloaded prices still show as a jump.
    Factors under 1.5 are skipped: they are too close to a possible real daily move.
    """
    for i in range(1, len(fresh)):
        factor = float(fresh["split"].iloc[i])
        if factor <= 0 or abs(math.log(factor)) < math.log(1.5):
            continue
        move = math.log(fresh["close"].iloc[i] / fresh["close"].iloc[i - 1])
        # Closer to the unadjusted jump (1 / factor) than to no jump at all
        if abs(move + math.log(factor)) < abs(move):
            return fresh["date"].iloc[i]
    return None


def download_problem(stored: dict[dt.date, float], fresh: pd.DataFrame) -> str:
    """Why a download must not replace the stored history; empty when it is safe."""
    if not stored:
        return "nothing stored"
    if fresh.empty:
        return "Yahoo returned no data"

    fresh_dates = set(fresh["date"])
    coverage = len(fresh_dates & stored.keys()) / len(stored)
    if coverage < MIN_COVERAGE:
        return f"download covers only {coverage:.1%} of stored dates"
    if max(fresh_dates) < max(stored):
        return "download ends before the stored history does"

    unapplied = split_not_applied(fresh)
    if unapplied:
        return f"split of {unapplied} not yet applied by Yahoo"
    return ""


def _find_breaks(stored: dict[dt.date, float], fresh: pd.DataFrame) -> tuple:
    """Dates where stored/downloaded price ratio steps, i.e. the stored series changes basis."""
    pairs = [(d, stored[d] / c) for d, c in zip(fresh["date"], fresh["close"]) if d in stored]
    return tuple(
        (d, round(ratio / prev, 3))
        for (_, prev), (d, ratio) in zip(pairs, pairs[1:])
        if abs(ratio / prev - 1) > BREAK_THRESHOLD
    )


def replace_history(symbol: str, *, write: bool = True) -> ReplaceResult:
    """
    Re-downloads a symbol's whole stored range and swaps it in, only if it passes
    the safety checks. Nothing is changed when a check fails or when write=False.
    """
    stored = stored_history(symbol)
    if not stored:
        return ReplaceResult(symbol, False, "nothing stored")

    fresh = fetch_history(symbol, min(stored), last_complete_day())
    problem = download_problem(stored, fresh)
    if problem:
        return ReplaceResult(symbol, False, problem)

    result = ReplaceResult(
        symbol,
        True,
        rows=len(fresh),
        dropped=len(stored.keys() - set(fresh["date"])),
        breaks=_find_breaks(stored, fresh),
    )

    if write:
        # One transaction: if the insert fails, the old rows stay
        try:
            Price.query.filter(Price.symbol == symbol).delete(synchronize_session=False)
            db.session.bulk_save_objects(price_rows(symbol, fresh))
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    return result


def update_prices(
    *,
    symbols: Optional[list[str]] = None,
    pause_seconds: float = 0.10,
    max_symbols: Optional[int] = None,
    verbose: bool = True,
) -> PriceUpdateResult:
    """
    Updates DB prices from the last known date per symbol up to the last finished session.

    - If symbols is None: uses every active company in the DB.
    - Downloads from OVERLAP_DAYS before the last stored date and compares those closes
      with the stored ones before adding anything.
    - If any differ, or Yahoo lists a split in the new days, the symbol's whole
      history is re-downloaded and replaced (see replace_history for the checks).
    - Prices come from Yahoo Finance via yfinance.
    """
    end_date = last_complete_day()

    if symbols is None:
        symbols = [s for (s,) in db.session.query(Company.symbol).filter(Company.is_active.is_(True))]

    symbols = [str(s).strip().upper() for s in symbols if s and str(s).strip()]
    symbols = sorted(set(symbols))

    if max_symbols is not None:
        symbols = symbols[: int(max_symbols)]

    if not symbols:
        raise ValueError("No symbols to update")

    # Get last date per symbol in one query
    last_map: dict[str, dt.date] = dict(
        db.session.query(Price.symbol, db.func.max(Price.date))
        .filter(Price.symbol.in_(symbols))
        .group_by(Price.symbol)
        .all()
    )

    inserted_total = 0
    updated_syms = 0
    skipped_up_to_date = 0
    failed = 0
    stopped_early = False
    errors: list[dict] = []
    replaced: list[str] = []
    stale: list[str] = []
    rejected: list[dict] = []

    for idx, sym in enumerate(symbols, start=1):
        last_date = last_map.get(sym)
        if last_date is None:
            # symbol exists but no prices yet
            start_date = HISTORY_START
        else:
            start_date = last_date - dt.timedelta(days=OVERLAP_DAYS)

        if verbose:
            print(f"[{idx}/{len(symbols)}] {sym}: checking {start_date} -> {end_date} ...", flush=True)

        try:
            df = fetch_history(sym, start_date, end_date)

            if last_date is not None:
                stored = stored_history(sym, since=start_date)
                overlap = [(stored[d], c) for d, c in zip(df["date"], df["close"]) if d in stored]
                df = df[df["date"] > last_date]
                days_behind = (end_date - last_date).days

                if not overlap or (df.empty and days_behind > STALE_AFTER_DAYS):
                    # Delisted, renamed or a failed request: leave the data alone
                    stale.append(sym)
                    if verbose:
                        print(f"    {sym}: STALE, no recent Yahoo prices (last stored {last_date}).")
                    continue

                history_changed = any(abs(ours / yahoo - 1) > PRICE_TOLERANCE for ours, yahoo in overlap)
                new_split = (~df["split"].isin([0, 1])).any()

                if history_changed or new_split:
                    result = replace_history(sym)
                    if result.ok:
                        replaced.append(sym)
                        inserted_total += result.rows
                        updated_syms += 1
                        if verbose:
                            print(f"    {sym}: history replaced ({result.rows} rows).")
                    else:
                        # Add nothing either, so the next run checks again
                        rejected.append({"symbol": sym, "reason": result.reason})
                        if verbose:
                            print(f"    {sym}: NOT CHANGED, {result.reason}.")
                    continue

            if df.empty:
                # nothing new (weekends / holidays / already current)
                skipped_up_to_date += 1
                if verbose:
                    print(f"    {sym}: no new rows.")
                continue

            db.session.bulk_save_objects(price_rows(sym, df))
            db.session.commit()

            inserted_total += len(df)
            updated_syms += 1

            if verbose:
                print(f"    {sym}: inserted {len(df)} rows (latest={df['date'].iloc[-1]}).")

        except Exception as e:
            failed += 1
            db.session.rollback()
            errors.append({"symbol": sym, "error": repr(e)})
            if verbose:
                print(f"    {sym}: FAILED ({repr(e)})")

        finally:
            time.sleep(max(0.0, float(pause_seconds)))

    return PriceUpdateResult(
        symbols_total=len(symbols),
        symbols_updated=updated_syms,
        rows_inserted=inserted_total,
        symbols_skipped_up_to_date=skipped_up_to_date,
        symbols_failed=failed,
        stopped_early=stopped_early,
        errors=errors,
        replaced=replaced,
        stale=stale,
        rejected=rejected,
    )
