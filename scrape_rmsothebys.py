"""
Scrape auction results from RM Sotheby's and save to CSV.

Columns: auction_name, auction_date, car_brand, car_model, sold_price

Usage:
    python scrape_rmsothebys.py                  # Scrape current year (2026)
    python scrape_rmsothebys.py --year 2025      # Scrape a specific year
    python scrape_rmsothebys.py --year 2024 2025 # Scrape multiple years
"""

import argparse
import csv
import json
import re
import sys
import time
from datetime import datetime
from playwright.sync_api import sync_playwright


def get_auction_list(page, year):
    """Navigate to the results page for a given year and extract auction info."""
    url = f"https://rmsothebys.com/results/{year}"
    page.goto(url, wait_until="networkidle", timeout=30000)
    time.sleep(1)

    auctions = page.evaluate("""() => {
        const results = [];
        const links = document.querySelectorAll('a[href*="/auctions/"][href$="/lots/"]');
        for (const link of links) {
            const href = link.getAttribute('href');
            if (!href.match(/\\/auctions\\/[a-z0-9]+\\/lots\\/$/i)) continue;

            // Walk up the DOM to find the tile__text card (typically ~4 levels up)
            let card = null;
            let el = link;
            for (let i = 0; i < 8; i++) {
                el = el.parentElement;
                if (!el) break;
                const cls = el.className || '';
                const text = el.innerText?.trim() || '';
                // The card div has name + date + "VIEW RESULTS" on separate lines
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

            const auctionCode = href.match(/\\/auctions\\/([a-z0-9]+)\\//i)?.[1] || '';
            results.push({href, auctionCode, name, date});
        }
        return results;
    }""")

    seen = set()
    unique = []
    for a in auctions:
        if a["auctionCode"] and a["auctionCode"] not in seen:
            seen.add(a["auctionCode"])
            unique.append(a)

    return unique


def scrape_auction_lots(page, auction_code):
    """Use the SearchLots API to get all lots for an auction."""
    all_items = []
    page_size = 100
    total_items = 0

    # Navigate to the auction page to set context (cookies/session)
    responses = []

    def capture(response):
        if "SearchLots" in response.url:
            try:
                responses.append(response.json())
            except Exception:
                pass

    page.on("response", capture)
    page.goto(
        f"https://rmsothebys.com/auctions/{auction_code}/lots/",
        wait_until="networkidle",
        timeout=30000,
    )
    time.sleep(1)
    page.remove_listener("response", capture)

    if responses:
        data = responses[-1]
        all_items.extend(data.get("items", []))
        total_items = data.get("pager", {}).get("totalItems", 0)
    else:
        return all_items

    # Fetch remaining pages via POST API calls
    page_num = 1
    auction_upper = auction_code.upper()
    while len(all_items) < total_items:
        result = page.evaluate(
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

    return all_items


def parse_car_brand_model(public_name):
    """Parse the publicName field into brand and model."""
    name = public_name.strip()
    name_no_year = re.sub(r"^\d{4}\s+", "", name)

    if not name_no_year:
        return name, ""

    brands = [
        "Alfa Romeo", "Aston Martin", "Austin-Healey", "Rolls-Royce",
        "Mercedes-Benz", "Mercedes Benz", "De Tomaso", "Land Rover",
        "Shelby American",
        "Ferrari", "Porsche", "Lamborghini", "Bugatti", "Maserati",
        "Bentley", "Jaguar", "BMW", "Audi", "Chevrolet", "Ford",
        "Dodge", "Cadillac", "Lincoln", "Chrysler", "Plymouth",
        "Pontiac", "Buick", "Oldsmobile", "Shelby", "Corvette",
        "McLaren", "Pagani", "Koenigsegg", "Lotus", "Lancia",
        "Fiat", "Duesenberg", "Packard", "Pierce-Arrow", "Stutz",
        "Cord", "Auburn", "Tucker", "DeLorean", "AMC", "Iso",
        "Bizzarrini", "AC", "TVR", "MG", "Triumph", "Mini",
        "Volvo", "Saab", "Peugeot", "Citroën", "Citroen", "Renault",
        "Nissan", "Toyota", "Honda", "Mazda", "Subaru", "Mitsubishi",
        "Lexus", "Acura", "Infiniti", "Genesis", "Hyundai", "Kia",
        "Tesla", "Rimac", "Lucid", "Rivian",
    ]

    for brand in brands:
        if name_no_year.lower().startswith(brand.lower()):
            model = name_no_year[len(brand):].strip()
            return brand, model

    parts = name_no_year.split(None, 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return name_no_year, ""


def main():
    parser = argparse.ArgumentParser(description="Scrape RM Sotheby's auction results")
    parser.add_argument(
        "--year",
        nargs="+",
        type=int,
        default=[datetime.now().year],
        help="Year(s) to scrape (default: current year)",
    )
    parser.add_argument(
        "--output",
        default="rmsothebys_results.csv",
        help="Output CSV file (default: rmsothebys_results.csv)",
    )
    args = parser.parse_args()

    all_rows = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        for year in args.year:
            print(f"\n{'='*60}")
            print(f"Fetching auctions for {year}...")
            print(f"{'='*60}")

            auctions = get_auction_list(page, year)
            print(f"Found {len(auctions)} auctions")

            for auction in auctions:
                code = auction["auctionCode"]
                name = auction["name"] or code.upper()
                date = auction["date"] or ""

                print(f"\n  Scraping: {name} ({date}) [{code}]")

                try:
                    lots = scrape_auction_lots(page, code)
                except Exception as e:
                    print(f"    Error: {e}")
                    continue

                sold_count = 0
                for lot in lots:
                    value_type = lot.get("valueType", "")
                    value = lot.get("value", "")
                    public_name = lot.get("publicName", "")
                    auction_name = lot.get("header", name)

                    brand, model = parse_car_brand_model(public_name)
                    link = lot.get("link", "")
                    lot_url = f"https://rmsothebys.com{link}" if link else ""

                    all_rows.append({
                        "auction_name": auction_name,
                        "auction_date": date,
                        "car_brand": brand,
                        "car_model": model,
                        "sold_price": value,
                        "url": lot_url,
                    })
                    if value_type == "Sold":
                        sold_count += 1

                print(f"    {len(lots)} lots total, {sold_count} sold")

        browser.close()

    output_path = args.output
    if all_rows:
        with open(output_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["auction_name", "auction_date", "car_brand", "car_model", "sold_price", "url"],
            )
            writer.writeheader()
            writer.writerows(all_rows)
        print(f"\nSaved {len(all_rows)} rows to {output_path}")
    else:
        print("\nNo data found.")


if __name__ == "__main__":
    main()
