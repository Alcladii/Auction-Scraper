# Multi-Auction House Scraper

Web app for scraping car auction results from RM Sotheby's, Bonhams, Gooding & Company, Mecum, Broad Arrow, and Bring a Trailer.

## Setup

### 1. Activate the virtual environment

```bash
source venv/bin/activate
```

If the `venv` folder doesn't exist yet, create it first:

```bash
python3 -m venv venv
source venv/bin/activate
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Install Playwright browsers (first time only)

```bash
playwright install chromium
```

### 4. Start the app

```bash
python app.py
```

Open <http://localhost:5001> in your browser.

## Usage

1. Select one or more **auction houses** from the list
2. Choose a **year** (2020-2026)
3. Click **Fetch Auction Results** — progress updates stream in real time
4. Once complete, use the **filter inputs** to search by brand, model, auction house, or auction name
5. Click any **column header** to sort
6. Click **Export CSV** to download the filtered results
