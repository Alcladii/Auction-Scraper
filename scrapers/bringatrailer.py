import re
import time
import datetime
from .base import BaseScraper


class BringATrailer(BaseScraper):
    name = "Bring a Trailer"

    RECENCY_LABELS = {
        "7days": "Last 7 Days",
        "month":  "Last Month",
        "year":   "Last Year",
        "3years": "Last 3 Years",
        "5years": "Last 5 Years",
    }

    # Text patterns to identify each recency button on the BaT results page
    RECENCY_KEYWORDS = {
        "7days": ["7 day", "7day", "last 7", "seven day"],
        "month":  ["last month", "1 month", "one month", "30 day"],
        "year":   ["last year", "1 year", "one year", "12 month"],
        "3years": ["last 3", "3 year", "three year", "36 month"],
        "5years": ["last 5", "5 year", "five year", "60 month"],
    }

    def _year_to_recency(self, year: int) -> str | None:
        """
        Map an auction year to the smallest BaT recency bucket that fully
        covers that calendar year given today's date.
        """
        now = datetime.datetime.now()
        years_ago = now.year - year
        if years_ago < 0:
            return "year"
        if years_ago == 0:
            return "year"
        if years_ago == 1:
            # "Last year" = last 365 days; if we're in Jan/Feb the very start
            # of the previous year falls just outside that window — use 3 years.
            return "3years" if now.month <= 2 else "year"
        if years_ago <= 3:
            return "3years"
        if years_ago <= 5:
            return "5years"
        return None  # too old for BaT recency filters

    # ------------------------------------------------------------------
    # BaseScraper interface
    # ------------------------------------------------------------------

    def get_auctions(self, year: int) -> list[dict]:
        recency = self.credentials.get("bat_recency") or self._year_to_recency(year)
        if not recency:
            return []
        label = self.RECENCY_LABELS.get(recency, recency)
        return [{"name": f"Bring a Trailer {year}", "date": str(year), "code": f"{year}:{recency}"}]

    def get_lots(
        self,
        auction_code: str,
        auction_name: str = "",
        auction_date: str = "",
        progress_callback=None,
    ) -> list[dict]:
        parts = auction_code.split(":", 1)
        target_year = parts[0]
        recency = parts[1] if len(parts) > 1 else "year"

        make  = self.credentials.get("bat_make",  "").strip()
        model = self.credentials.get("bat_model", "").strip()
        search_term = " ".join(filter(None, [make, model]))

        label = self.RECENCY_LABELS.get(recency, recency)
        if progress_callback:
            progress_callback(
                f"BaT: Fetching results ({label}"
                + (f", search: '{search_term}'" if search_term else "")
                + f") filtering for year {target_year}…"
            )

        # Build URL — BaT results page; optionally append search term
        base_url = "https://bringatrailer.com/auctions/results/"
        if search_term:
            base_url += "?s=" + search_term.replace(" ", "+")

        self.page.goto(base_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(4)

        # Apply recency filter via UI
        self._apply_recency_filter(recency, progress_callback)
        time.sleep(3)

        # Scroll / paginate and collect raw listings
        raw_lots = self._scroll_and_extract(target_year, progress_callback)

        if progress_callback:
            progress_callback(f"BaT: {len(raw_lots)} lots matched year {target_year}")

        lots = []
        for item in raw_lots:
            brand, model_name, car_year = self.parse_car_brand_model(item["title"])
            lots.append({
                "auction_house": self.name,
                "auction_name":  auction_name,
                "auction_date":  item.get("date", auction_date),
                "lot_title":     item["title"],
                "car_brand":     brand,
                "car_model":     model_name,
                "car_year":      car_year,
                "sold_price":    item.get("price", ""),
                "url":           item.get("url", ""),
            })
        return lots

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _apply_recency_filter(self, recency: str, progress_callback=None):
        """Find and click the recency filter button on the BaT results page."""
        keywords = self.RECENCY_KEYWORDS.get(recency, [recency])

        result = self.page.evaluate("""(keywords) => {
            // Candidate elements: links, buttons, radio labels, list items
            const candidates = document.querySelectorAll(
                'a, button, label, [role="option"], [role="button"], [role="radio"], li, span'
            );
            for (const el of candidates) {
                const text = (
                    el.innerText ||
                    el.textContent ||
                    el.getAttribute('aria-label') ||
                    ''
                ).trim().toLowerCase();
                for (const kw of keywords) {
                    if (text.includes(kw.toLowerCase())) {
                        el.click();
                        return text;
                    }
                }
            }
            return null;
        }""", keywords)

        if result and progress_callback:
            progress_callback(f"BaT: Clicked recency filter — '{result}'")
        elif progress_callback:
            progress_callback("BaT: Recency filter not found; results may not be scoped")

    def _scroll_and_extract(self, target_year: str, progress_callback=None) -> list[dict]:
        """
        Scroll the page, clicking 'Show More' / 'Load More' as needed, until
        no new items appear.  Then extract listings that match the target year.
        """
        prev_count = 0
        stable_rounds = 0

        for iteration in range(300):
            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.5)

            # Try to click a "show/load more" button
            self.page.evaluate("""() => {
                const btns = document.querySelectorAll('button, a');
                for (const btn of btns) {
                    const text = (btn.innerText || btn.textContent || '').trim().toLowerCase();
                    if (
                        text.includes('show more') ||
                        text.includes('load more') ||
                        text.includes('view more') ||
                        text.includes('more results') ||
                        text.includes('next page')
                    ) {
                        btn.click();
                        return;
                    }
                }
            }""")
            time.sleep(0.5)

            count = self._count_listings()

            if progress_callback and iteration % 15 == 0 and iteration > 0:
                progress_callback(f"BaT: {count} listings loaded…")

            if count == prev_count:
                stable_rounds += 1
                if stable_rounds >= 3:
                    break
            else:
                stable_rounds = 0
            prev_count = count

        if progress_callback:
            progress_callback(f"BaT: Extracting data from {prev_count} listings…")

        return self.page.evaluate(r"""(targetYear) => {
            // --- find listing container elements ---
            let items = [];
            const selectors = [
                '.listing-card:not(.swiper-slide-duplicate)',
                'article[class*="listing"]',
                '[class*="listing-card"]',
                '[class*="auction-item"]',
                '[class*="item-card"]',
                'li[class*="result"]',
            ];
            for (const sel of selectors) {
                const found = document.querySelectorAll(sel);
                if (found.length > 0) { items = Array.from(found); break; }
            }

            // Fallback: group by parent of every /listing/ link
            if (items.length === 0) {
                const links = document.querySelectorAll('a[href*="/listing/"]');
                const parents = new Set();
                for (const link of links) {
                    const p = link.closest('article, li, div') || link.parentElement;
                    if (p) parents.add(p);
                }
                items = Array.from(parents);
            }

            const seen = new Set();
            const results = [];

            for (const item of items) {
                // URL
                const linkEl =
                    item.querySelector('a[href*="/listing/"]') ||
                    (item.tagName === 'A' && item.href && item.href.includes('/listing/') ? item : null);
                const href = linkEl ? (linkEl.getAttribute('href') || linkEl.href || '') : '';
                if (!href || seen.has(href)) continue;
                seen.add(href);

                // Title — prefer an explicit title/heading element
                const titleEl =
                    item.querySelector('h1, h2, h3, h4, [class*="title"], [class*="heading"]') ||
                    item.querySelector('a:not([class*="image"]):not([class*="photo"])');
                const title = (titleEl?.innerText || titleEl?.textContent || '').trim();
                if (!title || title.length < 4) continue;

                // Full item text for date/price extraction
                const allText = item.innerText || item.textContent || '';

                // --- Date ---
                // Patterns: "on 1/15/25", "on 01/15/2025", bare "1/15/25"
                let date = '';
                const dm = allText.match(/on\s+(\d{1,2}\/\d{1,2}\/\d{2,4})/i)
                         || allText.match(/(\d{1,2}\/\d{1,2}\/\d{2,4})/);
                if (dm) {
                    const raw = dm[1];
                    const p = raw.split('/');
                    // Normalize to 4-digit year
                    if (p[2] && p[2].length === 2) p[2] = '20' + p[2];
                    date = p.join('/');
                }

                // Year filter — only include lots whose date falls in targetYear
                if (date) {
                    const yearPart = date.split('/')[2] || '';
                    if (yearPart && yearPart !== targetYear) continue;
                }

                // --- Price ---
                let price = '';
                const pm = allText.match(
                    /(?:sold\s+for|bid\s+to)\s+(?:USD\s*)?\$?([\d,]+)/i
                );
                if (pm) price = 'USD $' + pm[1];

                results.push({ title, href, price, date });
            }
            return results;
        }""", target_year)

    def _count_listings(self) -> int:
        """Return the number of listing containers currently on the page."""
        return self.page.evaluate("""() => {
            const selectors = [
                '.listing-card:not(.swiper-slide-duplicate)',
                'article[class*="listing"]',
                '[class*="listing-card"]',
                '[class*="auction-item"]',
                '[class*="item-card"]',
                'li[class*="result"]',
            ];
            for (const sel of selectors) {
                const n = document.querySelectorAll(sel).length;
                if (n > 0) return n;
            }
            // Fallback: count unique /listing/ links
            const links = document.querySelectorAll('a[href*="/listing/"]');
            return new Set(Array.from(links).map(l => l.href)).size;
        }""")
