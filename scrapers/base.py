import re
from abc import ABC, abstractmethod


class BaseScraper(ABC):
    """Abstract base class for auction house scrapers."""

    name = "base"

    def __init__(self, page, credentials=None):
        """Initialize with a Playwright page instance and optional credentials dict."""
        self.page = page
        self.credentials = credentials or {}

    @abstractmethod
    def get_auctions(self, year: int) -> list[dict]:
        """Return list of auctions for a given year.

        Each dict: {name: str, date: str, code: str}
        """

    @abstractmethod
    def get_lots(self, auction_code: str, auction_name: str = "", auction_date: str = "", progress_callback=None) -> list[dict]:
        """Return list of lots for a given auction.

        Each dict: {auction_house, auction_name, auction_date,
                     car_brand, car_model, sold_price, url}
        """

    # Keywords that indicate a lot is NOT a real car
    NON_CAR_KEYWORDS = [
        "model car", "model cars", "scale model", "diecast",
        "car cover", "luggage", "luggage set", "fitted luggage",
        "book", "books", "literature", "brochure", "manual", "owner's manual",
        "poster", "print", "artwork", "art ", "painting", "photograph",
        "sign", "neon sign", "enamel sign",
        "watch", "timepiece", "clock",
        "helmet", "racing suit", "jacket", "gloves", "driving shoes",
        "memorabilia", "collectible", "collectibles",
        "tool kit", "tool set", "toolkit",
        "license plate", "licence plate", "number plate",
        "badge", "emblem", "mascot", "hood ornament",
        "pedal car", "go-kart", "go kart", "gokart",
        "display", "desk", "chair", "furniture",
        "wine", "champagne", "whisky", "whiskey",
        "guitar", "piano",
        "no reserve: ", "miscellaneous", "assorted lot",
    ]

    @staticmethod
    def is_car_lot(lot: dict) -> bool:
        """Return True if the lot looks like an actual car, not an accessory."""
        brand = (lot.get("car_brand") or "").strip()
        model = (lot.get("car_model") or "").strip()
        full_name = f"{brand} {model}".lower()

        # Check for non-car keywords
        for keyword in BaseScraper.NON_CAR_KEYWORDS:
            if keyword in full_name:
                return False

        # Lots with no brand at all are likely non-car items
        if not brand:
            return False

        return True

    def scrape_year(self, year: int, progress_callback=None, cars_only=True,
                    auction_filter: list | None = None) -> list[dict]:
        """Scrape all lots for a year. Calls get_auctions then get_lots for each.

        auction_filter: if provided, only auctions whose code is in this list are scraped.
        """
        if progress_callback:
            progress_callback(f"Fetching auctions for {year}...")

        auctions = self.get_auctions(year)

        if auction_filter is not None:
            auctions = [a for a in auctions if a.get("code") in auction_filter]

        if progress_callback:
            progress_callback(f"Found {len(auctions)} auctions for {year}")

        all_lots = []
        for i, auction in enumerate(auctions):
            name = auction.get("name", auction.get("code", "Unknown"))
            date = auction.get("date", "")
            code = auction.get("code", "")

            if progress_callback:
                progress_callback(f"Scraping {name} ({i+1}/{len(auctions)})...")

            try:
                lots = self.get_lots(code, auction_name=name, auction_date=date, progress_callback=progress_callback)
                if cars_only:
                    before = len(lots)
                    lots = [l for l in lots if self.is_car_lot(l)]
                    filtered_out = before - len(lots)
                    if progress_callback:
                        msg = f"  Got {len(lots)} cars from {name}"
                        if filtered_out:
                            msg += f" ({filtered_out} non-car items filtered)"
                        progress_callback(msg)
                else:
                    if progress_callback:
                        progress_callback(f"  Got {len(lots)} lots from {name}")
                all_lots.extend(lots)
            except Exception as e:
                if progress_callback:
                    progress_callback(f"  Error scraping {name}: {e}")

        return all_lots

    @staticmethod
    def parse_car_brand_model(public_name: str) -> tuple[str, str, int | None]:
        """Parse a car name string into (brand, model, car_year)."""
        name = public_name.strip()
        year_match = re.match(r"^(\d{4})\s+", name)
        car_year = int(year_match.group(1)) if year_match else None
        name_no_year = name[year_match.end():] if year_match else name

        if not name_no_year:
            return name, "", car_year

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
                return brand, model, car_year

        parts = name_no_year.split(None, 1)
        if len(parts) == 2:
            return parts[0], parts[1], car_year
        return name_no_year, "", car_year
