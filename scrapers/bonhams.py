import re
import time
from .base import BaseScraper


class Bonhams(BaseScraper):
    """Bonhams scraper using cars.bonhams.com with schema.org JSON-LD extraction."""

    name = "Bonhams"
    BASE_URL = "https://cars.bonhams.com"

    def get_auctions(self, year: int) -> list[dict]:
        year_str = str(year)
        prev_year_str = str(year - 1)

        self.page.goto(f"{self.BASE_URL}/auctions/results/", wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        # Keep clicking "Load more" until we see auctions from the previous year
        # (meaning all target-year auctions are now loaded). The ?year= param is ignored
        # server-side — it loads all auctions in reverse chronological order.
        while True:
            # Stop if any prev-year auction is now visible
            has_prev_year = self.page.evaluate("""([py]) => {
                const links = document.querySelectorAll('a[href*="/auction/"]');
                for (const l of links) {
                    const card = l.closest('article, li, div[class]') || l.parentElement;
                    if (card && card.innerText && card.innerText.includes(py)) return true;
                }
                return false;
            }""", [prev_year_str])
            if has_prev_year:
                break

            # Find Load More button using Playwright native (scrolls into view)
            btn = self.page.locator('a, button').filter(has_text=re.compile(r'load.*(more|\d+)', re.IGNORECASE)).first
            if not btn.count():
                break

            prev_count = self.page.evaluate("() => document.querySelectorAll('a[href*=\"/auction/\"]').length")
            btn.scroll_into_view_if_needed()
            btn.click()

            # Wait for new cards to appear
            for _ in range(15):
                time.sleep(1)
                new_count = self.page.evaluate("() => document.querySelectorAll('a[href*=\"/auction/\"]').length")
                if new_count > prev_count:
                    time.sleep(2)
                    break

        auctions = self.page.evaluate(r"""() => {
                const seen = new Set();
                const results = [];
                const links = document.querySelectorAll('a[href*="/auction/"]');
                for (const link of links) {
                    const href = link.getAttribute('href');
                    if (!href || !href.match(/^\/auction\/\d+\//)) continue;
                    const idMatch = href.match(/\/auction\/(\d+)\//);
                    if (!idMatch) continue;
                    const id = idMatch[1];
                    if (seen.has(id)) continue;
                    seen.add(id);

                    // Walk up to find the card container with name and date
                    let el = link;
                    let name = '';
                    let date = '';
                    for (let i = 0; i < 10; i++) {
                        el = el.parentElement;
                        if (!el) break;
                        const text = el.innerText?.trim() || '';
                        if (text.length > 5 && text.length < 500) {
                            const lines = text.split('\n').map(l => l.trim()).filter(Boolean);
                            for (const line of lines) {
                                if (!name && line.length > 3
                                    && !line.match(/View\s+results/i)
                                    && !line.match(/^(Live|Online|Exhibition)/i)) {
                                    name = line;
                                }
                                if (!date && line.match(/\b(January|February|March|April|May|June|July|August|September|October|November|December)\b/i) && line.match(/\b\d{4}\b/)) {
                                    date = line;
                                }
                            }
                            if (name) break;
                        }
                    }

                    results.push({
                        name: name || `Bonhams Auction ${id}`,
                        date,
                        code: href,
                    });
                }
                return results;
            }""")

        year_str = str(year)
        return [a for a in auctions if year_str in a.get("date", "")]

    def get_lots(self, auction_code: str, auction_name: str = "", auction_date: str = "", progress_callback=None) -> list[dict]:
        # auction_code is the href path, e.g. "/auction/30973/the-bond-street-sale/"
        base_url = f"{self.BASE_URL}{auction_code}"
        lots = []
        page_num = 1

        while True:
            url = f"{base_url}?page={page_num}"
            self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)

            raw_offers = self.page.evaluate("""() => {
                const scripts = document.querySelectorAll('script[type="application/ld+json"]');
                for (const script of scripts) {
                    try {
                        const data = JSON.parse(script.textContent);
                        const items = Array.isArray(data) ? data : [data];
                        for (const item of items) {
                            if (item['@type'] === 'SaleEvent' && item.offers) {
                                const o = item.offers;
                                if (o['@type'] === 'AggregateOffer' && Array.isArray(o.offers)) {
                                    return o.offers;
                                }
                                if (Array.isArray(o)) return o;
                            }
                        }
                    } catch (e) {}
                }
                return [];
            }""")

            if not raw_offers:
                break

            for offer in raw_offers:
                name = offer.get("name", "")
                if not name:
                    continue
                brand, model, car_year = self.parse_car_brand_model(name)
                currency = offer.get("priceCurrency", "")
                price = offer.get("price", "")
                price_str = f"{currency} {price}".strip() if price else ""
                lot_url = offer.get("url", "")
                if lot_url and not lot_url.startswith("http"):
                    lot_url = f"{self.BASE_URL}{lot_url}"

                lots.append({
                    "auction_house": self.name,
                    "auction_name": auction_name,
                    "auction_date": auction_date,
                    "lot_title": name,
                    "car_brand": brand,
                    "car_model": model,
                    "car_year": car_year,
                    "sold_price": price_str,
                    "url": lot_url,
                })

            page_num += 1

        return lots
