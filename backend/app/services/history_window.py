# backend/app/services/history_window.py

"""
Reports how much price history a risk estimate really used
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

import pandas as pd


@dataclass(frozen=True)
class HistoryWindow:
    """How much price history the estimate used, and which symbols shortened it"""
    days_requested: int
    days_used: int
    start_date: str
    # Symbols with too few prices for the requested window, newest first:
    # [{"symbol": "HONA", "first_date": "2026-06-15"}, ...]
    short_symbols: List[Dict[str, str]]


def describe_history(
    prices: pd.DataFrame,
    window: pd.DataFrame,
    symbols: List[str],
    lookback_days: int,
) -> HistoryWindow:
    """
    Only days where every symbol has a price are used, so one recently listed
    stock shortens the window for the whole portfolio.

    Args:
        prices: All loaded prices (index=dates, columns=symbols)
        window: The part of prices the estimate was calculated from
        symbols: Portfolio symbols
        lookback_days: Days of history the user asked for
    """
    prices = prices[symbols].sort_index()
    used = window[symbols].sort_index().ffill().dropna()

    # A symbol is short if its first price comes after the window should have started.
    # Checking the first price means a missing day in an older stock doesn't count.
    first_dates = {s: prices[s].first_valid_index() for s in symbols}
    short = [s for s in symbols if len(prices.loc[first_dates[s]:]) < lookback_days]
    short.sort(key=lambda s: first_dates[s], reverse=True)

    return HistoryWindow(
        days_requested=lookback_days,
        days_used=len(used),
        start_date=str(used.index[0]),
        short_symbols=[{"symbol": s, "first_date": str(first_dates[s])} for s in short],
    )
