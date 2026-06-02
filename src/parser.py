"""
CSV parser for Robinhood transaction exports.

Handles:
- Multiline Description fields (CUSIP on second line)
- Dollar/parentheses amount formatting: ($250.00) → -250.0, $316.17 → 316.17
- SHA256-based deduplication
- SQLite storage with INSERT OR IGNORE
"""

import hashlib
import io
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pandas as pd


DB_PATH = Path(__file__).parent.parent / "data" / "portfolio.db"


# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------

DEDUPE_FIELDS = (
    "activity_date",
    "process_date",
    "settle_date",
    "instrument",
    "description",
    "trans_code",
    "quantity",
    "price",
    "amount",
)


def _normalize_for_hash(value) -> str:
    """Normalize values so dedupe keys are stable across CSV import and SQLite reads."""
    if value is None or value == "":
        return ""
    if isinstance(value, float):
        return format(value, ".15g")
    return str(value).strip()


def _build_hash(row: dict | pd.Series) -> str:
    key = "|".join(_normalize_for_hash(row.get(field)) for field in DEDUPE_FIELDS)
    return hashlib.sha256(key.encode()).hexdigest()


def _ensure_dedupe_key(conn: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
    }

    if "dedupe_key" not in columns:
        try:
            conn.execute("ALTER TABLE transactions ADD COLUMN dedupe_key TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc):
                raise

    missing = conn.execute(
        """SELECT id, activity_date, process_date, settle_date, instrument,
                  description, trans_code, quantity, price, amount
           FROM transactions
           WHERE dedupe_key IS NULL"""
    ).fetchall()
    if missing:
        updates = []
        for row in missing:
            rec = dict(zip(("id",) + DEDUPE_FIELDS, row))
            updates.append((_build_hash(rec), rec["id"]))
        conn.executemany(
            "UPDATE transactions SET dedupe_key=? WHERE id=?",
            updates,
        )

    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_dedupe_key
           ON transactions(dedupe_key)
           WHERE dedupe_key IS NOT NULL"""
    )
    conn.commit()

def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transactions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            activity_date DATE    NOT NULL,
            process_date  DATE,
            settle_date   DATE,
            instrument    TEXT,
            description   TEXT,
            trans_code    TEXT    NOT NULL,
            quantity      REAL,
            price         REAL,
            amount        REAL,
            tx_hash       TEXT    UNIQUE
        );

        CREATE TABLE IF NOT EXISTS prices (
            symbol      TEXT NOT NULL,
            date        DATE NOT NULL,
            close_price REAL NOT NULL,
            PRIMARY KEY (symbol, date)
        );

        CREATE TABLE IF NOT EXISTS import_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            filename      TEXT,
            imported_at   DATETIME,
            rows_imported INTEGER,
            rows_skipped  INTEGER,
            date_min      DATE,
            date_max      DATE
        );
    """)
    _ensure_dedupe_key(conn)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Amount / price parsing
# ---------------------------------------------------------------------------

def _parse_amount(value) -> float | None:
    """Convert Robinhood amount string to float.

    Examples:
        '$316.17'   →  316.17
        '($250.00)' → -250.00
        ''          →  None
    """
    if pd.isna(value) or str(value).strip() == "":
        return None
    s = str(value).strip()
    negative = s.startswith("(") and s.endswith(")")
    s = re.sub(r"[\$,\(\)\s]", "", s)
    if s == "" or s == "-":
        return None
    try:
        result = float(s)
        return -result if negative else result
    except ValueError:
        return None


def _parse_date(value) -> str | None:
    """Parse M/D/YYYY date string to ISO YYYY-MM-DD."""
    if pd.isna(value) or str(value).strip() == "":
        return None
    try:
        return datetime.strptime(str(value).strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------

def _load_csv(filepath: Path) -> pd.DataFrame:
    """Read a Robinhood CSV, dropping the disclaimer footer row."""
    with open(filepath, "r", encoding="utf-8-sig") as f:
        raw = f.read()

    # The file ends with a disclaimer line that starts with a quote containing
    # "This data..." — strip everything after the last valid data row.
    # Robinhood embeds a blank separator line then the disclaimer.
    # We read with pandas (handles multiline quoted fields) then drop bad rows.
    df = pd.read_csv(
        io.StringIO(raw),
        header=0,
        dtype=str,
        keep_default_na=False,
        on_bad_lines="skip",
    )

    # Keep only rows that have a recognisable Trans Code
    valid_codes = {
        "Buy", "Sell", "ACH", "CDIV", "INT", "BCXL", "SCXL",
        "SPL", "DTAX", "MISC", "REC", "RTP",
    }
    df.columns = [c.strip() for c in df.columns]
    df = df[df["Trans Code"].str.strip().isin(valid_codes)].copy()
    df = df.reset_index(drop=True)
    return df

def parse_and_import(filepath: Path, conn: sqlite3.Connection) -> dict:
    """Parse a single Robinhood CSV and insert new rows into the DB.

    Returns a dict with keys: rows_imported, rows_skipped, date_min, date_max.
    """
    df_raw = _load_csv(filepath)

    records = []
    for _, row in df_raw.iterrows():
        rec = {
            "activity_date": _parse_date(row.get("Activity Date")),
            "process_date":  _parse_date(row.get("Process Date")),
            "settle_date":   _parse_date(row.get("Settle Date")),
            "instrument":    str(row.get("Instrument", "") or "").strip() or None,
            "description":   str(row.get("Description", "") or "").strip() or None,
            "trans_code":    str(row.get("Trans Code", "")).strip(),
            "quantity":      _parse_amount(row.get("Quantity")),
            "price":         _parse_amount(row.get("Price")),
            "amount":        _parse_amount(row.get("Amount")),
        }
        rec["dedupe_key"] = _build_hash(rec)
        rec["tx_hash"] = rec["dedupe_key"]
        records.append(rec)

    imported = 0
    skipped = 0
    dates = []

    for rec in records:
        try:
            conn.execute(
                """INSERT OR IGNORE INTO transactions
                   (activity_date, process_date, settle_date, instrument,
                    description, trans_code, quantity, price, amount, tx_hash,
                    dedupe_key)
                   VALUES (:activity_date, :process_date, :settle_date,
                           :instrument, :description, :trans_code,
                           :quantity, :price, :amount, :tx_hash, :dedupe_key)""",
                rec,
            )
            if conn.execute(
                "SELECT changes()"
            ).fetchone()[0] == 1:
                imported += 1
                if rec["activity_date"]:
                    dates.append(rec["activity_date"])
            else:
                skipped += 1
        except sqlite3.Error:
            skipped += 1

    conn.execute(
        """INSERT INTO import_log
           (filename, imported_at, rows_imported, rows_skipped, date_min, date_max)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            filepath.name,
            datetime.now().isoformat(),
            imported,
            skipped,
            min(dates) if dates else None,
            max(dates) if dates else None,
        ),
    )
    conn.commit()

    all_dates = conn.execute(
        "SELECT MIN(activity_date), MAX(activity_date) FROM transactions"
    ).fetchone()

    return {
        "rows_imported": imported,
        "rows_skipped": skipped,
        "date_min": all_dates[0],
        "date_max": all_dates[1],
        "file_date_min": min(dates) if dates else None,
        "file_date_max": max(dates) if dates else None,
    }


def import_all(input_dir: Path, conn: sqlite3.Connection) -> list[dict]:
    """Import all *.csv files found in input_dir."""
    csv_files = sorted(input_dir.glob("*.csv"))
    if not csv_files:
        return []
    results = []
    for f in csv_files:
        result = parse_and_import(f, conn)
        result["filename"] = f.name
        results.append(result)
    return results


def get_all_transactions(conn: sqlite3.Connection) -> pd.DataFrame:
    """Load all transactions from DB into a DataFrame, sorted by activity_date ASC."""
    df = pd.read_sql_query(
        "SELECT * FROM transactions ORDER BY activity_date ASC, id ASC",
        conn,
        parse_dates=["activity_date", "process_date", "settle_date"],
    )
    return df
