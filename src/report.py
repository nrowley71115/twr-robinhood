"""
Terminal reporting using the Rich library, plus optional matplotlib chart.
"""

import json
from datetime import date
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.table import Table
from rich import box
from rich.text import Text

from .holdings import (
    CashFlowEvent,
    PortfolioState,
    get_current_holdings,
    get_residual_holdings,
)
from .twr import TWRResult, CashFlowSummary

console = Console()

REFERENCE_HOLDINGS_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "holdings_reference.json"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pct(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    sign = "+" if value >= 0 else ""
    return f"{sign}{value * 100:.2f}%"


def _diff_color(value: Optional[float]) -> str:
    if value is None:
        return "dim"
    return "green" if value >= 0 else "red"


def _load_reference_holdings() -> dict[str, float]:
    if not REFERENCE_HOLDINGS_PATH.exists():
        return {}

    with REFERENCE_HOLDINGS_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError(f"{REFERENCE_HOLDINGS_PATH} must contain a JSON object")

    return {str(symbol).upper(): float(shares) for symbol, shares in data.items()}


# ---------------------------------------------------------------------------
# Import summary
# ---------------------------------------------------------------------------

def print_import_summary(results: list[dict], db_max_date: Optional[str]) -> None:
    console.print()
    console.rule("[bold cyan]Import Summary[/bold cyan]")
    for r in results:
        console.print(
            f"  [bold]{r['filename']}[/bold]  "
            f"[green]+{r['rows_imported']} new[/green]  "
            f"[dim]{r['rows_skipped']} skipped[/dim]  "
            f"[dim]({r.get('file_date_min', '?')} → {r.get('file_date_max', '?')})[/dim]"
        )

    if db_max_date:
        from datetime import datetime, timedelta
        try:
            next_start = (
                datetime.strptime(db_max_date, "%Y-%m-%d") + timedelta(days=1)
            ).strftime("%Y-%m-%d")
            console.print()
            console.print(
                f"  [bold yellow]Data covers through:[/bold yellow] {db_max_date}"
            )
            console.print(
                f"  [bold yellow]Next CSV should start from:[/bold yellow] {next_start}"
            )
        except ValueError:
            pass
    console.print()


# ---------------------------------------------------------------------------
# Holdings verification
# ---------------------------------------------------------------------------

def print_holdings_verification(snapshots: list[PortfolioState]) -> None:
    console.rule("[bold cyan]Holdings Verification[/bold cyan]")

    calculated = get_current_holdings(snapshots)
    residuals = get_residual_holdings(snapshots)
    reference_holdings = _load_reference_holdings()

    if not reference_holdings:
        tbl = Table(box=box.SIMPLE_HEAD, show_footer=False)
        tbl.add_column("Symbol", style="bold")
        tbl.add_column("Calculated", justify="right")

        for sym, qty in sorted(calculated.items()):
            tbl.add_row(sym, f"{qty:.6f}")

        console.print(tbl)
        console.print(
            "  [yellow]No reference holdings configured. To compare against a "
            "brokerage screenshot, create config/holdings_reference.json with "
            "symbol-to-share-count pairs.[/yellow]"
        )
        console.print()
        return

    all_symbols = sorted(
        set(reference_holdings.keys()) | set(calculated.keys())
    )

    tbl = Table(box=box.SIMPLE_HEAD, show_footer=False)
    tbl.add_column("Symbol", style="bold")
    tbl.add_column("Calculated", justify="right")
    tbl.add_column("Screenshot", justify="right")
    tbl.add_column("Δ Shares", justify="right")
    tbl.add_column("Match?", justify="center")

    all_match = True
    for sym in all_symbols:
        calc = calculated.get(sym, 0.0)
        expected = reference_holdings.get(sym)

        if expected is None:
            # Symbol held but not in screenshot (fully sold or not listed)
            if abs(calc) > 0.001:
                tbl.add_row(
                    sym,
                    f"{calc:.6f}",
                    "[dim]—[/dim]",
                    "[dim]—[/dim]",
                    "[dim]N/A[/dim]",
                )
            continue

        delta = calc - expected
        # Match if within 0.01 shares absolute OR within 0.1% of the expected
        # value, which handles display rounding in brokerage screenshots.
        match = abs(delta) < 0.01 or (expected > 0 and abs(delta) / expected < 0.001)
        if not match:
            all_match = False

        tbl.add_row(
            sym,
            f"{calc:.6f}",
            f"{expected:.2f}",
            f"{delta:+.6f}" if not match else "[green]✓[/green]",
            "[green]✓[/green]" if match else "[red]✗[/red]",
        )

    console.print(tbl)
    if not all_match:
        console.print(
            "  [red bold]Some holdings differ — check for missing transactions "
            "or unhandled corporate actions.[/red bold]"
        )
    elif residuals:
        preview = ", ".join(
            f"{sym} {qty:+.6f}"
            for sym, qty in sorted(
                residuals.items(),
                key=lambda item: abs(item[1]),
                reverse=True,
            )[:5]
        )
        console.print(
            "  [yellow bold]Reference holdings match the screenshot, "
            "but residual balances remain:[/yellow bold] "
            f"{preview}"
        )
    else:
        console.print("  [green bold]All verified holdings match the screenshot.[/green bold]")
    console.print()


# ---------------------------------------------------------------------------
# Cash flow summary
# ---------------------------------------------------------------------------

def print_cash_flow_summary(summary: CashFlowSummary) -> None:
    console.rule("[bold cyan]Cash Flow Summary[/bold cyan]")
    console.print(
        f"  Deposits:       [green]${summary.total_deposited:>12,.2f}[/green]  "
        f"({summary.num_deposits} deposits)"
    )
    console.print(
        f"  Withdrawals:    [red]${summary.total_withdrawn:>12,.2f}[/red]  "
        f"({summary.num_withdrawals} withdrawals)"
    )
    console.print(
        f"  Net contributed: [bold]${summary.net_contributed:>11,.2f}[/bold]"
    )
    console.print()


# ---------------------------------------------------------------------------
# TWR results table
# ---------------------------------------------------------------------------

def print_twr_table(
    results: list[TWRResult],
    data_start: date,
    data_end: date,
) -> None:
    console.rule("[bold cyan]Time Weighted Return vs S&P 500 (SPY)[/bold cyan]")
    console.print(
        f"  [dim]Portfolio data: {data_start} → {data_end}[/dim]"
    )
    console.print()

    # Widen Window column to fit "YYYY-MM-DD → YYYY-MM-DD" labels without wrapping
    max_label = max((len(r.window.label) for r in results), default=10)
    tbl = Table(box=box.SIMPLE_HEAD)
    tbl.add_column("Window",       style="bold", min_width=max(10, max_label), no_wrap=True)
    tbl.add_column("Portfolio",    justify="right", min_width=11)
    tbl.add_column("S&P 500",      justify="right", min_width=11)
    tbl.add_column("Difference",   justify="right", min_width=11)
    tbl.add_column("Sub-periods",  justify="right", min_width=11)

    for r in results:
        diff = (
            (r.portfolio_twr - r.benchmark_twr)
            if r.portfolio_twr is not None and r.benchmark_twr is not None
            else None
        )
        diff_text = Text(_pct(diff), style=_diff_color(diff))
        port_text = Text(_pct(r.portfolio_twr), style=_diff_color(r.portfolio_twr))
        bench_text = Text(_pct(r.benchmark_twr), style=_diff_color(r.benchmark_twr))

        tbl.add_row(
            r.window.label,
            port_text,
            bench_text,
            diff_text,
            str(r.sub_periods),
        )

    console.print(tbl)
    console.print()


# ---------------------------------------------------------------------------
# Optional chart
# ---------------------------------------------------------------------------

def save_chart(
    results: list[TWRResult],
    snapshots: list[PortfolioState],
    cash_flows: list[CashFlowEvent],
    conn,
    output_path: Path,
) -> None:
    """
    Save a matplotlib chart showing portfolio value over time
    alongside a hypothetical SPY investment with the same cash flows.
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
        from .prices import get_price, BENCHMARK_SYMBOL
        from .holdings import get_holdings_on_date
    except ImportError:
        console.print("[yellow]matplotlib not available — skipping chart.[/yellow]")
        return

    dates = [s.date for s in snapshots]
    portfolio_values = []
    spy_values = []

    # Build SPY hypothetical: invest cash flows into SPY, track value
    spy_shares = 0.0
    prev_date = None

    for snap in snapshots:
        d = snap.date
        # Portfolio value
        total = snap.cash
        from .prices import get_price as gp
        for sym, qty in snap.shares.items():
            p = gp(conn, sym, d)
            if p:
                total += qty * p
        portfolio_values.append(total)

        # SPY hypothetical: buy SPY with any cash flows on this date
        day_flows = sum(cf.amount for cf in cash_flows if cf.date == d)
        if day_flows != 0:
            spy_price = gp(conn, BENCHMARK_SYMBOL, d)
            if spy_price and spy_price > 0:
                spy_shares = max(0.0, spy_shares + (day_flows / spy_price))

        spy_price_today = gp(conn, BENCHMARK_SYMBOL, d)
        spy_values.append(spy_shares * spy_price_today if spy_price_today else None)

    fig, ax = plt.subplots(figsize=(12, 6))
    ax.plot(dates, portfolio_values, label="My Portfolio", color="#4c72b0", linewidth=2)

    spy_clean = [(d, v) for d, v in zip(dates, spy_values) if v is not None]
    if spy_clean:
        spy_dates, spy_vals = zip(*spy_clean)
        ax.plot(spy_dates, spy_vals, label="Hypothetical SPY", color="#dd8452",
                linewidth=2, linestyle="--")

    ax.set_title("Portfolio Value vs Hypothetical SPY Investment", fontsize=14)
    ax.set_xlabel("Date")
    ax.set_ylabel("Portfolio Value ($)")
    ax.yaxis.set_major_formatter(
        matplotlib.ticker.FuncFormatter(lambda x, _: f"${x:,.0f}")
    )
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax.xaxis.set_major_locator(mdates.MonthLocator(interval=6))
    fig.autofmt_xdate()
    ax.legend()
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(output_path, dpi=150)
    plt.close(fig)
    console.print(f"  [green]Chart saved to:[/green] {output_path}")
