import math
import time

import requests as _requests

from .base import BaseScraper


class Mecum(BaseScraper):
    name = "Mecum"

    # Algolia search config (public search-only key embedded in Mecum's frontend)
    _ALGOLIA_APP_ID = "U6CFCQ7V52"
    _ALGOLIA_API_KEY = "0291c46cde807bcb428a021a96138fcb"
    _ALGOLIA_INDEX = "wp_posts_lot_highest_bid_desc"
    _ALGOLIA_URL = "https://u6cfcq7v52-dsn.algolia.net/1/indexes/*/queries"
    _ALGOLIA_FILTERS = "taxonomies.run_date.timestamp<1771718400 OR sold=1 OR bid_goes_on=1"
    _HITS_PER_PAGE = 100  # Algolia max for efficiency

    def __init__(self, page, credentials=None):
        super().__init__(page, credentials)
        self._logged_in = False
        self._http = _requests.Session()
        self._http.headers.update({
            "x-algolia-application-id": self._ALGOLIA_APP_ID,
            "x-algolia-api-key": self._ALGOLIA_API_KEY,
            "content-type": "application/json",
        })

    @staticmethod
    def is_car_lot(lot: dict) -> bool:
        """Use Mecum's own lot_type taxonomy — only keep 'Auto' lots."""
        return lot.get("lot_type", "") == "Auto"

    # ------------------------------------------------------------------
    # Login (browser-based, for app UX / credential verification)
    # ------------------------------------------------------------------

    def login(self, progress_callback=None):
        """Log in to Mecum via the inline panel on www.mecum.com."""
        email = self.credentials.get("email", "")
        password = self.credentials.get("password", "")
        if not email or not password:
            return False

        log = progress_callback or (lambda msg: None)
        log("Mecum: Logging in...")

        try:
            self.page.goto("https://www.mecum.com/", wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)

            self.page.locator("button.NavButton_navButton__is4TD").last.click()
            time.sleep(2)

            self.page.locator("#email").fill(email)
            self.page.locator("#password").fill(password)
            self.page.locator("button[type='submit']").click()
            time.sleep(4)

            nav_text = self.page.evaluate(
                "() => document.querySelector('button.NavButton_navButton__is4TD')?.innerText?.trim() || ''"
            )
            if "sign up" not in nav_text.lower() and "log in" not in nav_text.lower():
                log("Mecum: Logged in successfully.")
                self._logged_in = True
                return True

            page_text = self.page.inner_text("body")
            if "credentials do not match" in page_text.lower() or "invalid" in page_text.lower():
                log("Mecum: Login failed — invalid credentials.")
            else:
                log(f"Mecum: Login may have failed (nav: {nav_text!r}).")
            return False

        except Exception as e:
            log(f"Mecum: Login error — {e}")
            return False

    # ------------------------------------------------------------------
    # Direct Algolia API calls
    # ------------------------------------------------------------------

    def _algolia(self, query: dict) -> dict:
        """POST a single query to Algolia and return the first result object."""
        resp = self._http.post(
            self._ALGOLIA_URL,
            json={"requests": [query]},
            timeout=20,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return results[0] if results else {}

    # ------------------------------------------------------------------
    # Public scraper interface
    # ------------------------------------------------------------------

    def get_auctions(self, year: int) -> list[dict]:
        """Return all auctions for the given year from Algolia facets."""
        result = self._algolia({
            "indexName": self._ALGOLIA_INDEX,
            "facets": ["taxonomies.auction_tax.name"],
            "hitsPerPage": 0,
            "filters": self._ALGOLIA_FILTERS,
        })

        auction_facet = result.get("facets", {}).get("taxonomies.auction_tax.name", {})
        year_suffix = f" {year}"

        auctions = []
        for auction_key in sorted(auction_facet.keys()):
            parts = auction_key.split("|")
            auction_name = parts[0].strip()
            if not auction_name.endswith(year_suffix) or len(parts) < 3:
                continue
            auctions.append({
                "name": auction_name,
                "date": str(year),
                "code": auction_key,
            })

        return auctions

    def get_lots(self, auction_code: str, auction_name: str = "", auction_date: str = "", progress_callback=None) -> list[dict]:
        """Paginate through Algolia to collect all lots for an auction."""
        log = progress_callback or (lambda msg: None)
        display_name = auction_code.split("|")[0].strip() if "|" in auction_code else auction_name

        all_lots = []
        page_num = 0  # Algolia uses 0-based page index

        while True:
            result = self._algolia({
                "indexName": self._ALGOLIA_INDEX,
                "facetFilters": [[f"taxonomies.auction_tax.name:{auction_code}"]],
                "filters": self._ALGOLIA_FILTERS,
                "hitsPerPage": self._HITS_PER_PAGE,
                "page": page_num,
                "attributesToRetrieve": [
                    "post_title", "permalink",
                    "hammer_price_meta", "sold", "bid_goes_on",
                    "taxonomies.lot_type",
                ],
            })

            hits = result.get("hits", [])
            nb_hits = result.get("nbHits", 0)
            hits_per_page = result.get("hitsPerPage", self._HITS_PER_PAGE) or self._HITS_PER_PAGE
            total_pages = math.ceil(nb_hits / hits_per_page) if nb_hits else 0

            if not hits:
                break

            log(f"  {display_name}: page {page_num + 1}/{total_pages} ({len(hits)} lots)")

            for hit in hits:
                title = hit.get("post_title", "").strip()
                if not title:
                    continue

                brand, model, car_year = self.parse_car_brand_model(title)
                permalink = hit.get("permalink", "")
                lot_url = (
                    f"https://www.mecum.com{permalink}"
                    if permalink and not permalink.startswith("http")
                    else permalink
                )

                raw_price = hit.get("hammer_price_meta")
                if raw_price:
                    price = f"${raw_price:,}"
                elif hit.get("bid_goes_on"):
                    price = "Bid Goes On"
                else:
                    price = ""

                lot_types = hit.get("taxonomies", {}).get("lot_type", [])
                lot_type = lot_types[0].get("name", "") if lot_types else ""

                all_lots.append({
                    "auction_house": self.name,
                    "auction_name": display_name,
                    "auction_date": auction_date,
                    "lot_title": title,
                    "car_brand": brand,
                    "car_model": model,
                    "car_year": car_year,
                    "sold_price": price,
                    "url": lot_url,
                    "lot_type": lot_type,
                })

            if page_num + 1 >= total_pages:
                break

            page_num += 1

        return all_lots

    def scrape_year(self, year: int, progress_callback=None, cars_only=True,
                    auction_filter: list | None = None) -> list[dict]:
        """Login (if credentials set), then scrape all auctions for the year."""
        log = progress_callback or (lambda msg: None)

        if not self._logged_in and self.credentials.get("email") and self.credentials.get("password"):
            self.login(progress_callback=progress_callback)

        log(f"Fetching auctions for {year}...")
        auctions = self.get_auctions(year)

        if auction_filter is not None:
            auctions = [a for a in auctions if a.get("code") in auction_filter]

        log(f"Found {len(auctions)} auctions for {year}")

        all_lots = []
        for i, auction in enumerate(auctions):
            name = auction.get("name", auction.get("code", "Unknown"))
            date = auction.get("date", "")
            code = auction.get("code", "")

            log(f"Scraping {name} ({i + 1}/{len(auctions)})...")
            try:
                lots = self.get_lots(code, auction_name=name, auction_date=date, progress_callback=progress_callback)
                if cars_only:
                    before = len(lots)
                    lots = [l for l in lots if self.is_car_lot(l)]
                    filtered_out = before - len(lots)
                    msg = f"  Got {len(lots)} cars from {name}"
                    if filtered_out:
                        msg += f" ({filtered_out} non-car items filtered)"
                    log(msg)
                else:
                    log(f"  Got {len(lots)} lots from {name}")
                all_lots.extend(lots)
            except Exception as e:
                log(f"  Error scraping {name}: {e}")

        return all_lots
