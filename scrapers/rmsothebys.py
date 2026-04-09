import time
from .base import BaseScraper


class RMSothebys(BaseScraper):
    name = "RM Sotheby's"

    def get_auctions(self, year: int) -> list[dict]:
        url = f"https://rmsothebys.com/results/{year}"
        self.page.goto(url, wait_until="networkidle", timeout=30000)
        time.sleep(2)

        # Scroll to trigger lazy-loaded auction cards
        for _ in range(5):
            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1)

        auctions = self.page.evaluate("""() => {
            const results = [];
            const links = document.querySelectorAll('a[href*="/auctions/"][href*="/lots/"]');
            for (const link of links) {
                const href = link.getAttribute('href');
                if (!href.match(/\\/auctions\\/[a-z0-9-]+\\/lots\\//i)) continue;

                let card = null;
                let el = link;
                for (let i = 0; i < 8; i++) {
                    el = el.parentElement;
                    if (!el) break;
                    const text = el.innerText?.trim() || '';
                    if (text.length > 20 && text.length < 500 && text.includes('VIEW RESULTS')) {
                        card = el;
                        break;
                    }
                }

                let name = '';
                let date = '';
                if (card) {
                    const lines = card.innerText.split('\\n').map(l => l.trim()).filter(l => l);
                    for (const line of lines) {
                        if (line.match(/(?:January|February|March|April|May|June|July|August|September|October|November|December)/i)) {
                            date = line;
                        } else if (!line.match(/VIEW RESULTS/i) && line.length > 2) {
                            if (!name) name = line;
                        }
                    }
                }

                const auctionCode = href.match(/\\/auctions\\/([a-z0-9-]+)\\//i)?.[1] || '';
                results.push({name, date, code: auctionCode});
            }
            return results;
        }""")

        seen = set()
        unique = []
        for a in auctions:
            if a["code"] and a["code"] not in seen:
                seen.add(a["code"])
                unique.append(a)
        return unique

    def get_lots(self, auction_code: str, auction_name: str = "", auction_date: str = "", progress_callback=None) -> list[dict]:
        all_items = []
        page_size = 100
        total_items = 0

        responses = []

        def capture(response):
            if "SearchLots" in response.url:
                try:
                    responses.append(response.json())
                except Exception:
                    pass

        self.page.on("response", capture)
        self.page.goto(
            f"https://rmsothebys.com/auctions/{auction_code}/lots/",
            wait_until="networkidle",
            timeout=30000,
        )
        time.sleep(1)
        self.page.remove_listener("response", capture)

        if responses:
            data = responses[-1]
            all_items.extend(data.get("items", []))
            total_items = data.get("pager", {}).get("totalItems", 0)
        else:
            return []

        page_num = 1
        auction_upper = auction_code.upper()
        while len(all_items) < total_items:
            result = self.page.evaluate(
                """async (params) => {
                const resp = await fetch('/api/search/SearchLots?page=' + params.page + '&pageSize=' + params.pageSize, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        LocationCountry: [],
                        Collection: null,
                        Auction: params.auction,
                        Day: null,
                        SortBy: 'Default',
                        CategoryTag: [],
                        StillForSaleOnly: false
                    })
                });
                if (!resp.ok) return null;
                const text = await resp.text();
                try { return JSON.parse(text); } catch { return null; }
            }""",
                {"page": page_num, "pageSize": page_size, "auction": auction_upper},
            )
            if not result:
                break
            items = result.get("items", [])
            if not items:
                break
            all_items.extend(items)
            page_num += 1

        # Deduplicate by link — the first page may be captured by the browser listener
        # and then fetched again by the pagination loop if the intercepted page wasn't page 0.
        seen_links = set()
        lots = []
        for lot in all_items:
            link = lot.get("link", "")
            if link and link in seen_links:
                continue
            if link:
                seen_links.add(link)

            public_name = lot.get("publicName", "")
            brand, model, car_year = self.parse_car_brand_model(public_name)
            lot_url = f"https://rmsothebys.com{link}" if link else ""
            value = lot.get("value", "")
            # Range prices (e.g. "$700,000 - $850,000 USD") are pre-sale estimates
            # shown when the lot was not sold.
            if value and " - " in value:
                value = value + " (Not Sold)"

            lots.append({
                "auction_house": self.name,
                "auction_name": lot.get("header", auction_name),
                "auction_date": auction_date,
                "lot_title": public_name,
                "car_brand": brand,
                "car_model": model,
                "car_year": car_year,
                "sold_price": value,
                "url": lot_url,
            })
        return lots
