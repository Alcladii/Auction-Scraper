# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the App

```bash
source venv/bin/activate && python app.py
# Open http://localhost:5001
```

Install dependencies (first time):
```bash
pip install -r requirements.txt
playwright install chromium
```

Mecum credentials go in `.env` (see `.env.example`) or are entered in the UI.

## Architecture

Flask single-page app (`app.py`) that launches a Playwright chromium browser in a background thread per scrape job. Progress is streamed to the UI via SSE (`/api/status/<job_id>`). Results are kept in a global `jobs` dict until exported as CSV (`/api/export/<job_id>`).

### Adding a New Scraper

1. Create `scrapers/yourhouse.py` subclassing `BaseScraper`
2. Implement `get_auctions(year) -> list[{name, date, code}]` and `get_lots(code, auction_name, auction_date, progress_callback) -> list[lot_dict]`
3. Register in `scrapers/__init__.py` under both `SCRAPERS` and `SCRAPER_NAMES`

Each lot dict must have keys: `auction_house`, `auction_name`, `auction_date`, `car_brand`, `car_model`, `sold_price`, `url`.

### BaseScraper helpers

- `parse_car_brand_model(title)` — strips leading year, matches ~77 known brands, returns `(brand, model)`
- `is_car_lot(lot)` — returns False if lot name contains any `NON_CAR_KEYWORDS` or has no brand; used by `scrape_year()` when `cars_only=True`
- `scrape_year(year, progress_callback, cars_only)` — orchestrates `get_auctions` → `get_lots` loop; subclasses rarely need to override this (Mecum does to prepend login)

## Scraper-Specific Notes

### RM Sotheby's
- Auction list from `https://rmsothebys.com/results/{year}` — scrolls page to trigger lazy load, then extracts `a[href*="/auctions/"][href*="/lots/"]`
- Lots via intercepted `SearchLots` API response on first page load, then paginated via `POST /api/search/SearchLots` from within `page.evaluate()`

### Bonhams
- **Domain is `cars.bonhams.com`** (not www). The two look identical but www 404s on auction pages.
- Auction list requires clicking "Load 24 more" button in a loop (AJAX, not `?page=N`)
- Lot data from schema.org JSON-LD (`SaleEvent > AggregateOffer > offers[]`) — paginated at 48 lots/page via `?page=N` on the auction URL

### Gooding
- All lots (all years) live at `https://www.goodingco.com/lots/?filtersInput[auctionYear][0]={year}`
- Intercepts `GetVehiclesAndFilters` GraphQL XHR to capture URL template + auth headers, then paginates using Python `requests.Session` (CORS blocks `fetch()` inside `page.evaluate()`)
- Injects `itemType: ["Cars"]` into the GraphQL variables to stay under the server's 1000-item hard cap
- Pagination key in variables is `pageNumber` (not `page`)
- Fallback `_scroll_scrape()` used if GraphQL capture fails

### Mecum
- **No DOM scraping for lots** — calls Algolia directly: App ID `U6CFCQ7V52`, public key `0291c46cde807bcb428a021a96138fcb`, index `wp_posts_lot_highest_bid_desc`
- Auction list from Algolia facet `taxonomies.auction_tax.name`; each facet key is `"Name|startTs|endTs"`
- Prices in `hammer_price_meta` (integer, public — no login required for data)
- Login (optional, for UX): click nav button on `www.mecum.com`, fill `#email`/`#password` — do **not** navigate directly to `my.mecum.com/login` (session cookies won't transfer)
- Algolia pagination is 0-based; 100 hits/page

### Broad Arrow
- Auction event pages at `/events/event/{Name}`, identified by `id={year}` attribute on `a.content-col`
- Lots at `/vehicles/results?q[...]` — navigate via "View Lots" link on the event page
- Extract vehicle URLs via `a[href*="/vehicles/"]`; pagination via `rel="next"` links
- Vehicle URL code segment (e.g. `am25_r008`) encodes auction + year; `(\d{2})` from this gives the year

### Bring a Trailer
- Single virtual auction per year; scrolls `/auctions/results/` and clicks "Show More" to load
- Year filtering from date in `.item-results` text (`MM/DD/YY` format, where `YY` → `20YY`)
