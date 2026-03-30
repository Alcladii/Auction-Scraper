"""
SQLite persistence layer for auction lot data.
"""

import re
import sqlite3
from datetime import datetime, timezone

import requests

try:
    from dateutil import parser as dateutil_parser
    _DATEUTIL_AVAILABLE = True
except ImportError:
    _DATEUTIL_AVAILABLE = False

DB_PATH = "auction_data.db"

_CREATE_LOTS = """
CREATE TABLE IF NOT EXISTS lots (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    auction_house       TEXT NOT NULL,
    auction_name        TEXT NOT NULL,
    auction_date        TEXT NOT NULL,
    auction_date_parsed TEXT,
    car_brand           TEXT NOT NULL,
    car_model           TEXT NOT NULL,
    sold_price          TEXT NOT NULL,
    price_local         INTEGER,
    price_currency      TEXT,
    price_usd           INTEGER,
    url                 TEXT UNIQUE,
    scraped_at          TEXT NOT NULL
);
"""

_CREATE_FX_RATES = """
CREATE TABLE IF NOT EXISTS fx_rates (
    date          TEXT NOT NULL,
    from_currency TEXT NOT NULL,
    rate          REAL NOT NULL,
    PRIMARY KEY (date, from_currency)
);
"""

_CREATE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_brand_model ON lots(car_brand, car_model);",
    "CREATE INDEX IF NOT EXISTS idx_date_parsed ON lots(auction_date_parsed);",
]

# Strings that indicate the lot was not sold or price is unknown
_NO_PRICE_STRINGS = ('bid goes on', 'not sold', 'no sale', 'passed', 'n/a', 'estimate')

# Frankfurter API (free, no key, ECB historical rates)
_FX_API = "https://api.frankfurter.app/{date}"

# In-memory cache: (currency, date) -> rate to USD
_FX_CACHE: dict = {}


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    """Create tables and indexes if they don't exist. Safe to call on every startup."""
    with get_connection() as conn:
        conn.execute(_CREATE_LOTS)
        conn.execute(_CREATE_FX_RATES)
        for stmt in _CREATE_INDEXES:
            conn.execute(stmt)

        # Migration: add price_local and price_currency to existing DBs that predate this column
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(lots)")}
        if "price_local" not in existing_cols:
            conn.execute("ALTER TABLE lots ADD COLUMN price_local INTEGER")
        if "price_currency" not in existing_cols:
            conn.execute("ALTER TABLE lots ADD COLUMN price_currency TEXT")


def parse_price(price_str: str) -> dict | None:
    """
    Parse a sold_price string into {"currency": str, "amount": int}.

    Returns None if the lot was not sold, has no parseable number, or the
    string is empty.

    For ranges like "$700,000 - $850,000 USD", returns the lower bound.
    Detected currencies: USD, GBP, EUR, CHF, CAD, AUD (and £/€ symbols).
    Anything without an explicit non-USD marker is assumed USD.
    """
    if not price_str:
        return None
    s = str(price_str).strip()

    if any(marker in s.lower() for marker in _NO_PRICE_STRINGS):
        return None
    if not re.search(r'\d', s):
        return None

    # Lower bound for ranges
    if ' - ' in s:
        s = s.split(' - ')[0].strip()

    # Detect currency
    currency = "USD"
    code_match = re.search(r'\b(GBP|EUR|CHF|CAD|AUD)\b', s, re.IGNORECASE)
    if code_match:
        currency = code_match.group(1).upper()
    elif '£' in s:
        currency = "GBP"
    elif '€' in s:
        currency = "EUR"

    # Strip all non-digit characters and parse the first run of digits
    digits = re.sub(r'[^\d]', '', re.sub(r'\b(USD|GBP|EUR|CHF|CAD|AUD)\b', '', s, flags=re.IGNORECASE).replace('$', '').replace('£', '').replace('€', ''))
    if digits:
        try:
            return {"currency": currency, "amount": int(digits)}
        except ValueError:
            pass
    return None


def parse_auction_date(date_str: str) -> str | None:
    """
    Parse an auction date string to YYYY-MM-DD, or None if unparseable.
    Falls back to YYYY-01-01 if only a year can be extracted.

    Handles:
    - "August 18, 2024"
    - "11 - 18 June 2025"  (date ranges — uses the end date)
    - "Lots Close 11 December 2025"
    - "2024"  (year only)
    """
    if not date_str:
        return None
    s = str(date_str).strip()

    # Year-only string like "2024"
    if re.fullmatch(r'20\d{2}', s):
        return f"{s}-01-01"

    # Date range like "11 - 18 June 2025": use the end portion ("18 June 2025")
    range_match = re.match(r'^\d+\s*[-–]\s*(\d+\s+\w+\s+20\d{2})', s)
    if range_match:
        s = range_match.group(1)

    if _DATEUTIL_AVAILABLE:
        try:
            dt = dateutil_parser.parse(s, dayfirst=True, fuzzy=True)
            if 2000 <= dt.year <= 2035:
                return dt.strftime('%Y-%m-%d')
        except Exception:
            pass

    m = re.search(r'\b(20\d{2})\b', s)
    if m:
        return f"{m.group(1)}-01-01"
    return None


def _get_fx_rate(currency: str, date: str) -> float | None:
    """
    Return the exchange rate from `currency` to USD on `date` (YYYY-MM-DD).

    Checks memory cache → SQLite cache → Frankfurter API, in that order.
    Returns None if the rate cannot be determined (network error, unsupported
    currency, no date available).
    """
    if not currency or not date:
        return None
    currency = currency.upper()
    if currency == "USD":
        return 1.0

    key = (currency, date)
    if key in _FX_CACHE:
        return _FX_CACHE[key]

    with get_connection() as conn:
        row = conn.execute(
            "SELECT rate FROM fx_rates WHERE date=? AND from_currency=?",
            (date, currency)
        ).fetchone()
        if row:
            _FX_CACHE[key] = row[0]
            return row[0]

    # Fetch from Frankfurter API
    try:
        resp = requests.get(
            _FX_API.format(date=date),
            params={"from": currency, "to": "USD"},
            timeout=5,
        )
        resp.raise_for_status()
        data = resp.json()
        # Frankfurter returns the closest business day's rate; use the actual date returned
        actual_date = data.get("date", date)
        rate = data["rates"]["USD"]

        with get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fx_rates (date, from_currency, rate) VALUES (?, ?, ?)",
                (actual_date, currency, rate),
            )
            # Also cache under the requested date if it differs (weekend → Friday rate)
            if actual_date != date:
                conn.execute(
                    "INSERT OR REPLACE INTO fx_rates (date, from_currency, rate) VALUES (?, ?, ?)",
                    (date, currency, rate),
                )

        _FX_CACHE[key] = rate
        _FX_CACHE[(currency, actual_date)] = rate
        return rate
    except Exception:
        return None


def save_lots(lots: list) -> dict:
    """
    Insert lots that don't already exist (INSERT OR IGNORE on UNIQUE url).

    For each lot:
    - Parses the sold_price into local currency + amount
    - Fetches the historical USD exchange rate for non-USD prices
    - Stores price_local, price_currency, and price_usd

    Re-saving the same scrape returns {"saved": 0, "skipped": N} — no duplicates created.
    Returns {"saved": N, "skipped": M, "total": T}.
    """
    if not lots:
        return {"saved": 0, "skipped": 0, "total": 0}

    now = datetime.now(timezone.utc).isoformat()
    saved = 0
    skipped = 0

    with get_connection() as conn:
        for lot in lots:
            url = lot.get("url") or None

            # For lots without a URL, deduplicate by key fields
            if not url:
                existing = conn.execute(
                    """SELECT id FROM lots
                       WHERE auction_house=? AND auction_name=? AND car_brand=?
                         AND car_model=? AND sold_price=?""",
                    (
                        lot.get("auction_house", ""),
                        lot.get("auction_name", ""),
                        lot.get("car_brand", ""),
                        lot.get("car_model", ""),
                        lot.get("sold_price", ""),
                    )
                ).fetchone()
                if existing:
                    skipped += 1
                    continue

            date_parsed = parse_auction_date(lot.get("auction_date", ""))
            parsed_price = parse_price(lot.get("sold_price", ""))

            price_local = None
            price_currency = None
            price_usd = None

            if parsed_price:
                price_local = parsed_price["amount"]
                price_currency = parsed_price["currency"]
                if price_currency == "USD":
                    price_usd = price_local
                else:
                    rate = _get_fx_rate(price_currency, date_parsed) if date_parsed else None
                    price_usd = round(price_local * rate) if rate is not None else None

            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO lots
                    (auction_house, auction_name, auction_date, auction_date_parsed,
                     car_brand, car_model, sold_price,
                     price_local, price_currency, price_usd,
                     url, scraped_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lot.get("auction_house", ""),
                    lot.get("auction_name", ""),
                    lot.get("auction_date", ""),
                    date_parsed,
                    lot.get("car_brand", ""),
                    lot.get("car_model", ""),
                    lot.get("sold_price", ""),
                    price_local,
                    price_currency,
                    price_usd,
                    url,
                    now,
                )
            )
            if cursor.rowcount > 0:
                saved += 1
            else:
                skipped += 1

    return {"saved": saved, "skipped": skipped, "total": len(lots)}


def search_lots(brand: str = "", model: str = "", house: str = "",
                limit: int = 200, offset: int = 0) -> dict:
    """
    Search stored lots. All params are optional substring matches (case-insensitive).
    Returns {"results": [...], "total": N}.
    """
    conditions: list[str] = []
    params: list = []

    if brand:
        conditions.append("(car_brand LIKE ? OR car_model LIKE ?)")
        params.extend([f"%{brand}%", f"%{brand}%"])
    if model:
        conditions.append("car_model LIKE ?")
        params.append(f"%{model}%")
    if house:
        conditions.append("auction_house LIKE ?")
        params.append(f"%{house}%")

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    with get_connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM lots {where}", params
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT auction_house, auction_name, auction_date, auction_date_parsed,
                   car_brand, car_model, sold_price,
                   price_local, price_currency, price_usd, url
            FROM lots {where}
            ORDER BY auction_date_parsed DESC, price_usd DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset]
        ).fetchall()

    return {
        "results": [dict(r) for r in rows],
        "total": total,
    }


def get_chart_data(brand: str = "", model: str = "") -> dict:
    """
    Return price history points for charting (only lots with a USD price and date).
    Points include price_local and price_currency so tooltips can show both.
    """
    conditions = ["price_usd IS NOT NULL", "auction_date_parsed IS NOT NULL"]
    params: list = []

    if brand:
        conditions.append("(car_brand LIKE ? OR car_model LIKE ?)")
        params.extend([f"%{brand}%", f"%{brand}%"])
    if model:
        conditions.append("car_model LIKE ?")
        params.append(f"%{model}%")

    where = "WHERE " + " AND ".join(conditions)

    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT auction_date_parsed AS date, price_usd,
                   price_local, price_currency,
                   auction_house, auction_name, url, car_brand, car_model
            FROM lots {where}
            ORDER BY auction_date_parsed ASC
            """,
            params
        ).fetchall()

    points = [dict(r) for r in rows]
    prices = sorted(p["price_usd"] for p in points)
    median_usd = None
    if prices:
        n = len(prices)
        median_usd = (prices[(n - 1) // 2] + prices[n // 2]) // 2

    # Total count including lots without price (for the stats bar)
    count_conditions: list[str] = []
    count_params: list = []
    if brand:
        count_conditions.append("(car_brand LIKE ? OR car_model LIKE ?)")
        count_params.extend([f"%{brand}%", f"%{brand}%"])
    if model:
        count_conditions.append("car_model LIKE ?")
        count_params.append(f"%{model}%")
    count_where = ("WHERE " + " AND ".join(count_conditions)) if count_conditions else ""

    with get_connection() as conn:
        total_count = conn.execute(
            f"SELECT COUNT(*) FROM lots {count_where}", count_params
        ).fetchone()[0]

    return {
        "points": points,
        "median_usd": median_usd,
        "count": total_count,
        "count_with_price": len(points),
    }
