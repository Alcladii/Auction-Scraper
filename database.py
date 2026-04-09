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
    lot_title           TEXT,
    car_brand           TEXT NOT NULL,
    car_model           TEXT NOT NULL,
    car_year            INTEGER,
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
        if "lot_title" not in existing_cols:
            conn.execute("ALTER TABLE lots ADD COLUMN lot_title TEXT")
        if "car_year" not in existing_cols:
            conn.execute("ALTER TABLE lots ADD COLUMN car_year INTEGER")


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

    # Detect currency — use \b only on the left side so "CHF138,000" also matches
    currency = "USD"
    code_match = re.search(r'\b(GBP|EUR|CHF|CAD|AUD)', s, re.IGNORECASE)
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


def _prefetch_fx_rates(lots: list) -> None:
    """
    Pre-parse all lots and batch-fetch any missing FX rates so that save_lots()
    only makes one HTTP request per unique (currency, date) pair rather than one
    per lot.  Rates are stored in the SQLite cache and _FX_CACHE so subsequent
    calls to _get_fx_rate() return immediately from memory.
    """
    needed: set[tuple[str, str]] = set()
    for lot in lots:
        price_info = parse_price(lot.get("sold_price", ""))
        if not price_info or price_info["currency"] == "USD":
            continue
        date_parsed = parse_auction_date(lot.get("auction_date", ""))
        if date_parsed:
            needed.add((price_info["currency"].upper(), date_parsed))

    # Remove pairs already in memory cache
    missing = {pair for pair in needed if pair not in _FX_CACHE}
    if not missing:
        return

    # Check SQLite cache for remaining pairs
    with get_connection() as conn:
        for currency, date in list(missing):
            row = conn.execute(
                "SELECT rate FROM fx_rates WHERE date=? AND from_currency=?",
                (date, currency)
            ).fetchone()
            if row:
                _FX_CACHE[(currency, date)] = row[0]
                missing.discard((currency, date))

    # Fetch only the truly uncached pairs from the API
    for currency, date in missing:
        _get_fx_rate(currency, date)


def save_lots(lots: list) -> dict:
    """
    Insert lots that don't already exist (INSERT OR IGNORE on UNIQUE url).

    FX rates are batch-fetched up front (one HTTP call per unique currency+date
    pair) so the insert loop never blocks on network I/O.

    Re-saving the same scrape returns {"saved": 0, "skipped": N} — no duplicates.
    Returns {"saved": N, "skipped": M, "total": T}.
    """
    if not lots:
        return {"saved": 0, "skipped": 0, "total": 0}

    # Fetch all needed FX rates in one pass before touching the DB
    _prefetch_fx_rates(lots)

    now = datetime.now(timezone.utc).isoformat()
    saved = 0
    updated = 0
    skipped = 0

    with get_connection() as conn:
        for lot in lots:
            url = lot.get("url") or None
            lot_title = lot.get("lot_title") or None
            car_year = lot.get("car_year") or None
            new_sold_price = lot.get("sold_price", "")

            date_parsed = parse_auction_date(lot.get("auction_date", ""))
            parsed_price = parse_price(new_sold_price)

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

            # --- Try to find an existing record ---
            existing = None
            if url:
                existing = conn.execute(
                    "SELECT id, car_year, lot_title, sold_price, price_usd FROM lots WHERE url = ?",
                    (url,)
                ).fetchone()
            else:
                existing = conn.execute(
                    """SELECT id, car_year, lot_title, sold_price, price_usd FROM lots
                       WHERE auction_house=? AND auction_name=? AND car_brand=?
                         AND car_model=? AND sold_price=?""",
                    (
                        lot.get("auction_house", ""),
                        lot.get("auction_name", ""),
                        lot.get("car_brand", ""),
                        lot.get("car_model", ""),
                        new_sold_price,
                    )
                ).fetchone()

            if existing:
                # Build an update for any fields that are newly available or changed
                updates: dict = {}

                if car_year is not None and existing["car_year"] is None:
                    updates["car_year"] = car_year
                if lot_title is not None and existing["lot_title"] is None:
                    updates["lot_title"] = lot_title
                # Update price fields if the sold_price changed (e.g. estimate → actual)
                if new_sold_price and new_sold_price != existing["sold_price"]:
                    updates["sold_price"] = new_sold_price
                    updates["price_local"] = price_local
                    updates["price_currency"] = price_currency
                    updates["price_usd"] = price_usd
                elif price_usd is not None and existing["price_usd"] is None:
                    updates["price_local"] = price_local
                    updates["price_currency"] = price_currency
                    updates["price_usd"] = price_usd

                if updates:
                    set_clause = ", ".join(f"{k} = ?" for k in updates)
                    conn.execute(
                        f"UPDATE lots SET {set_clause} WHERE id = ?",
                        [*updates.values(), existing["id"]]
                    )
                    updated += 1
                else:
                    skipped += 1
                continue

            # --- No existing record — insert fresh ---
            conn.execute(
                """
                INSERT INTO lots
                    (auction_house, auction_name, auction_date, auction_date_parsed,
                     lot_title, car_brand, car_model, car_year, sold_price,
                     price_local, price_currency, price_usd,
                     url, scraped_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lot.get("auction_house", ""),
                    lot.get("auction_name", ""),
                    lot.get("auction_date", ""),
                    date_parsed,
                    lot_title,
                    lot.get("car_brand", ""),
                    lot.get("car_model", ""),
                    car_year,
                    new_sold_price,
                    price_local,
                    price_currency,
                    price_usd,
                    url,
                    now,
                )
            )
            saved += 1

    return {"saved": saved, "updated": updated, "skipped": skipped, "total": len(lots)}


def backfill_rms_not_sold() -> int:
    """
    RM Sotheby's returns the pre-sale estimate range (e.g. "$700,000 - $850,000 USD")
    for lots that were not sold.  Earlier scrapes stored these as prices.
    This backfill appends " (Not Sold)" to the sold_price and NULLs out the price
    columns so they don't distort price analytics.
    Safe to call every startup — skips rows already tagged.
    Returns count of rows updated.
    """
    with get_connection() as conn:
        result = conn.execute(
            """
            UPDATE lots
            SET sold_price    = sold_price || ' (Not Sold)',
                price_local   = NULL,
                price_currency = NULL,
                price_usd     = NULL
            WHERE auction_house = 'RM Sotheby''s'
              AND sold_price LIKE '% - %'
              AND sold_price NOT LIKE '%(Not Sold)%'
            """
        )
        return result.rowcount


def get_filter_options() -> dict:
    """
    Return distinct values for all filter dropdowns.
    models_by_brand is a dict {brand: [model, ...]} for dynamic model filtering.
    """
    with get_connection() as conn:
        brands = [r[0] for r in conn.execute(
            "SELECT DISTINCT car_brand FROM lots WHERE car_brand != '' ORDER BY car_brand"
        ).fetchall()]

        models_by_brand: dict[str, list[str]] = {}
        for row in conn.execute(
            "SELECT DISTINCT car_brand, car_model FROM lots"
            " WHERE car_brand != '' AND car_model != '' ORDER BY car_brand, car_model"
        ).fetchall():
            models_by_brand.setdefault(row[0], []).append(row[1])

        auction_houses = [r[0] for r in conn.execute(
            "SELECT DISTINCT auction_house FROM lots WHERE auction_house != '' ORDER BY auction_house"
        ).fetchall()]

        car_years = [r[0] for r in conn.execute(
            "SELECT DISTINCT car_year FROM lots WHERE car_year IS NOT NULL ORDER BY car_year DESC"
        ).fetchall()]

        auction_years = [r[0] for r in conn.execute(
            "SELECT DISTINCT CAST(strftime('%Y', auction_date_parsed) AS INTEGER) AS yr"
            " FROM lots WHERE auction_date_parsed IS NOT NULL ORDER BY yr DESC"
        ).fetchall() if r[0]]

    return {
        "brands": brands,
        "models_by_brand": models_by_brand,
        "auction_houses": auction_houses,
        "car_years": car_years,
        "auction_years": auction_years,
    }


def search_lots(brand: str = "", model: str = "", house: str = "",
                car_year: int | None = None, auction_year: int | None = None,
                limit: int = 200, offset: int = 0) -> dict:
    """
    Search stored lots. All params are optional (case-insensitive substring for text,
    exact match for car_year / auction_year).
    Returns {"results": [...], "total": N}.
    """
    conditions: list[str] = []
    params: list = []

    if brand:
        conditions.append("car_brand LIKE ?")
        params.append(f"%{brand}%")
    if model:
        conditions.append("car_model LIKE ?")
        params.append(f"%{model}%")
    if house:
        conditions.append("auction_house LIKE ?")
        params.append(f"%{house}%")
    if car_year:
        conditions.append("car_year = ?")
        params.append(car_year)
    if auction_year:
        conditions.append("strftime('%Y', auction_date_parsed) = ?")
        params.append(str(auction_year))

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    with get_connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM lots {where}", params
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT auction_house, auction_name, auction_date, auction_date_parsed,
                   lot_title, car_brand, car_model, car_year, sold_price,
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


def backfill_prices() -> int:
    """
    For rows where price_local and price_currency are set but price_usd is NULL,
    fetch the historical FX rate and update price_usd.
    Safe to call every startup — only touches rows where price_usd IS NULL.
    Returns count of rows updated.
    """
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT id, price_local, price_currency, auction_date_parsed
            FROM lots
            WHERE price_local IS NOT NULL
              AND price_currency IS NOT NULL
              AND price_usd IS NULL
        """).fetchall()

    updated = 0
    for row in rows:
        if row["price_currency"] == "USD":
            price_usd = row["price_local"]
        else:
            rate = _get_fx_rate(row["price_currency"], row["auction_date_parsed"])
            if rate is None:
                continue
            price_usd = round(row["price_local"] * rate)

        with get_connection() as conn:
            conn.execute("UPDATE lots SET price_usd=? WHERE id=?", (price_usd, row["id"]))
        updated += 1

    return updated


def get_chart_data(brand: str = "", model: str = "",
                   car_year: int | None = None, auction_year: int | None = None) -> dict:
    """
    Return price history points for charting (only lots with a USD price and date).
    Points include price_local and price_currency so tooltips can show both.
    """
    conditions = ["price_usd IS NOT NULL", "auction_date_parsed IS NOT NULL"]
    params: list = []

    if brand:
        conditions.append("car_brand LIKE ?")
        params.append(f"%{brand}%")
    if model:
        conditions.append("car_model LIKE ?")
        params.append(f"%{model}%")
    if car_year:
        conditions.append("car_year = ?")
        params.append(car_year)
    if auction_year:
        conditions.append("strftime('%Y', auction_date_parsed) = ?")
        params.append(str(auction_year))

    where = "WHERE " + " AND ".join(conditions)

    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT auction_date_parsed AS date, price_usd,
                   price_local, price_currency,
                   auction_house, auction_name, url, car_brand, car_model, car_year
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
        count_conditions.append("car_brand LIKE ?")
        count_params.append(f"%{brand}%")
    if model:
        count_conditions.append("car_model LIKE ?")
        count_params.append(f"%{model}%")
    if car_year:
        count_conditions.append("car_year = ?")
        count_params.append(car_year)
    if auction_year:
        count_conditions.append("strftime('%Y', auction_date_parsed) = ?")
        count_params.append(str(auction_year))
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
