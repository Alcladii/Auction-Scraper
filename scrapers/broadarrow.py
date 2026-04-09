import time
from .base import BaseScraper


class BroadArrow(BaseScraper):
    name = "Broad Arrow"

    def get_auctions(self, year: int) -> list[dict]:
        """Scrape /past-auctions and return all auction events for the given year."""
        self.page.goto(
            "https://www.broadarrowauctions.com/past-auctions",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        time.sleep(4)

        # Scroll to load all auction cards (lazy loading)
        for _ in range(10):
            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.0)

        year_str = str(year)
        auctions = self.page.evaluate("""([yearStr]) => {
            const results = [];
            // Each auction card is: <a class="content-col show-past" id="{year}" href="/events/event/{Name}">
            const links = document.querySelectorAll('a.content-col[href^="/events/event/"]');
            for (const link of links) {
                if (link.getAttribute('id') !== yearStr) continue;
                const href = link.getAttribute('href');
                const name = link.innerText?.trim().split('\\n')[0].trim() || href.split('/').pop();
                results.push({ name, href });
            }
            return results;
        }""", [year_str])

        result = []
        for a in auctions:
            href = a["href"]
            full_url = (
                f"https://www.broadarrowauctions.com{href}"
                if href.startswith("/")
                else href
            )
            result.append({
                "name": a["name"] or f"Broad Arrow {year}",
                "date": year_str,
                "code": full_url,
            })

        return result

    def get_lots(self, auction_code: str, auction_name: str = "", auction_date: str = "", progress_callback=None) -> list[dict]:
        """
        Navigate to an auction event page, click "View Lots", then scrape all vehicle cards.
        auction_code is the full event URL, e.g.:
          https://www.broadarrowauctions.com/events/event/Global%20Icons:%20Europe%20Online
        """
        # Step 1: Go to the event page and find the "View Lots" link
        self.page.goto(auction_code, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        lots_url = self.page.evaluate("""() => {
            const a = document.querySelector('a[title="View Lots"]');
            return a ? a.href : null;
        }""")

        if not lots_url:
            return []

        # Step 2: Navigate to the lots page (e.g. /vehicles/results?q[branch_id_eq]=32&...)
        self.page.goto(lots_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(4)

        all_lots = []
        seen = set()

        while True:
            # Scroll to trigger lazy loading
            for _ in range(8):
                self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                time.sleep(1.0)

            cards = self._extract_vehicle_cards()

            new_count = 0
            for card in cards:
                key = card["href"]
                if not key or key in seen:
                    continue
                seen.add(key)

                title = card["title"]
                if not title:
                    continue

                brand, model, car_year = self.parse_car_brand_model(title)
                href = card["href"]
                lot_url = (
                    f"https://www.broadarrowauctions.com{href}"
                    if href.startswith("/")
                    else href
                )

                all_lots.append({
                    "auction_house": self.name,
                    "auction_name": auction_name,
                    "auction_date": auction_date,
                    "lot_title": title,
                    "car_brand": brand,
                    "car_model": model,
                    "car_year": car_year,
                    "sold_price": card.get("price", ""),
                    "url": lot_url,
                })
                new_count += 1

            # Check for a "next page" link
            next_url = self.page.evaluate("""() => {
                const next = document.querySelector('a[rel="next"]');
                return next ? next.href : null;
            }""")

            if next_url and next_url not in seen:
                seen.add(next_url)
                self.page.goto(next_url, wait_until="domcontentloaded", timeout=30000)
                time.sleep(3)
            else:
                break

        return all_lots

    def _extract_vehicle_cards(self) -> list[dict]:
        """Extract all vehicle cards using the known .vehicle-card selector."""
        return self.page.evaluate(r"""() => {
            const results = [];
            const seen = new Set();

            // Vehicle cards: <a class="vehicle-card" title="..." href="/vehicles/...">
            const cards = document.querySelectorAll('a.vehicle-card[href*="/vehicles/"]');
            for (const card of cards) {
                const href = card.getAttribute('href') || '';
                if (seen.has(href)) continue;
                seen.add(href);

                const title = card.getAttribute('title') || card.innerText?.trim() || '';

                // Look for price inside the card
                const text = card.innerText?.trim() || '';
                let price = '';
                for (const line of text.split('\n').map(l => l.trim())) {
                    if (line.match(/Sold\s*Price|Sold\s+for|^\$[\d,]|^USD\s|^EUR\s|^GBP\s/i)) {
                        price = line.replace(/^Sold\s*Price:\s*/i, '').trim();
                        break;
                    }
                    if (line.match(/Not\s+Sold|Sold\s+after\s+Auction/i)) {
                        price = line.trim();
                        break;
                    }
                }

                if (title) {
                    results.push({ title, price, href });
                }
            }

            return results;
        }""")
