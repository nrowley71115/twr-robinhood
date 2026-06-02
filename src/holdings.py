"""
Holdings reconstructor.

Processes all transactions in chronological order and produces:
  - A dict of current {symbol: shares} at any point in time
  - A timeline of portfolio snapshots needed for TWR calculations
  - A list of external cash-flow events (ACH deposits/withdrawals, RTP)
"""

from dataclasses import dataclass, field
from datetime import date
from collections import defaultdict

import pandas as pd


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class CashFlowEvent:
    """An external cash inflow (+) or outflow (-) that defines a TWR sub-period boundary."""
    date: date
    amount: float          # positive = deposit, negative = withdrawal


@dataclass
class PortfolioState:
    """Holdings + cash at a specific date (after all transactions that day)."""
    date: date
    shares: dict           # {symbol: float}
    cash: float            # internal cash balance (dividends, interest, etc.)


# ---------------------------------------------------------------------------
# Holdings reconstruction
# ---------------------------------------------------------------------------

# Transaction codes that represent external cash flows (sub-period boundaries)
EXTERNAL_FLOW_CODES = {"ACH", "RTP"}

# Transaction codes that are purely internal (dividends, interest, tax)
INCOME_CODES = {"CDIV", "INT"}
DEBIT_CODES = {"DTAX"}


def reconstruct(df: pd.DataFrame) -> tuple[list[CashFlowEvent], list[PortfolioState]]:
    """
    Process all transactions chronologically.

    Returns:
        cash_flows: sorted list of CashFlowEvent (external flows only)
        snapshots:  PortfolioState after each unique date's transactions
    """
    # Ensure sorted by date ascending, then by id (preserves CSV row order within a day)
    df = df.sort_values(["activity_date", "id"]).reset_index(drop=True)

    shares: dict[str, float] = defaultdict(float)
    cash: float = 0.0
    cash_flows: list[CashFlowEvent] = []
    snapshots: list[PortfolioState] = []

    current_date = None

    for _, row in df.iterrows():
        tx_date = row["activity_date"]
        if pd.isna(tx_date):
            continue
        tx_date = tx_date.date() if hasattr(tx_date, "date") else tx_date

        code = str(row["trans_code"]).strip()
        symbol = str(row["instrument"]).strip() if pd.notna(row["instrument"]) else ""
        qty = float(row["quantity"]) if pd.notna(row["quantity"]) and row["quantity"] != "" else 0.0
        amount = float(row["amount"]) if pd.notna(row["amount"]) and row["amount"] != "" else 0.0

        # ----------------------------------------------------------------
        # Apply transaction to portfolio state
        # ----------------------------------------------------------------
        if code == "Buy":
            # amount is negative (cash out); qty is positive (shares in)
            if symbol:
                shares[symbol] += qty
            cash += amount  # adds negative number

        elif code == "Sell":
            # amount is positive (cash in); qty is positive (shares out)
            if symbol:
                shares[symbol] -= qty
            cash += amount

        elif code in EXTERNAL_FLOW_CODES:
            # ACH / RTP — amount positive = deposit, negative = withdrawal
            if amount != 0.0:
                cash += amount
                cash_flows.append(CashFlowEvent(date=tx_date, amount=amount))

        elif code == "CDIV":
            # Dividend received — counts as return, not external flow
            cash += amount

        elif code in INCOME_CODES:
            cash += amount

        elif code in DEBIT_CODES:
            # DTAX — amount is negative
            cash += amount

        elif code == "SPL":
            # Stock split — qty = additional shares granted
            if symbol and qty != 0.0:
                shares[symbol] += qty

        elif code == "BCXL":
            # Buy cancellation — reverses the original buy
            # amount is positive (refund), qty is positive (shares removed)
            if symbol:
                shares[symbol] -= qty
            cash += amount

        elif code == "SCXL":
            # Sell cancellation — reverses the original sell
            # amount is negative (cash returned), qty is positive (shares restored)
            if symbol:
                shares[symbol] += qty
            cash += amount  # adds negative number

        elif code == "REC":
            # Record correction — adjust shares (qty signed)
            if symbol and qty != 0.0:
                shares[symbol] += qty

        elif code == "MISC":
            cash += amount

        # ----------------------------------------------------------------
        # Snapshot at end of each new date
        # ----------------------------------------------------------------
        if tx_date != current_date:
            # Save previous date's state before moving on (done lazily below)
            current_date = tx_date

    # Build date-ordered snapshots by replaying again, capturing state at each EOD
    snapshots = _build_snapshots(df)

    # Retroactively adjust pre-split share counts to match yfinance adjusted prices
    snapshots = _apply_split_adjustments(df, snapshots)

    # Deduplicate cash flows that land on the same date (sum them)
    cash_flows = _merge_same_day_flows(cash_flows)

    return cash_flows, snapshots


def _build_snapshots(df: pd.DataFrame) -> list[PortfolioState]:
    """Build end-of-day PortfolioState for every date in the transaction history."""
    df = df.sort_values(["activity_date", "id"]).reset_index(drop=True)

    shares: dict[str, float] = defaultdict(float)
    cash: float = 0.0
    snapshots: list[PortfolioState] = []
    prev_date = None

    for _, row in df.iterrows():
        tx_date = row["activity_date"]
        if pd.isna(tx_date):
            continue
        tx_date = tx_date.date() if hasattr(tx_date, "date") else tx_date

        # When we move to a new date, record the EOD state for the previous date
        if prev_date is not None and tx_date != prev_date:
            snapshots.append(PortfolioState(
                date=prev_date,
                shares={k: v for k, v in shares.items() if v != 0.0},
                cash=cash,
            ))

        code = str(row["trans_code"]).strip()
        symbol = str(row["instrument"]).strip() if pd.notna(row["instrument"]) else ""
        qty = float(row["quantity"]) if pd.notna(row["quantity"]) and row["quantity"] != "" else 0.0
        amount = float(row["amount"]) if pd.notna(row["amount"]) and row["amount"] != "" else 0.0

        if code == "Buy":
            if symbol:
                shares[symbol] += qty
            cash += amount
        elif code == "Sell":
            if symbol:
                shares[symbol] -= qty
            cash += amount
        elif code in EXTERNAL_FLOW_CODES:
            cash += amount
        elif code in (INCOME_CODES | DEBIT_CODES | {"MISC"}):
            cash += amount
        elif code == "SPL":
            if symbol and qty != 0.0:
                shares[symbol] += qty
        elif code == "BCXL":
            if symbol:
                shares[symbol] -= qty
            cash += amount
        elif code == "SCXL":
            if symbol:
                shares[symbol] += qty
            cash += amount
        elif code == "REC":
            if symbol and qty != 0.0:
                shares[symbol] += qty

        prev_date = tx_date

    # Don't forget the last date
    if prev_date is not None:
        snapshots.append(PortfolioState(
            date=prev_date,
            shares={k: v for k, v in shares.items() if v != 0.0},
            cash=cash,
        ))

    return snapshots


def _apply_split_adjustments(
    df: pd.DataFrame,
    snapshots: list[PortfolioState],
) -> list[PortfolioState]:
    """
    Retroactively adjust share counts in pre-split snapshots.

    yfinance returns split-adjusted (adjusted-close) prices that divide ALL
    historical prices by the split ratio retroactively.  Our snapshot share
    counts come directly from the transaction CSV, which records the actual
    (pre-split) quantities before the SPL date.

    Without this fix a 4:1 split creates a phantom jump: the day before the
    split we value 84 shares × $25.55 (adjusted) = $2,147, then the day of
    the split we value 336 shares × $26.29 = $8,838 — a fake +311% jump.

    Fix: for every SPL event, compute the split ratio and multiply every
    snapshot *before* the SPL date by that ratio, making the share counts
    consistent with yfinance's split-adjusted price series.
    """
    spl_txns = df[df["trans_code"] == "SPL"].copy()
    if spl_txns.empty:
        return snapshots

    spl_txns = spl_txns.sort_values("activity_date")

    for _, row in spl_txns.iterrows():
        spl_date = row["activity_date"]
        if hasattr(spl_date, "date"):
            spl_date = spl_date.date()

        symbol = str(row["instrument"]).strip() if pd.notna(row["instrument"]) else ""
        spl_qty = (
            float(row["quantity"])
            if pd.notna(row["quantity"]) and row["quantity"] != ""
            else 0.0
        )

        if not symbol or abs(spl_qty) < 0.0001:
            continue

        # Find pre-split share count: last snapshot strictly before the SPL date
        pre_split_shares = None
        for snap in snapshots:
            if snap.date < spl_date:
                pre_split_shares = snap.shares.get(symbol, 0.0)
            else:
                break

        if pre_split_shares is None or abs(pre_split_shares) < 0.001:
            continue

        # ratio = how many post-split shares correspond to each pre-split share
        ratio = (pre_split_shares + spl_qty) / pre_split_shares

        # Retroactively adjust all snapshots strictly before the split date
        for snap in snapshots:
            if snap.date >= spl_date:
                break
            if symbol in snap.shares and abs(snap.shares[symbol]) > 0.001:
                snap.shares[symbol] *= ratio

    return snapshots


def _merge_same_day_flows(flows: list[CashFlowEvent]) -> list[CashFlowEvent]:
    """Sum cash flows that occur on the same date."""
    by_date: dict[date, float] = defaultdict(float)
    for cf in flows:
        by_date[cf.date] += cf.amount
    return [CashFlowEvent(date=d, amount=a) for d, a in sorted(by_date.items())]


SHARE_THRESHOLD = 0.001  # treat positions smaller than this as zero in valuation
DISPLAY_THRESHOLD = 0.05


def get_current_holdings(snapshots: list[PortfolioState]) -> dict[str, float]:
    """Return display-sized positive positions from the most recent snapshot."""
    if not snapshots:
        return {}
    return {k: v for k, v in snapshots[-1].shares.items() if v >= DISPLAY_THRESHOLD}


def get_residual_holdings(snapshots: list[PortfolioState]) -> dict[str, float]:
    """Return non-zero balances that are intentionally hidden from the main holdings table."""
    if not snapshots:
        return {}
    return {
        symbol: qty
        for symbol, qty in snapshots[-1].shares.items()
        if abs(qty) >= SHARE_THRESHOLD and qty < DISPLAY_THRESHOLD
    }


def get_snapshot_on_date(snapshots: list[PortfolioState], target_date: date) -> PortfolioState | None:
    """Return the last PortfolioState on or before target_date."""
    result = None
    for snap in snapshots:
        if snap.date <= target_date:
            result = snap
        else:
            break
    return result


def get_holdings_on_date(snapshots: list[PortfolioState], target_date: date) -> dict[str, float]:
    """Return the holdings as of a specific date (last snapshot on or before that date).
    Filters out near-zero positions to avoid floating-point artifacts.
    """
    snap = get_snapshot_on_date(snapshots, target_date)
    if snap is None:
        return {}
    return {k: v for k, v in snap.shares.items() if abs(v) >= SHARE_THRESHOLD}
