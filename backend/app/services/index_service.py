# backend/app/services/index_service.py
"""
Keeps the company list in line with the S&P 500 and the Nasdaq-100.

Members are added and marked. Companies are never deleted: one that leaves an index
only loses its mark, and one that stopped trading is hidden (is_active = False).
"""

from __future__ import annotations

import datetime as dt
import io
import statistics
from dataclasses import dataclass, field

import pandas as pd
import requests
from sqlalchemy import inspect, text

from backend.app.db import db
from backend.app.models import Company, Price
from backend.app.services.price_update_service import (
    HISTORY_START,
    STALE_AFTER_DAYS,
    fetch_history,
    last_complete_day,
    price_rows,
    split_not_applied,
    stored_history,
)

# A stock in neither index is hidden when its last price is this many days older
# than the newest price in the database.
STOPPED_AFTER_DAYS = 14

# The Nasdaq-100 table uses ICB sector names; the rest of the database uses GICS.
ICB_TO_GICS = {
    "Technology": "Information Technology",
    "Telecommunications": "Communication Services",
    "Basic Materials": "Materials",
}


@dataclass(frozen=True)
class Index:
    name: str
    column: str                 # Company column that marks membership
    wikipedia_page: str
    wikipedia_columns: tuple    # start of the symbol, name, sector and industry headers
    slickcharts_page: str
    size_range: tuple           # fewer or more members than this means a broken page


INDEXES = (
    Index(
        "S&P 500", "in_sp500",
        "List_of_S%26P_500_companies", ("Symbol", "Security", "GICS Sector", "GICS Sub-Industry"),
        "sp500", (490, 515),
    ),
    Index(
        "Nasdaq-100", "in_nasdaq100",
        "List_of_NASDAQ-100_companies", ("Ticker", "Company", "ICB Industry", "ICB Subsector"),
        "nasdaq100", (95, 110),
    ),
)


@dataclass(frozen=True)
class Member:
    symbol: str
    name: str
    sector: str
    industry: str


@dataclass
class IndexRefreshResult:
    joined: dict[str, list[str]] = field(default_factory=dict)    # index name -> newly marked
    left: dict[str, list[str]] = field(default_factory=dict)      # index name -> mark removed
    skipped: dict[str, str] = field(default_factory=dict)         # index name -> why unchanged
    added: list[tuple[str, int, dt.date]] = field(default_factory=list)  # symbol, prices, first date
    not_added: list[tuple[str, str]] = field(default_factory=list)
    hidden: list[tuple[str, dt.date]] = field(default_factory=list)      # symbol, last price date
    stopped_members: list[tuple[str, dt.date]] = field(default_factory=list)
    possible_renames: list[tuple[str, str]] = field(default_factory=list)  # old, new


# ----------------------------
# Reading the index lists
# ----------------------------
def _normalize(symbol) -> str:
    """Share classes are stored with a dot (BRK.B)."""
    return str(symbol).strip().upper().replace("-", ".").replace("/", ".")


def _read_table(url: str, symbol_column: str) -> pd.DataFrame:
    response = requests.get(url, headers={"User-Agent": "risk-engine-index-refresh/1.0"}, timeout=30)
    response.raise_for_status()
    for table in pd.read_html(io.StringIO(response.text), flavor="lxml", keep_default_na=False):
        if symbol_column in table.columns and len(table) > 50:
            return table
    raise ValueError(f"no table with a '{symbol_column}' column at {url}")


def fetch_members(index: Index) -> dict[str, Member]:
    """
    Returns {symbol: Member}. Raises ValueError unless Wikipedia and Slickcharts list
    exactly the same symbols and the number of them is plausible.
    """
    table = _read_table(f"https://en.wikipedia.org/wiki/{index.wikipedia_page}", index.wikipedia_columns[0])
    # Headers can carry footnote markers, e.g. "ICB Industry[2]"
    columns = [next(c for c in table.columns if str(c).startswith(h)) for h in index.wikipedia_columns]

    members = {}
    for symbol, name, sector, industry in table[columns].itertuples(index=False):
        symbol = _normalize(symbol)
        members[symbol] = Member(symbol, str(name), ICB_TO_GICS.get(sector, sector), str(industry))

    check = _read_table(f"https://www.slickcharts.com/{index.slickcharts_page}", "Symbol")
    difference = members.keys() ^ {_normalize(s) for s in check["Symbol"]}
    if difference:
        raise ValueError(f"the two sources disagree on {', '.join(sorted(difference)[:10])}")

    low, high = index.size_range
    if not low <= len(members) <= high:
        raise ValueError(f"{len(members)} members, expected {low} to {high}")
    return members


# ----------------------------
# Database
# ----------------------------
def missing_columns() -> list[str]:
    existing = {c["name"] for c in inspect(db.engine).get_columns("companies")}
    return [i.column for i in INDEXES if i.column not in existing]


def add_missing_columns() -> None:
    """create_all() does not change existing tables, so older databases need this once."""
    for column in missing_columns():
        db.session.execute(text(f"ALTER TABLE companies ADD COLUMN {column} BOOLEAN NOT NULL DEFAULT 0"))
    db.session.commit()


def _marked(index: Index) -> set[str]:
    if index.column in missing_columns():
        return set()
    rows = db.session.query(Company.symbol).filter(getattr(Company, index.column).is_(True))
    return {s for (s,) in rows}


def _download_new(symbol: str) -> pd.DataFrame:
    """Full history of a stock that is not in the database yet; raises if it is unusable."""
    end_date = last_complete_day()
    prices = fetch_history(symbol, HISTORY_START, end_date)
    if prices.empty:
        raise ValueError("Yahoo returned no prices")
    if (end_date - prices["date"].iloc[-1]).days > STALE_AFTER_DAYS:
        raise ValueError(f"last Yahoo price is from {prices['date'].iloc[-1]}")
    unapplied = split_not_applied(prices)
    if unapplied:
        raise ValueError(f"split of {unapplied} not yet applied by Yahoo")
    return prices


def _add_company(member: Member, prices: pd.DataFrame) -> None:
    """Stores a company together with its prices; neither is stored without the other."""
    db.session.add(Company(
        symbol=member.symbol,
        shortname=member.name,
        longname=member.name,
        sector=member.sector,
        industry=member.industry,
        is_active=True,
    ))
    db.session.flush()
    db.session.bulk_save_objects(price_rows(member.symbol, prices))
    db.session.commit()


def _same_prices(old: str, new_prices: pd.DataFrame) -> bool:
    """True when a stock's last closes equal a new one's, i.e. it was probably renamed."""
    stored = stored_history(old)
    recent = {d: stored[d] for d in sorted(stored)[-60:]}
    ratios = [recent[d] / c for d, c in zip(new_prices["date"], new_prices["close"]) if d in recent]
    return len(ratios) >= 20 and abs(statistics.median(ratios) - 1) < 0.001


def refresh_indexes(*, write: bool = False) -> IndexRefreshResult:
    """
    Updates membership marks, adds new members and hides stocks that stopped trading.
    An index whose sources fail or disagree is left exactly as it was.
    With write=False nothing is changed; the result shows what would happen.
    """
    result = IndexRefreshResult()
    companies = dict(db.session.query(Company.symbol, Company.is_active))
    # Read before adding anything: if price refreshes have been failing, new stocks
    # would otherwise make every older one look as if it had stopped trading.
    last_price = dict(db.session.query(Price.symbol, db.func.max(Price.date)).group_by(Price.symbol))
    known: dict[str, Member] = {}
    marks: dict[str, set[str]] = {}

    for index in INDEXES:
        marks[index.name] = before = _marked(index)
        try:
            members = fetch_members(index)
        except Exception as e:
            result.skipped[index.name] = str(e) or repr(e)
            continue
        known = {**members, **known}    # the S&P 500 comes first, so its GICS names win
        marks[index.name] = set(members)
        result.joined[index.name] = sorted(members.keys() - before)
        result.left[index.name] = sorted(before - members.keys())

    # New members, each with its price history
    new_prices: dict[str, pd.DataFrame] = {}
    for symbol in sorted(known.keys() - companies.keys()):
        try:
            prices = _download_new(symbol)
            if write:
                _add_company(known[symbol], prices)
            new_prices[symbol] = prices
            result.added.append((symbol, len(prices), prices["date"].iloc[0]))
        except Exception as e:
            db.session.rollback()
            result.not_added.append((symbol, str(e) or repr(e)))

    # Stocks that stopped trading
    members_now = set().union(*marks.values())
    cutoff = max(last_price.values(), default=last_complete_day()) - dt.timedelta(days=STOPPED_AFTER_DAYS)
    for symbol, active in sorted(companies.items()):
        stopped = symbol in last_price and last_price[symbol] < cutoff
        if stopped and symbol in members_now:
            result.stopped_members.append((symbol, last_price[symbol]))
        elif stopped and active and not result.skipped:    # needs both lists to be sure
            result.hidden.append((symbol, last_price[symbol]))

    # A stock that left or stopped may be back under the ticker of a member just added
    gone = {s for left in result.left.values() for s in left} | {s for s, _ in result.hidden}
    result.possible_renames = [
        (old, new)
        for old in sorted(gone - members_now)
        for new, prices in new_prices.items()
        if _same_prices(old, prices)
    ]

    if write:
        _save_marks(result, marks)
    return result


def _save_marks(result: IndexRefreshResult, marks: dict[str, set[str]]) -> None:
    hidden = {s for s, _ in result.hidden}
    try:
        for company in Company.query.all():
            for index in INDEXES:
                if index.name not in result.skipped:
                    setattr(company, index.column, company.symbol in marks[index.name])
            if company.symbol in hidden:
                company.is_active = False
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
