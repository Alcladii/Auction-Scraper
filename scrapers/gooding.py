import json
import time
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

import requests as _requests

from .base import BaseScraper


class Gooding(BaseScraper):
    name = "Gooding & Company"

    def get_auctions(self, year: int) -> list[dict]:
        """Gooding lists all lots on /lots filtered by year."""
        return [{"name": f"Gooding {year} (All Auctions)", "date": str(year), "code": str(year)}]

    @staticmethod
    def is_car_lot(lot: dict) -> bool:
        """Use Gooding's own itemType field — only keep 'Cars'."""
        return lot.get("item_type", "") == "Cars"

    def get_lots(self, auction_code: str, auction_name: str = "", auction_date: str = "", progress_callback=None) -> list[dict]:
        year = auction_code
        log = progress_callback or (lambda msg: None)
        page_url = f"https://www.goodingco.com/lots/?filtersInput[auctionYear][0]={year}&sortBy=ENDING_SOONEST"

        # Capture the GraphQL request URL, headers, and page-0 response from the browser
        gql_url = [None]
        gql_headers = [None]
        first_response = [None]

        def on_request(request):
            if "GetVehiclesAndFilters" in request.url and gql_url[0] is None:
                gql_url[0] = request.url
                gql_headers[0] = dict(request.headers)

        def on_response(response):
            if "GetVehiclesAndFilters" in response.url and first_response[0] is None:
                try:
                    first_response[0] = response.json()
                except Exception:
                    pass

        self.page.on("request", on_request)
        self.page.on("response", on_response)
        self.page.goto(page_url, wait_until="networkidle", timeout=45000)
        time.sleep(3)
        self.page.remove_listener("request", on_request)
        self.page.remove_listener("response", on_response)

        if not gql_url[0] or not first_response[0]:
            log("  GraphQL not captured, falling back to scroll-loading")
            return self._scroll_scrape(log)

        # Parse variables template from captured URL
        parsed = urlparse(gql_url[0])
        params = parse_qs(parsed.query, keep_blank_values=True)
        variables = json.loads(params["variables"][0])

        # Filter to Cars only at the API level — keeps results under the 1000-item cap
        if isinstance(variables.get("filtersInput"), dict):
            variables["filtersInput"]["itemType"] = ["Cars"]

        # Determine which key controls pagination
        pagination_key = "pageNumber" if "pageNumber" in variables else "page"

        # Re-fetch page 0 with Cars filter applied (browser response had no itemType filter)
        v0 = dict(variables)
        v0[pagination_key] = 0
        p0_params = dict(params)
        p0_params["variables"] = [json.dumps(v0, separators=(",", ":"))]
        p0_url = urlunparse(parsed._replace(query=urlencode(p0_params, doseq=True)))
        try:
            r0 = session.get(p0_url, timeout=20)
            r0.raise_for_status()
            gv = ((r0.json() or {}).get("data", {}).get("getVehicles") or {})
        except Exception:
            gv = (first_response[0].get("data", {}).get("getVehicles") or {})

        nb_hits = gv.get("nbHits", 0)
        nb_pages = gv.get("nbPages", 0)
        hits_per_page = gv.get("hitsPerPage", 15)
        all_vehicles = list(gv.get("vehicles") or [])

        import math
        # nbPages can be under-reported; derive a safe upper bound from nbHits
        safe_max_pages = max(nb_pages, math.ceil(nb_hits / max(hits_per_page, 1))) + 5
        log(f"  Total: {nb_hits} lots, fetching up to {safe_max_pages} pages ({hits_per_page}/page)")

        # Use Python requests for pages 1-N, forwarding the browser's auth headers
        session = _requests.Session()
        # Forward captured headers, skipping hop-by-hop headers that break requests
        skip = {"host", "content-length", "transfer-encoding", "connection",
                "accept-encoding", "sec-fetch-dest", "sec-fetch-mode",
                "sec-fetch-site", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"}
        if gql_headers[0]:
            session.headers.update({
                k: v for k, v in gql_headers[0].items()
                if k.lower() not in skip
            })

        for page_num in range(1, safe_max_pages):
            v = dict(variables)
            v[pagination_key] = page_num
            new_params = dict(params)
            new_params["variables"] = [json.dumps(v, separators=(",", ":"))]
            call_url = urlunparse(parsed._replace(query=urlencode(new_params, doseq=True)))

            try:
                resp = session.get(call_url, timeout=20)
                resp.raise_for_status()
                body = resp.json()
                vehicles = (body or {}).get("data", {}).get("getVehicles") or {}
                vehicles = vehicles.get("vehicles") or []
                if not vehicles:
                    break
                all_vehicles.extend(vehicles)
            except Exception as e:
                log(f"  Error on page {page_num}: {e}")
                break

            if len(all_vehicles) >= nb_hits:
                break

            if page_num % 10 == 0:
                log(f"  Page {page_num + 1} ({len(all_vehicles)}/{nb_hits})")

        return self._vehicles_to_lots(all_vehicles, auction_date)

    def _vehicles_to_lots(self, vehicles: list, auction_date: str) -> list[dict]:
        lots = []
        for v in vehicles:
            title = (v.get("title") or "").strip()
            if not title:
                continue

            make = (v.get("make") or "").strip()
            model_name = (v.get("model") or "").strip()
            if make:
                _, _, car_year = self.parse_car_brand_model(title)
                brand, model = make, model_name
            else:
                brand, model, car_year = self.parse_car_brand_model(title)

            slug = v.get("slug") or ""
            lot_url = f"https://www.goodingco.com/lot/{slug}/" if slug else ""

            sale_price = v.get("salePrice") or ""
            currency = v.get("currency") or "USD"
            if sale_price and str(sale_price).replace(".", "").isdigit():
                try:
                    symbol = "$" if currency == "USD" else f"{currency} "
                    price = f"{symbol}{float(sale_price):,.0f}"
                except (ValueError, TypeError):
                    price = str(sale_price)
            else:
                price = str(sale_price) if sale_price else ""

            lots.append({
                "auction_house": self.name,
                "auction_name": v.get("auctionName") or "",
                "auction_date": auction_date,
                "lot_title": title,
                "car_brand": brand,
                "car_model": model,
                "car_year": car_year,
                "sold_price": price,
                "url": lot_url,
                "item_type": v.get("itemType") or "",
            })
        return lots

    # ------------------------------------------------------------------
    # Fallback: scroll-load DOM cards (used if GraphQL capture fails)
    # ------------------------------------------------------------------

    def _scroll_scrape(self, log) -> list[dict]:
        self.page.evaluate("""() => {
            const el = document.querySelector('#onetrust-consent-sdk');
            if (el) el.remove();
        }""")
        time.sleep(0.5)

        all_lots = []
        seen_hrefs = set()
        no_new_lots = 0

        for _ in range(300):
            cards = self._extract_cards()
            prev_count = len(seen_hrefs)

            for lot in cards:
                if lot["url"] in seen_hrefs:
                    continue
                seen_hrefs.add(lot["url"])
                all_lots.append(lot)

            if len(seen_hrefs) == prev_count:
                no_new_lots += 1
                if no_new_lots >= 10:
                    break
            else:
                no_new_lots = 0

            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.5)

        log(f"  Scroll-loaded {len(all_lots)} lots")
        return all_lots

    def _extract_cards(self) -> list[dict]:
        raw = self.page.evaluate(r'''() => {
            const items = document.querySelectorAll('[class*="appVehicleCard"]');
            return Array.from(items).map(el => {
                const modelDiv = el.querySelector('[class*="model"][class*="letterSpace"]');
                const priceDiv = el.querySelector('[class*="price"], [class*="estimate"]');
                const auctionEl = el.querySelector('[class*="auctionLink"]');
                const href = el.querySelector('a[href*="/lot/"]')?.getAttribute('href') || '';
                return {
                    model: modelDiv?.innerText?.trim() || '',
                    price: priceDiv?.innerText?.trim() || '',
                    auction: auctionEl?.innerText?.trim() || '',
                    href,
                };
            });
        }''')

        lots = []
        for card in raw:
            car_name = card["model"]
            if not car_name:
                continue
            brand, model = self.parse_car_brand_model(car_name)
            href = card["href"].split("?")[0]
            lot_url = f"https://www.goodingco.com{href}" if href else ""
            lots.append({
                "auction_house": self.name,
                "auction_name": card.get("auction", ""),
                "auction_date": "",
                "car_brand": brand,
                "car_model": model,
                "sold_price": card.get("price", ""),
                "url": lot_url,
                "item_type": "",
            })
        return lots
