"""
Historical price fetcher with SQLite cache.

Uses yfinance to pull adjusted closing prices, caches them in the DB so
repeated runs are fast and don't hammer the API.
"""

import sqlite3
import warnings
from datetime import date, timedelta
from typing import Optional

import pandas as pd
import yfinance as yf

warnings.filterwarnings("ignore", category=FutureWarning)

BENCHMARK_SYMBOL = "SPY"


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def _cached_price(conn: sqlite3.Connection, symbol: str, d: date) -> Optional[float]:
    row = conn.execute(
        "SELECT close_price FROM prices WHERE symbol=? AND date=?",
        (symbol, d.isoformat()),
    ).fetchone()
    return row[0] if row else None


def _insert_prices(conn: sqlite3.Connection, symbol: str, series: pd.Series) -> None:
    """Bulk-insert a date-indexed price series into the cache."""
    rows = [
        (symbol, str(d.date()) if hasattr(d, "date") else str(d), float(v))
        for d, v in series.items()
        if pd.notna(v)
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO prices (symbol, date, close_price) VALUES (?,?,?)",
        rows,
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Core fetch functions
# ---------------------------------------------------------------------------

def fetch_prices_bulk(
    symbols: list[str],
    start: date,
    end: date,
    conn: sqlite3.Connection,
    progress: bool = False,
) -> None:
    """Download adjusted close prices for all symbols and cache them."""
    if not symbols:
        return

    start_str = start.isoformat()
    end_str = (end + timedelta(days=1)).isoformat()  # yfinance end is exclusive

    # Split into batches of 50 to avoid yfinance rate limits
    batch_size = 50
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            raw = yf.download(
                tickers=batch,
                start=start_str,
                end=end_str,
                auto_adjust=True,
                progress=progress,
                threads=True,
            )
            if raw.empty:
                continue

            # yfinance returns MultiIndex columns when multiple tickers
            if isinstance(raw.columns, pd.MultiIndex):
                close = raw["Close"]
            else:
                close = raw[["Close"]]
                close.columns = batch[:1]

            for sym in close.columns:
                series = close[sym].dropna()
                if not series.empty:
                    _insert_prices(conn, sym, series)
        except Exception as e:
            # Don't abort entire run if one batch fails
            print(f"  [warn] price fetch failed for batch starting at {batch[0]}: {e}")


def get_price(
    conn: sqlite3.Connection,
    symbol: str,
    target_date: date,
    allow_stale_days: int = 5,
) -> Optional[float]:
    """
    Return the closing price for symbol on or before target_date.

    1. First tries the immediate lookback window (allow_stale_days) for weekend/
       holiday gaps.
    2. If not found, falls back to the most recent cached price for that symbol
       at any prior date — this handles delisted stocks that have no recent data.
    """
    for offset in range(allow_stale_days + 1):
        d = target_date - timedelta(days=offset)
        price = _cached_price(conn, symbol, d)
        if price is not None:
            return price

    # Fallback: last known price for this symbol before target_date
    row = conn.execute(
        "SELECT close_price FROM prices WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 1",
        (symbol, target_date.isoformat()),
    ).fetchone()
    return row[0] if row else None


def get_prices_on_date(
    conn: sqlite3.Connection,
    symbols: list[str],
    target_date: date,
) -> dict[str, Optional[float]]:
    """Return {symbol: price} for all symbols on a given date."""
    return {sym: get_price(conn, sym, target_date) for sym in symbols}


def seed_prices_from_transactions(conn: sqlite3.Connection) -> int:
    """
    Seed the price cache using transaction Buy/Sell prices from the transactions table.

    For every Buy or Sell row that has both a price and an activity_date, we insert
    that price into the cache if no cached price already exists for that symbol+date.
    This ensures delisted stocks (TWTR, APHA, SSPK, etc.) have at least one price
    point on the date they were last traded.

    Returns the number of new price records inserted.
    """
    rows = conn.execute(
        """SELECT instrument, activity_date, price
           FROM transactions
           WHERE trans_code IN ('Buy','Sell')
             AND instrument IS NOT NULL AND instrument != ''
             AND price IS NOT NULL AND price > 0
             AND activity_date IS NOT NULL"""
    ).fetchall()

    inserted = 0
    for symbol, date_str, price in rows:
        try:
            conn.execute(
                "INSERT OR IGNORE INTO prices (symbol, date, close_price) VALUES (?,?,?)",
                (symbol, date_str, price),
            )
            if conn.execute("SELECT changes()").fetchone()[0]:
                inserted += 1
        except Exception:
            pass
    conn.commit()
    return inserted


def ensure_prices_loaded(
    symbols: list[str],
    start: date,
    end: date,
    conn: sqlite3.Connection,
) -> None:
    """
    Check which symbols are missing price data and fetch them.

    Only fetches if needed — if a symbol already has any cached data in the
    date range it's considered covered (avoids re-downloading on every run).
    """
    if not symbols:
        return

    # Find symbols with no cached data at all in the range
    placeholders = ",".join("?" * len(symbols))
    cached = conn.execute(
        f"""SELECT DISTINCT symbol FROM prices
            WHERE symbol IN ({placeholders})
              AND date >= ? AND date <= ?""",
        symbols + [start.isoformat(), end.isoformat()],
    ).fetchall()
    cached_syms = {row[0] for row in cached}

    missing = [s for s in symbols if s not in cached_syms]
    if missing:
        fetch_prices_bulk(missing, start, end, conn, progress=False)

    # Always make sure SPY is loaded for the benchmark
    if BENCHMARK_SYMBOL not in cached_syms:
        fetch_prices_bulk([BENCHMARK_SYMBOL], start, end, conn, progress=False)
