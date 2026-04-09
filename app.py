"""
Multi-Auction House Scraper Web UI.

Run: python app.py
Open: http://localhost:5000
"""

import csv
import io
import json
import os
import threading
import uuid
from queue import Queue

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request
from playwright.sync_api import sync_playwright

from scrapers import SCRAPERS, SCRAPER_NAMES
import database

load_dotenv()
database.init_db()
threading.Thread(target=database.backfill_prices, daemon=True).start()
threading.Thread(target=database.backfill_rms_not_sold, daemon=True).start()

app = Flask(__name__)

# Global state for jobs
jobs = {}  # job_id -> {status, progress: Queue, results: list, done: bool}



@app.route("/")
def index():
    return render_template("index.html", scrapers=SCRAPER_NAMES)


@app.route("/api/auctions")
def start_auction_fetch():
    """Start a background job to fetch the auction list for the requested houses + year."""
    houses = request.args.getlist("houses")
    year = int(request.args.get("year", 2025))

    if not houses:
        return jsonify({"error": "No houses specified"}), 400

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {"status": "running", "results": {}, "done": False}

    def fetch():
        pw = None
        browser = None
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-features=IsolateOrigins,site-per-process",
                ],
            )
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            )
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = context.new_page()

            for house_key in houses:
                if house_key not in SCRAPERS:
                    continue
                try:
                    scraper = SCRAPERS[house_key](page)
                    auctions = scraper.get_auctions(year)
                    jobs[job_id]["results"][house_key] = auctions
                except Exception as e:
                    jobs[job_id]["results"][house_key] = []

            context.close()
        except Exception as e:
            jobs[job_id]["error"] = str(e)
        finally:
            jobs[job_id]["done"] = True
            if browser:
                browser.close()
            if pw:
                pw.stop()

    threading.Thread(target=fetch, daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/auctions/<job_id>")
def auction_fetch_status(job_id):
    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404
    job = jobs[job_id]
    return jsonify({"done": job["done"], "results": job.get("results", {})})


@app.route("/api/scrape", methods=["POST"])
def start_scrape():
    data = request.get_json()
    houses = data.get("houses", [])
    year = int(data.get("year", 2025))
    cars_only = data.get("cars_only", True)
    # auction_filter: {house_key: [code, ...]} — None/missing means scrape all
    auction_filter = data.get("auction_filter", {})

    # Mecum credentials: UI input takes priority, fall back to .env
    mecum_email = data.get("mecum_email", "").strip() or os.environ.get("MECUM_EMAIL", "")
    mecum_password = data.get("mecum_password", "").strip() or os.environ.get("MECUM_PASSWORD", "")

    # Bring a Trailer search / recency params
    bat_make    = data.get("bat_make",    "").strip()
    bat_model   = data.get("bat_model",   "").strip()
    bat_recency = data.get("bat_recency", "").strip()

    if not houses:
        return jsonify({"error": "No auction houses selected"}), 400

    job_id = str(uuid.uuid4())[:8]
    progress_queue = Queue()
    jobs[job_id] = {
        "status": "running",
        "progress": progress_queue,
        "results": [],
        "done": False,
    }

    def run_scrape():
        pw = None
        browser = None
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-features=IsolateOrigins,site-per-process",
                ],
            )
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            )
            # Override navigator.webdriver to avoid bot detection
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = context.new_page()

            all_results = []
            for house_key in houses:
                if house_key not in SCRAPERS:
                    progress_queue.put(f"Unknown auction house: {house_key}")
                    continue

                scraper_cls = SCRAPERS[house_key]
                house_name = SCRAPER_NAMES.get(house_key, house_key)
                progress_queue.put(f"Starting {house_name}...")

                credentials = {}
                if house_key == "mecum" and mecum_email and mecum_password:
                    credentials = {"email": mecum_email, "password": mecum_password}
                elif house_key == "bringatrailer":
                    credentials = {
                        "bat_make":    bat_make,
                        "bat_model":   bat_model,
                        "bat_recency": bat_recency,
                    }

                scraper = scraper_cls(page, credentials=credentials)
                house_filter = auction_filter.get(house_key) or None
                lots = scraper.scrape_year(year, progress_callback=progress_queue.put,
                                           cars_only=cars_only, auction_filter=house_filter)
                all_results.extend(lots)
                progress_queue.put(f"Finished {house_name}: {len(lots)} lots")

            context.close()
            jobs[job_id]["results"] = all_results
            progress_queue.put(f"Done! Total: {len(all_results)} lots")
        except Exception as e:
            progress_queue.put(f"Error: {e}")
        finally:
            jobs[job_id]["done"] = True
            if browser:
                browser.close()
            if pw:
                pw.stop()

    thread = threading.Thread(target=run_scrape, daemon=True)
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def job_status(job_id):
    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404

    def generate():
        job = jobs[job_id]
        queue = job["progress"]
        while True:
            try:
                msg = queue.get(timeout=1)
                yield f"data: {json.dumps({'message': msg})}\n\n"
            except Exception:
                if job["done"]:
                    yield f"data: {json.dumps({'done': True, 'count': len(job['results'])})}\n\n"
                    break

    return Response(generate(), mimetype="text/event-stream")


@app.route("/api/results/<job_id>")
def job_results(job_id):
    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(jobs[job_id]["results"])


@app.route("/api/export/<job_id>")
def export_csv(job_id):
    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404

    results = jobs[job_id]["results"]

    # Apply optional filters from query params
    brand_filter = request.args.get("brand", "").strip().lower()
    model_filter = request.args.get("model", "").strip().lower()

    if brand_filter:
        results = [r for r in results if brand_filter in r.get("car_brand", "").lower()]
    if model_filter:
        results = [r for r in results if model_filter in r.get("car_model", "").lower()]

    output = io.StringIO()
    fieldnames = ["auction_house", "auction_name", "auction_date", "car_brand", "car_model", "sold_price", "url"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for row in results:
        writer.writerow({k: row.get(k, "") for k in fieldnames})

    csv_data = output.getvalue()
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=auction_results_{job_id}.csv"},
    )


@app.route("/search")
def search_page():
    return render_template("search.html")


@app.route("/api/save/<job_id>", methods=["POST"])
def save_job(job_id):
    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404
    results = jobs[job_id].get("results", [])
    try:
        counts = database.save_lots(results)
        return jsonify(counts)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/filter-options")
def api_filter_options():
    return jsonify(database.get_filter_options())


@app.route("/api/search")
def api_search():
    brand = request.args.get("brand", "").strip()
    model = request.args.get("model", "").strip()
    house = request.args.get("house", "").strip()
    try:
        car_year = int(request.args.get("car_year", 0)) or None
        auction_year = int(request.args.get("auction_year", 0)) or None
        limit = min(int(request.args.get("limit", 200)), 500)
        offset = max(int(request.args.get("offset", 0)), 0)
    except ValueError:
        car_year, auction_year, limit, offset = None, None, 200, 0
    data = database.search_lots(brand=brand, model=model, house=house,
                                car_year=car_year, auction_year=auction_year,
                                limit=limit, offset=offset)
    return jsonify(data)


@app.route("/api/chart")
def api_chart():
    brand = request.args.get("brand", "").strip()
    model = request.args.get("model", "").strip()
    try:
        car_year = int(request.args.get("car_year", 0)) or None
        auction_year = int(request.args.get("auction_year", 0)) or None
    except ValueError:
        car_year, auction_year = None, None
    data = database.get_chart_data(brand=brand, model=model,
                                   car_year=car_year, auction_year=auction_year)
    return jsonify(data)


@app.route("/api/export/search")
def export_search_csv():
    brand = request.args.get("brand", "").strip()
    model = request.args.get("model", "").strip()
    house = request.args.get("house", "").strip()
    try:
        car_year = int(request.args.get("car_year", 0)) or None
        auction_year = int(request.args.get("auction_year", 0)) or None
    except ValueError:
        car_year, auction_year = None, None
    data = database.search_lots(brand=brand, model=model, house=house,
                                car_year=car_year, auction_year=auction_year, limit=10000)
    results = data["results"]

    output = io.StringIO()
    fieldnames = ["auction_house", "auction_name", "auction_date", "car_brand",
                  "car_model", "sold_price", "url"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for row in results:
        writer.writerow({k: row.get(k, "") for k in fieldnames})

    fname = f"search_{brand or 'all'}_{model or 'all'}.csv".replace(" ", "_")
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


if __name__ == "__main__":
    app.run(debug=True, port=5001, threaded=True)
