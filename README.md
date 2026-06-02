# TWR Robinhood Calculator

Calculate your **Time Weighted Return (TWR)** from Robinhood transaction exports and compare it to the S&P 500 (SPY) across any time window you choose.

---

## What it does

- Imports Robinhood CSV exports into a local SQLite database with full **deduplication** — you can safely re-import an old CSV or overlap the date ranges.
- Reconstructs your **exact share holdings** at every point in time (handles splits, buy/sell cancellations, fractional shares, dividends, etc.).
- Calculates **True Sub-Period TWR**: portfolio is valued at every deposit/withdrawal boundary, so the result is unaffected by the timing or size of your contributions.
- Compares your result against **SPY** (S&P 500 ETF, total return) for the exact same sub-period structure.
- Optionally verifies your **current holdings** against a local reference file.
- Optionally saves a **growth chart** (`chart.png`) showing portfolio value vs. a hypothetical SPY investment.

---

## Setup

```bash
# Create virtual environment and install dependencies (one time only)
python3 -m venv .venv
.venv/bin/pip install pandas yfinance rich numpy matplotlib
```

---

## Workflow

### 1 — Drop your CSV in `input/`

Download your transaction history from Robinhood:
> Account → Statements → Download CSV

Save the file anywhere inside the `input/` folder. The filename does not matter.

### 2 — Run the full report

```bash
.venv/bin/python main.py
```

This runs all three steps in sequence: **import → verify → calculate**.

### 3 — Get your next CSV

After import, the tool prints:

```
Data covers through: 2024-12-31
Next CSV should start from: 2025-01-01
```

Use that date as the start of your next Robinhood download to avoid gaps or duplicates.

---

## Commands

```
.venv/bin/python main.py [command] [options]
```

| Command | What it does |
|---------|-------------|
| *(none)* | Same as `report` |
| `report` | Import → verify holdings → calculate TWR |
| `import` | Scan `input/` and load any new transactions |
| `verify` | Compare calculated holdings against optional local reference values |
| `calculate` | Compute TWR and S&P 500 comparison |

---

## Date window flags

By default `calculate` and `report` show **8 standard windows** (YTD, 1 Month, 3 Months, 6 Months, 1 Year, 3 Years, 5 Years, All Time).

When you supply any date flag, only the windows you requested are shown.

| Flag | Description | Example |
|------|-------------|---------|
| `--year YYYY` | A single calendar year | `--year 2024` |
| `--years N` | Last N years from the most recent data date | `--years 4` |
| `--from YYYY-MM-DD` | Custom start date | `--from 2022-01-01` |
| `--to YYYY-MM-DD` | Custom end date | `--to 2023-12-31` |

`--from` and `--to` can be used together or independently:
- `--from 2021-06-01` → that date to the latest data
- `--to 2023-12-31` → from the very first transaction to that date
- `--from 2021-06-01 --to 2023-12-31` → explicit range

You may also **combine multiple flags** in one run to see several windows side-by-side:

```bash
.venv/bin/python main.py calculate --year 2023 --years 4 --from 2020-06-22 --to 2021-12-31
```

---

## Other flags

| Flag | Description |
|------|-------------|
| `--chart` | Save a portfolio-vs-SPY growth chart to `chart.png` |

---

## Usage examples

```bash
# Full report with all standard windows
.venv/bin/python main.py

# Import only (no calculation)
.venv/bin/python main.py import

# Check current holdings, optionally against a local reference file
.venv/bin/python main.py verify

# Standard windows
.venv/bin/python main.py calculate

# How did I do in 2024?
.venv/bin/python main.py calculate --year 2024

# How have I done over the last 4 years?
.venv/bin/python main.py calculate --years 4

# Specific date range
.venv/bin/python main.py calculate --from 2022-01-01 --to 2022-12-31

# From a date to the present
.venv/bin/python main.py calculate --from 2023-06-01

# Multiple custom windows in one shot
.venv/bin/python main.py calculate --year 2023 --year 2024 --years 3

# Full report, last 3 years, plus save a chart
.venv/bin/python main.py report --years 3 --chart

# Built-in help
.venv/bin/python main.py --help
```

---

## Output explained

### Import summary
```
sample-export.csv  +42 new  3 skipped  (2024-01-01 → 2024-12-31)

Data covers through: 2024-12-31
Next CSV should start from: 2025-01-01
```

### Holdings verification
By default, prints reconstructed current holdings from your imported data. To compare against a brokerage screenshot, create an ignored local file at `config/holdings_reference.json`:

```json
{
  "VOO": 10.5,
  "AAPL": 3.25
}
```

A ✓ means the calculated value matches the local reference within rounding tolerance.

### Cash flow summary
Shows total deposits, withdrawals, and net contributed capital. This is informational — TWR is not affected by these amounts.

### TWR table
```
Window       Portfolio    S&P 500    Difference   Sub-periods
-------      ---------    -------    ----------   -----------
YTD            -2.79%      +0.84%       -3.63%             7
1 Month        +1.25%      +0.95%       +0.30%             2
1 Year        +12.40%     +11.10%       +1.30%            12
All Time      +18.75%     +16.20%       +2.55%            24
```

- **Portfolio**: your TWR for the window — the return you would have earned if you had invested a single lump sum at the window start, expressed as a percentage.
- **S&P 500**: SPY adjusted-close TWR over the same sub-periods. A fair apples-to-apples comparison because both use identical sub-period boundaries.
- **Difference**: portfolio minus S&P 500. Positive = you beat the market.
- **Sub-periods**: number of deposit/withdrawal events within the window; each one is a separate measurement interval.

---

## How TWR works (brief)

Standard return metrics are distorted by when you deposit money. TWR removes that distortion:

1. Every time you deposit or withdraw, the portfolio is valued **before** the cash flow.
2. Each gap between cash flows is a **sub-period**. The return for that sub-period = end value ÷ start value − 1.
3. All sub-period returns are **chained together**: TWR = (1+r₁)×(1+r₂)×…×(1+rₙ) − 1.

Because each sub-period is measured on the same invested base (before new money arrives), TWR reflects **manager skill** — how well the invested dollars performed — independent of how much or when you added cash.

---

## Files

```
TWR robinhood/
├── input/              Drop Robinhood CSV exports here
├── config/
│   └── holdings_reference.json
│                       Optional ignored reference holdings for verification
├── data/
│   └── portfolio.db    SQLite database (transactions, price cache, import log)
├── src/
│   ├── parser.py       CSV parsing, deduplication, DB schema
│   ├── holdings.py     Holdings reconstruction (splits, cancellations, etc.)
│   ├── prices.py       yfinance price fetching + SQLite cache
│   ├── twr.py          TWR algorithm + window builder
│   └── report.py       Rich terminal output + optional chart
├── main.py             CLI entry point
├── requirements.txt    Python dependencies
└── README.md           This file
```

---

## Notes

- **Price data** is fetched from yfinance and cached locally. The first run for a new date range may take a minute; subsequent runs are instant.
- **Delisted stocks** (TWTR, APHA, etc.) fall back to their last known transaction price so they don't distort sub-period returns.
- **Duplicate imports** are safe — each transaction is fingerprinted with SHA-256 and skipped if already present.
- **Crypto and Spending** activity is not included in Robinhood CSV exports and therefore not reflected here.
