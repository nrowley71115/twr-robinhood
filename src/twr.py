"""
Time Weighted Return (TWR) calculator.

Algorithm (True Sub-Period Method):
1. Sub-period boundaries are every date with an external cash flow (ACH/RTP).
2. Portfolio is valued just before each cash flow using historical prices.
3. Sub-period return r_i = V_end_before_next_flow / V_after_prev_flow - 1
4. TWR = product(1 + r_i) - 1

S&P 500 benchmark uses the same sub-period dates applied to SPY adjusted prices.
"""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from .holdings import CashFlowEvent, PortfolioState, get_holdings_on_date, get_snapshot_on_date
from .prices import BENCHMARK_SYMBOL, get_price


# ---------------------------------------------------------------------------
# Time window definitions
# ---------------------------------------------------------------------------

@dataclass
class TimeWindow:
    label: str
    start: date
    end: date


def build_windows(data_start: date, data_end: date) -> list[TimeWindow]:
    """Return the standard set of time windows clipped to available data range."""
    today = data_end
    windows = []

    def w(label: str, start: date) -> None:
        s = max(start, data_start)
        windows.append(TimeWindow(label=label, start=s, end=today))

    w("YTD",      date(today.year, 1, 1))
    w("1 Month",  today - timedelta(days=30))
    w("3 Months", today - timedelta(days=91))
    w("6 Months", today - timedelta(days=182))
    w("1 Year",   today - timedelta(days=365))
    w("3 Years",  today - timedelta(days=365 * 3))
    w("5 Years",  today - timedelta(days=365 * 5))
    w("All Time", data_start)

    return windows


def build_custom_windows(
    data_start: date,
    data_end: date,
    years_list: list[int] | None = None,
    trailing_years: list[int] | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
) -> list[TimeWindow]:
    """
    Build a list of custom TimeWindow objects from user-supplied flags.

      years_list      → one window per calendar year, e.g. [2023, 2024]
      trailing_years  → one window per N, e.g. [3, 5] → "3 Years", "5 Years"
      from_date       → start of an explicit range (default: data_start)
      to_date         → end of an explicit range   (default: data_end)

    All dates are clamped to [data_start, data_end].
    """
    windows: list[TimeWindow] = []

    for yr in sorted(years_list or []):
        start = max(date(yr, 1, 1), data_start)
        end   = min(date(yr, 12, 31), data_end)
        if start <= end:
            windows.append(TimeWindow(label=str(yr), start=start, end=end))

    for n in sorted(trailing_years or []):
        if n > 0:
            start = max(data_end - timedelta(days=365 * n), data_start)
            label = f"{n} Year" if n == 1 else f"{n} Years"
            windows.append(TimeWindow(label=label, start=start, end=data_end))

    if from_date is not None or to_date is not None:
        start = max(from_date or data_start, data_start)
        end   = min(to_date   or data_end,   data_end)
        if start <= end:
            # Compact label: "2021-01-01 → 2023-12-31"
            s_str = str(from_date) if from_date else str(data_start)
            e_str = str(to_date)   if to_date   else str(data_end)
            label = f"{s_str} → {e_str}"
            windows.append(TimeWindow(label=label, start=start, end=end))

    return windows


# ---------------------------------------------------------------------------
# Portfolio valuation
# ---------------------------------------------------------------------------

def _value_portfolio(
    snapshots: list[PortfolioState],
    target_date: date,
    conn: sqlite3.Connection,
    missing_symbols: set,
) -> float:
    """
    Return total portfolio value on target_date = equities + cash balance.
    Uses the EOD holdings snapshot on or before target_date.
    Missing prices → 0 contribution (symbol added to missing_symbols set).
    """
    snap = get_snapshot_on_date(snapshots, target_date)
    if snap is None:
        return 0.0

    # Always include cash (proceeds from sells, un-deployed deposits, dividends)
    total = snap.cash

    for symbol, qty in snap.shares.items():
        if abs(qty) < 0.001:
            continue
        price = get_price(conn, symbol, target_date)
        if price is None:
            missing_symbols.add(symbol)
            continue
        total += qty * price
    return total


# ---------------------------------------------------------------------------
# Core TWR computation
# ---------------------------------------------------------------------------

@dataclass
class TWRResult:
    window: TimeWindow
    portfolio_twr: Optional[float]   # as decimal, e.g. 0.1234 = 12.34%
    benchmark_twr: Optional[float]
    sub_periods: int


def _compute_twr_for_window(
    window: TimeWindow,
    cash_flows: list[CashFlowEvent],
    snapshots: list[PortfolioState],
    conn: sqlite3.Connection,
    missing_symbols: set,
) -> TWRResult:
    """
    Compute TWR for portfolio and S&P 500 over a given time window.

    Sub-period boundaries within the window:
      [window.start] + [cash flow dates within window] + [window.end]

    At each boundary we value both sides on the SAME date:
      - v_start uses the EOD snapshot (post any flow on t_start).
      - v_end uses the EOD snapshot on t_end minus the flow amount on
        t_end (so it's pre-flow for intermediate boundaries).
    With no gap between sub-periods, SPY's compounded factor collapses
    to the buy-and-hold return over the window.
    """
    # Map of boundary date → net flow amount on that date (within window)
    flow_on_date: dict[date, float] = defaultdict(float)
    for cf in cash_flows:
        if window.start < cf.date <= window.end:
            flow_on_date[cf.date] += cf.amount

    boundary_dates = sorted({window.start, window.end, *flow_on_date.keys()})

    if len(boundary_dates) < 2:
        return TWRResult(window=window, portfolio_twr=None, benchmark_twr=None, sub_periods=0)

    portfolio_factor = 1.0
    benchmark_factor = 1.0
    sub_periods = 0

    for i in range(len(boundary_dates) - 1):
        t_start = boundary_dates[i]
        t_end = boundary_dates[i + 1]

        # Start-of-period value = EOD on t_start (includes any flow on t_start,
        # which for intermediate boundaries means "post-flow" starting capital).
        v_start = _value_portfolio(snapshots, t_start, conn, missing_symbols)

        # End-of-period value = EOD on t_end minus the flow on t_end, so the
        # sub-period return reflects only market movement (not the flow itself).
        v_end_eod = _value_portfolio(snapshots, t_end, conn, missing_symbols)
        v_end = v_end_eod - flow_on_date.get(t_end, 0.0)

        if v_start <= 0:
            continue

        r_portfolio = v_end / v_start - 1.0
        portfolio_factor *= (1.0 + r_portfolio)

        # Benchmark sub-period return — same dates on both sides (SPY has no flows)
        spy_start = get_price(conn, BENCHMARK_SYMBOL, t_start)
        spy_end = get_price(conn, BENCHMARK_SYMBOL, t_end)
        if spy_start and spy_end and spy_start > 0:
            r_bench = spy_end / spy_start - 1.0
            benchmark_factor *= (1.0 + r_bench)

        sub_periods += 1

    return TWRResult(
        window=window,
        portfolio_twr=portfolio_factor - 1.0 if sub_periods > 0 else None,
        benchmark_twr=benchmark_factor - 1.0 if sub_periods > 0 else None,
        sub_periods=sub_periods,
    )


def calculate_all_windows(
    cash_flows: list[CashFlowEvent],
    snapshots: list[PortfolioState],
    conn: sqlite3.Connection,
    windows: list[TimeWindow] | None = None,
) -> tuple[list[TWRResult], set[str]]:
    """
    Calculate TWR for a list of TimeWindows.

    If `windows` is None, the standard set is used (YTD … All Time).
    Returns (results, missing_symbols).
    """
    if not snapshots:
        return [], set()

    data_start = snapshots[0].date
    data_end = snapshots[-1].date

    if windows is None:
        windows = build_windows(data_start, data_end)

    missing_symbols: set[str] = set()
    results = [
        _compute_twr_for_window(w, cash_flows, snapshots, conn, missing_symbols)
        for w in windows
    ]
    return results, missing_symbols


# ---------------------------------------------------------------------------
# Summary stats
# ---------------------------------------------------------------------------

@dataclass
class CashFlowSummary:
    total_deposited: float
    total_withdrawn: float
    net_contributed: float
    num_deposits: int
    num_withdrawals: int


def summarize_cash_flows(cash_flows: list[CashFlowEvent]) -> CashFlowSummary:
    deposits = [cf.amount for cf in cash_flows if cf.amount > 0]
    withdrawals = [cf.amount for cf in cash_flows if cf.amount < 0]
    return CashFlowSummary(
        total_deposited=sum(deposits),
        total_withdrawn=sum(withdrawals),
        net_contributed=sum(deposits) + sum(withdrawals),
        num_deposits=len(deposits),
        num_withdrawals=len(withdrawals),
    )
