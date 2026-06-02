#!/usr/bin/env python3
"""
TWR Robinhood Calculator
========================
Calculate Time Weighted Return on your Robinhood portfolio and compare it to
the S&P 500 across any time window.

Quick start
-----------
  .venv/bin/python main.py                   # full report (import + verify + calculate)
  .venv/bin/python main.py import            # import CSVs from input/
  .venv/bin/python main.py calculate         # standard windows (YTD … All Time)
  .venv/bin/python main.py calculate --year 2024
  .venv/bin/python main.py calculate --years 4
  .venv/bin/python main.py calculate --from 2022-01-01 --to 2023-12-31
  .venv/bin/python main.py calculate --chart

Run '.venv/bin/python main.py --help' for the full option list.
"""

import argparse
import sys
from datetime import date
from pathlib import Path

# Allow running from project root without installing as a package
sys.path.insert(0, str(Path(__file__).parent))

from src.parser import DB_PATH, init_db, import_all, get_all_transactions
from src.holdings import reconstruct
from src.prices import ensure_prices_loaded, seed_prices_from_transactions, BENCHMARK_SYMBOL
from src.twr import (
    calculate_all_windows,
    summarize_cash_flows,
    build_custom_windows,
)
from src.report import (
    console,
    print_import_summary,
    print_holdings_verification,
    print_cash_flow_summary,
    print_twr_table,
    save_chart,
)

INPUT_DIR = Path(__file__).parent / "input"
CHART_PATH = Path(__file__).parent / "chart.png"


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=".venv/bin/python main.py",
        description="Time Weighted Return calculator for your Robinhood portfolio.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
commands:
  import      Scan input/ for Robinhood CSV files and import new transactions.
              Duplicate rows are silently skipped (SHA-256 deduplication).
              After import, prints the last date covered and the start date
              you should use for your next CSV download.

  verify      Reconstruct current holdings from all transactions and compare
              them against optional local reference values from
              config/holdings_reference.json.

  calculate   Compute TWR for your portfolio and SPY for every requested time
              window.  Without date flags, shows 8 standard windows
              (YTD, 1M, 3M, 6M, 1Y, 3Y, 5Y, All Time).

  report      Run import → verify → calculate in sequence (default command).

date window flags (for calculate / report):
  --year YYYY          Calendar year, e.g. --year 2024
  --years N            Last N years ending on the most recent data date,
                       e.g. --years 4
  --from YYYY-MM-DD    Custom start date (use alone or with --to)
  --to   YYYY-MM-DD    Custom end date   (use alone or with --from)

  When any date flag is supplied the standard windows are hidden and only the
  requested window(s) are shown.  You may combine flags, e.g.:
      --year 2023 --years 4 --from 2020-06-01 --to 2021-12-31

examples:
  .venv/bin/python main.py
  .venv/bin/python main.py import
  .venv/bin/python main.py calculate
  .venv/bin/python main.py calculate --year 2024
  .venv/bin/python main.py calculate --years 4
  .venv/bin/python main.py calculate --from 2022-01-01
  .venv/bin/python main.py calculate --from 2021-01-01 --to 2023-12-31
  .venv/bin/python main.py calculate --year 2023 --years 2 --chart
  .venv/bin/python main.py report --years 3 --chart
""",
    )

    p.add_argument(
        "command",
        nargs="?",
        default="report",
        choices=["import", "verify", "calculate", "report"],
        help="Sub-command to run (default: report)",
    )

    # Date window flags
    dg = p.add_argument_group("date window flags")
    dg.add_argument(
        "--year",
        type=int,
        metavar="YYYY",
        action="append",
        dest="years_list",
        help="Calendar year window; repeat for multiple: --year 2023 --year 2024",
    )
    dg.add_argument(
        "--years",
        type=int,
        metavar="N",
        action="append",
        dest="trailing_years",
        help="Last-N-years window; repeat for multiple: --years 3 --years 5",
    )
    dg.add_argument(
        "--from",
        dest="from_date",
        type=lambda s: date.fromisoformat(s),
        metavar="YYYY-MM-DD",
        help="Custom window start date",
    )
    dg.add_argument(
        "--to",
        dest="to_date",
        type=lambda s: date.fromisoformat(s),
        metavar="YYYY-MM-DD",
        help="Custom window end date",
    )

    # Output flags
    p.add_argument(
        "--chart",
        action="store_true",
        help="Save a portfolio-vs-SPY growth chart to chart.png",
    )

    return p


def _has_custom_window(args: argparse.Namespace) -> bool:
    return any([args.years_list, args.trailing_years, args.from_date, args.to_date])


# ---------------------------------------------------------------------------
# Sub-commands
# ---------------------------------------------------------------------------

def cmd_import(conn) -> None:
    console.print("[bold]Scanning input/ for Robinhood CSV files…[/bold]")
    results = import_all(INPUT_DIR, conn)
    if not results:
        console.print("[yellow]No CSV files found in input/.[/yellow]")
        return

    db_max = conn.execute(
        "SELECT MAX(activity_date) FROM transactions"
    ).fetchone()[0]
    print_import_summary(results, db_max)


def cmd_verify(conn) -> None:
    df = get_all_transactions(conn)
    if df.empty:
        console.print("[yellow]No transactions in database. Run 'import' first.[/yellow]")
        return
    _, snapshots = reconstruct(df)
    print_holdings_verification(snapshots)


def cmd_calculate(conn, args: argparse.Namespace) -> None:
    df = get_all_transactions(conn)
    if df.empty:
        console.print("[yellow]No transactions in database. Run 'import' first.[/yellow]")
        return

    console.print("[bold]Reconstructing holdings timeline…[/bold]")
    cash_flows, snapshots = reconstruct(df)

    if not snapshots:
        console.print("[red]Could not reconstruct holdings.[/red]")
        return

    data_start = snapshots[0].date
    data_end = snapshots[-1].date

    # Collect all symbols ever held
    all_symbols: set[str] = set()
    for snap in snapshots:
        all_symbols.update(snap.shares.keys())
    all_symbols.discard("")
    all_symbols.add(BENCHMARK_SYMBOL)
    symbol_list = sorted(all_symbols)

    console.print(
        f"[bold]Fetching/verifying prices for {len(symbol_list)} symbols "
        f"({data_start} → {data_end})…[/bold]"
    )
    # Fetch yfinance split-adjusted prices first; then seed transaction prices
    # for any delisted symbols that yfinance cannot provide.
    ensure_prices_loaded(symbol_list, data_start, data_end, conn)
    seed_prices_from_transactions(conn)

    # Cash flow summary
    cf_summary = summarize_cash_flows(cash_flows)
    print_cash_flow_summary(cf_summary)

    # Choose windows: custom if any date flag supplied, otherwise standard
    console.print("[bold]Calculating TWR…[/bold]")
    if _has_custom_window(args):
        windows = build_custom_windows(
            data_start=data_start,
            data_end=data_end,
            years_list=args.years_list or [],
            trailing_years=args.trailing_years or [],
            from_date=args.from_date,
            to_date=args.to_date,
        )
        if not windows:
            console.print(
                "[red]No valid windows could be built from the supplied date flags. "
                "Check that the dates fall within your data range "
                f"({data_start} → {data_end}).[/red]"
            )
            return
    else:
        windows = None  # twr.py will use the standard set

    results, missing = calculate_all_windows(cash_flows, snapshots, conn, windows=windows)

    if missing:
        console.print(
            f"  [yellow]Warning: no price data for {len(missing)} symbol(s): "
            f"{', '.join(sorted(missing)[:10])}"
            + (" …" if len(missing) > 10 else "")
            + "[/yellow]"
        )

    print_twr_table(results, data_start, data_end)

    if args.chart:
        console.print("[bold]Generating chart…[/bold]")
        save_chart(results, snapshots, cash_flows, conn, CHART_PATH)


def cmd_report(conn, args: argparse.Namespace) -> None:
    cmd_import(conn)
    cmd_verify(conn)
    cmd_calculate(conn, args)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    conn = init_db(DB_PATH)
    try:
        if args.command == "import":
            cmd_import(conn)
        elif args.command == "verify":
            cmd_verify(conn)
        elif args.command == "calculate":
            cmd_calculate(conn, args)
        else:  # "report" or default
            cmd_report(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
