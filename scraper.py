"""
Pokemon Pack Stock Scraper
Monitors Pokemon TCG product stock across Pokemon Center, Target, Walmart, and Best Buy.
Sends email alerts when items come back in stock — online or in a nearby store.

Usage:
    python3 scraper.py                        # monitor all sets
    python3 scraper.py --set "Surging Sparks" # monitor one set only
    python3 scraper.py --list-sets            # show all configured sets and exit
"""

import argparse
import json
import logging
import os
import re
import smtplib
import time
from collections import defaultdict
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

# Tracks previously alerted items to avoid duplicate emails
_alerted_items: set = set()


# ---------------------------------------------------------------------------
# URL parsers
# ---------------------------------------------------------------------------

def extract_bestbuy_sku(url: str) -> str | None:
    """Extract numeric SKU from a Best Buy URL (e.g. .../6598561.p)."""
    match = re.search(r'/(\d{6,})\.p', url)
    return match.group(1) if match else None


def extract_target_tcin(url: str) -> str | None:
    """Extract TCIN from a Target product URL (the digits after 'A-')."""
    match = re.search(r'A-(\d+)', url)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Online stock checkers
# Each returns (in_stock: bool | None, status_message: str)
# None = could not determine.
# ---------------------------------------------------------------------------

def check_pokemon_center(url: str, session: requests.Session):
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        for btn in soup.find_all("button"):
            text = btn.get_text(strip=True).lower()
            if text in ("add to cart", "add to bag"):
                return True, "In Stock"

        oos_keywords = ("out of stock", "notify me", "sold out")
        page_text = soup.get_text(separator=" ").lower()
        if any(kw in page_text for kw in oos_keywords):
            return False, "Out of Stock"

        return False, "Unknown"
    except requests.RequestException as exc:
        return None, f"Request error: {exc}"


def check_target(url: str, session: requests.Session):
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        meta = soup.find("meta", {"property": "product:availability"})
        if meta:
            content = meta.get("content", "").lower()
            return ("instock" in content or "in stock" in content), content.title()

        page_text = soup.get_text(separator=" ").lower()
        if "out of stock" in page_text:
            return False, "Out of Stock"
        if "add to cart" in page_text:
            return True, "In Stock"

        return False, "Unknown (Target may require JS rendering)"
    except requests.RequestException as exc:
        return None, f"Request error: {exc}"


def check_walmart(url: str, session: requests.Session):
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        script = soup.find("script", {"id": "__NEXT_DATA__"})
        if script and script.string:
            try:
                data = json.loads(script.string)
                product = (
                    data.get("props", {})
                    .get("pageProps", {})
                    .get("initialData", {})
                    .get("data", {})
                    .get("product", {})
                )
                availability = product.get("availabilityStatus", "").lower()
                if availability in ("in_stock", "in stock", "available"):
                    return True, "In Stock"
                if availability:
                    return False, f"Status: {availability.title()}"
            except (json.JSONDecodeError, AttributeError):
                pass

        page_text = soup.get_text(separator=" ").lower()
        if "out of stock" in page_text:
            return False, "Out of Stock"
        if "add to cart" in page_text:
            return True, "In Stock"

        return False, "Unknown"
    except requests.RequestException as exc:
        return None, f"Request error: {exc}"


def check_best_buy(url: str, session: requests.Session):
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        btn = soup.find("button", {"data-sku-id": True})
        if btn:
            btn_text = btn.get_text(strip=True).lower()
            if "add to cart" in btn_text:
                return True, "In Stock"
            if "sold out" in btn_text:
                return False, "Sold Out"

        if soup.find(class_=lambda c: c and "sold-out" in c.lower()):
            return False, "Sold Out"

        page_text = soup.get_text(separator=" ").lower()
        if "sold out" in page_text:
            return False, "Sold Out"
        if "add to cart" in page_text:
            return True, "In Stock"

        return False, "Unknown"
    except requests.RequestException as exc:
        return None, f"Request error: {exc}"


RETAILER_CHECKERS = {
    "pokemoncenter.com": check_pokemon_center,
    "target.com": check_target,
    "walmart.com": check_walmart,
    "bestbuy.com": check_best_buy,
}


def get_checker(url: str):
    for domain, checker in RETAILER_CHECKERS.items():
        if domain in url:
            return checker
    return None


# ---------------------------------------------------------------------------
# In-store stock checkers
# ---------------------------------------------------------------------------

def check_bestbuy_instore(
    sku: str, zip_code: str, radius: int, api_key: str, session: requests.Session
):
    """
    Query the Best Buy Stores API for nearby stores that have a SKU in stock.
    Requires a free API key from https://developer.bestbuy.com
    Returns (in_stock: bool | None, store_list: list[str])
    """
    url = (
        f"https://api.bestbuy.com/v1/stores(area({zip_code},{radius}))"
        f"/products(sku={sku})"
        f"?format=json"
        f"&show=stores.name,stores.city,stores.state,stores.distance,"
        f"stores.products.inStoreAvailability"
        f"&apiKey={api_key}"
    )
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        in_stock_stores = [
            (
                f"{s.get('name', 'Unknown')} — "
                f"{s.get('city', '')}, {s.get('state', '')} "
                f"({s.get('distance', '?')} mi)"
            )
            for s in data.get("stores", [])
            if any(p.get("inStoreAvailability") for p in s.get("products", []))
        ]
        return bool(in_stock_stores), in_stock_stores
    except requests.RequestException as exc:
        logger.warning(f"Best Buy in-store API error: {exc}")
        return None, []


def get_target_nearby_stores(zip_code: str, radius: int, session: requests.Session) -> list:
    """Fetch nearby Target stores via Target's public store API."""
    url = (
        f"https://redsky.target.com/v3/stores/nearby/{zip_code}"
        f"?key=9f36aeafbe60771e321a7cc95a78140772ab3e96"
        f"&within={radius}&unit=mile&limit=10"
    )
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        return resp.json().get("locations", [])
    except requests.RequestException as exc:
        logger.warning(f"Could not fetch nearby Target stores: {exc}")
        return []


def check_target_instore(
    tcin: str, stores: list, session: requests.Session
):
    """
    Check Target's RedSky API for in-store availability of a TCIN across nearby stores.
    Returns (in_stock: bool | None, store_list: list[str])
    """
    in_stock_stores = []
    for store in stores[:5]:
        store_id = store.get("location_id")
        if not store_id:
            continue

        url = (
            f"https://redsky.target.com/redsky_aggregations/v1/web/pdp_client_v1"
            f"?tcin={tcin}&store_id={store_id}&pricing_context=in_store"
            f"&has_pricing_store_id=true"
            f"&key=9f36aeafbe60771e321a7cc95a78140772ab3e96"
        )
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code != 200:
                continue

            store_options = (
                resp.json()
                .get("data", {})
                .get("product", {})
                .get("fulfillment", {})
                .get("store_options", [])
            )
            for opt in store_options:
                avail = (
                    opt.get("in_store_only", {}).get("availability_status")
                    or opt.get("order_pickup", {}).get("availability_status")
                )
                if avail == "IN_STOCK":
                    name = store.get("location_name", f"Store #{store_id}")
                    city = store.get("city", "")
                    state = store.get("state", "")
                    dist = store.get("distance", "?")
                    in_stock_stores.append(f"{name} — {city}, {state} ({dist} mi)")
                    break
        except requests.RequestException:
            pass
        time.sleep(0.5)

    return bool(in_stock_stores), in_stock_stores


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def send_email_alert(items: list):
    sender = os.getenv("EMAIL_SENDER")
    password = os.getenv("EMAIL_PASSWORD")
    recipient = os.getenv("EMAIL_RECIPIENT")

    if not all([sender, password, recipient]):
        logger.error(
            "Email credentials not set. "
            "Copy .env.example to .env and fill in EMAIL_SENDER, EMAIL_PASSWORD, EMAIL_RECIPIENT."
        )
        return

    subject = f"[Pokemon Stock Alert] {len(items)} item(s) available!"

    by_set = defaultdict(list)
    for item in items:
        by_set[item.get("set", "Unknown Set")].append(item)

    lines = ["The following Pokemon packs have stock available:\n"]
    for set_name, set_items in sorted(by_set.items()):
        lines.append(f"{'=' * 40}")
        lines.append(f"  {set_name}")
        lines.append(f"{'=' * 40}")
        for item in set_items:
            lines += [
                f"  Product : {item['name']}",
                f"  Retailer: {item['retailer']}",
            ]
            if item.get("online"):
                lines.append(f"  Online  : IN STOCK")
                lines.append(f"  Link    : {item['url']}")
            if item.get("instore_stores"):
                lines.append(f"  In-Store: {len(item['instore_stores'])} nearby store(s)")
                for store in item["instore_stores"]:
                    lines.append(f"    -> {store}")
            lines.append("")
    lines.append("Happy hunting!")
    body = "\n".join(lines)

    msg = MIMEMultipart()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls()
            server.login(sender, password)
            server.send_message(msg)
        logger.info(f"Email alert sent to {recipient}")
    except smtplib.SMTPException as exc:
        logger.error(f"Failed to send email: {exc}")


# ---------------------------------------------------------------------------
# Set filtering
# ---------------------------------------------------------------------------

def filter_products_by_set(products: list, set_name: str) -> list:
    target = set_name.lower()
    matched = [p for p in products if p.get("set", "").lower() == target]
    if not matched:
        available = sorted({p.get("set", "Unknown") for p in products})
        raise ValueError(
            f"No products found for set '{set_name}'. "
            f"Available sets: {', '.join(available)}"
        )
    return matched


# ---------------------------------------------------------------------------
# Main check loop
# ---------------------------------------------------------------------------

def check_all_products(products: list, config: dict) -> list:
    session = requests.Session()
    session.headers.update(HEADERS)

    zip_code = config.get("zip_code", "")
    radius = config.get("instore_radius_miles", 25)
    bestbuy_api_key = os.getenv("BESTBUY_API_KEY", "")

    # Pre-fetch nearby Target stores once (avoids repeated store lookups)
    target_stores = []
    has_target = any("target.com" in p["url"] for p in products)
    if zip_code and zip_code != "YOUR_ZIP_CODE" and has_target:
        logger.info(f"Fetching Target stores near {zip_code}...")
        target_stores = get_target_nearby_stores(zip_code, radius, session)
        if target_stores:
            logger.info(f"  Found {len(target_stores)} Target store(s) within {radius} miles")

    available_items = []

    for product in products:
        url = product["url"]
        name = product["name"]
        retailer = product.get("retailer", "Unknown")
        set_name = product.get("set", "Unknown Set")

        checker = get_checker(url)
        if not checker:
            logger.warning(f"No checker for: {url}")
            continue

        logger.info(f"Checking: {name} [{retailer}] ({set_name})")

        # --- Online check ---
        online_in_stock, online_status = checker(url, session)

        if online_in_stock is True:
            logger.info(f"  Online  -> IN STOCK ({online_status})")
        elif online_in_stock is False:
            logger.info(f"  Online  -> Not available ({online_status})")
        else:
            logger.warning(f"  Online  -> Unknown ({online_status})")

        # --- In-store check ---
        instore_stores = []
        if zip_code and zip_code != "YOUR_ZIP_CODE":
            if "bestbuy.com" in url and bestbuy_api_key:
                sku = extract_bestbuy_sku(url)
                if sku:
                    bb_in_stock, bb_stores = check_bestbuy_instore(
                        sku, zip_code, radius, bestbuy_api_key, session
                    )
                    if bb_in_stock:
                        logger.info(f"  In-Store -> {len(bb_stores)} Best Buy store(s) nearby")
                        instore_stores = bb_stores
                    elif bb_in_stock is False:
                        logger.info(f"  In-Store -> Not found at nearby Best Buy stores")
                else:
                    logger.info(f"  In-Store -> Skipped (no numeric SKU in URL)")

            elif "target.com" in url and target_stores:
                tcin = extract_target_tcin(url)
                if tcin:
                    tgt_in_stock, tgt_stores = check_target_instore(tcin, target_stores, session)
                    if tgt_in_stock:
                        logger.info(f"  In-Store -> {len(tgt_stores)} Target store(s) nearby")
                        instore_stores = tgt_stores
                    elif tgt_in_stock is False:
                        logger.info(f"  In-Store -> Not found at nearby Target stores")

        if online_in_stock is True or instore_stores:
            available_items.append({
                "name": name,
                "set": set_name,
                "retailer": retailer,
                "url": url,
                "online": online_in_stock is True,
                "online_status": online_status,
                "instore_stores": instore_stores,
            })

        time.sleep(2)

    return available_items


def run():
    parser = argparse.ArgumentParser(description="Pokemon Pack Stock Scraper")
    parser.add_argument(
        "--set", "-s",
        dest="set_name",
        metavar="SET_NAME",
        help='Monitor only a specific set, e.g. --set "Surging Sparks"',
    )
    parser.add_argument(
        "--list-sets",
        action="store_true",
        help="List all configured sets and exit",
    )
    args = parser.parse_args()

    with open("config.json") as f:
        config = json.load(f)

    all_products = config["products"]

    if args.list_sets:
        sets = sorted({p.get("set", "Unknown") for p in all_products})
        print("Configured sets:")
        for s in sets:
            count = sum(1 for p in all_products if p.get("set") == s)
            print(f"  {s}  ({count} product URL(s))")
        return

    if args.set_name:
        try:
            products = filter_products_by_set(all_products, args.set_name)
        except ValueError as exc:
            logger.error(str(exc))
            return
        logger.info(f"Filtering to set: {args.set_name}")
    else:
        products = all_products

    interval_minutes = config.get("check_interval_minutes", 30)
    zip_code = config.get("zip_code", "")
    has_instore = zip_code and zip_code != "YOUR_ZIP_CODE"

    logger.info("Pokemon Pack Stock Scraper started")
    logger.info(f"Monitoring {len(products)} product(s) every {interval_minutes} minute(s)")
    if has_instore:
        logger.info(f"In-store checking enabled for zip code {zip_code}")
    else:
        logger.info("In-store checking disabled (set zip_code in config.json to enable)")

    while True:
        logger.info(f"\n{'=' * 55}")
        logger.info(f"Check at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info("=" * 55)

        available_items = check_all_products(products, config)

        new_items = [i for i in available_items if i["url"] not in _alerted_items]

        if new_items:
            logger.info(f"\n{len(new_items)} NEW item(s) available — sending alert email...")
            send_email_alert(new_items)
            for item in new_items:
                _alerted_items.add(item["url"])
        elif available_items:
            logger.info(f"\n{len(available_items)} item(s) available (already alerted).")
        else:
            logger.info("\nNothing available right now.")

        current_urls = {i["url"] for i in available_items}
        _alerted_items.difference_update(_alerted_items - current_urls)

        logger.info(f"\nNext check in {interval_minutes} minute(s)...")
        time.sleep(interval_minutes * 60)


if __name__ == "__main__":
    run()
