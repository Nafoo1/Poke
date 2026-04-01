"""
Pokemon Pack Stock Scraper
Monitors Pokemon TCG product stock across Pokemon Center, Target, Walmart, and Best Buy.
Sends email alerts when items come back in stock.

Usage:
    python3 scraper.py                        # monitor all sets
    python3 scraper.py --set "Surging Sparks" # monitor one set only
    python3 scraper.py --list-sets            # show all configured sets
"""

import argparse
import json
import logging
import os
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
# Retailer-specific stock checkers
# Each returns (in_stock: bool | None, status_message: str)
# None means the check failed / could not determine stock.
# ---------------------------------------------------------------------------

def check_pokemon_center(url: str, session: requests.Session):
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        # "Add to Cart" present → in stock
        for btn in soup.find_all("button"):
            text = btn.get_text(strip=True).lower()
            if text in ("add to cart", "add to bag"):
                return True, "In Stock"

        # Explicit out-of-stock indicators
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

        # schema.org availability meta tag
        meta = soup.find("meta", {"property": "product:availability"})
        if meta:
            content = meta.get("content", "").lower()
            return ("instock" in content or "in stock" in content), content.title()

        page_text = soup.get_text(separator=" ").lower()
        if "out of stock" in page_text:
            return False, "Out of Stock"
        if "add to cart" in page_text:
            return True, "In Stock"

        # Target is heavily JS-rendered; static HTML may be inconclusive
        return False, "Unknown (Target may require JS rendering)"
    except requests.RequestException as exc:
        return None, f"Request error: {exc}"


def check_walmart(url: str, session: requests.Session):
    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")

        # Walmart embeds product data in __NEXT_DATA__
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

        # Best Buy add-to-cart / sold-out buttons carry data-sku-id
        btn = soup.find("button", {"data-sku-id": True})
        if btn:
            btn_text = btn.get_text(strip=True).lower()
            if "add to cart" in btn_text:
                return True, "In Stock"
            if "sold out" in btn_text:
                return False, "Sold Out"

        # Class-based sold-out indicator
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
# Email
# ---------------------------------------------------------------------------

def send_email_alert(in_stock_items: list):
    sender = os.getenv("EMAIL_SENDER")
    password = os.getenv("EMAIL_PASSWORD")
    recipient = os.getenv("EMAIL_RECIPIENT")

    if not all([sender, password, recipient]):
        logger.error(
            "Email credentials not set. "
            "Copy .env.example to .env and fill in EMAIL_SENDER, EMAIL_PASSWORD, EMAIL_RECIPIENT."
        )
        return

    subject = f"[Pokemon Stock Alert] {len(in_stock_items)} item(s) now in stock!"

    # Group items by set for a cleaner email
    by_set = defaultdict(list)
    for item in in_stock_items:
        by_set[item.get("set", "Unknown Set")].append(item)

    lines = ["The following Pokemon packs are now in stock:\n"]
    for set_name, items in sorted(by_set.items()):
        lines.append(f"== {set_name} ==")
        for item in items:
            lines += [
                f"  Product : {item['name']}",
                f"  Retailer: {item['retailer']}",
                f"  Status  : {item['status']}",
                f"  Link    : {item['url']}",
                "",
            ]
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
# Main loop
# ---------------------------------------------------------------------------

def filter_products_by_set(products: list, set_name: str) -> list:
    """Return only products whose 'set' field matches set_name (case-insensitive)."""
    target = set_name.lower()
    matched = [p for p in products if p.get("set", "").lower() == target]
    if not matched:
        available = sorted({p.get("set", "Unknown") for p in products})
        raise ValueError(
            f"No products found for set '{set_name}'. "
            f"Available sets: {', '.join(available)}"
        )
    return matched


def check_all_products(products: list) -> list:
    session = requests.Session()
    session.headers.update(HEADERS)

    in_stock_items = []

    for product in products:
        url = product["url"]
        name = product["name"]
        retailer = product.get("retailer", "Unknown")
        set_name = product.get("set", "Unknown Set")

        checker = get_checker(url)
        if not checker:
            logger.warning(f"No checker available for URL: {url}")
            continue

        logger.info(f"Checking: {name} [{retailer}] (Set: {set_name})")
        in_stock, status = checker(url, session)

        if in_stock is True:
            logger.info(f"  -> IN STOCK ({status})")
            in_stock_items.append(
                {"name": name, "set": set_name, "retailer": retailer, "url": url, "status": status}
            )
        elif in_stock is False:
            logger.info(f"  -> Not available ({status})")
        else:
            logger.warning(f"  -> Could not determine stock ({status})")

        time.sleep(2)  # be polite between requests

    return in_stock_items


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

    logger.info("Pokemon Pack Stock Scraper started")
    logger.info(f"Monitoring {len(products)} product(s) every {interval_minutes} minute(s)")

    while True:
        logger.info(f"\n{'=' * 55}")
        logger.info(f"Check at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info("=" * 55)

        in_stock_items = check_all_products(products)

        # Only alert for items not previously alerted (avoid repeat emails)
        new_in_stock = [i for i in in_stock_items if i["url"] not in _alerted_items]

        if new_in_stock:
            logger.info(f"\n{len(new_in_stock)} NEW item(s) in stock — sending alert email...")
            send_email_alert(new_in_stock)
            for item in new_in_stock:
                _alerted_items.add(item["url"])
        elif in_stock_items:
            logger.info(f"\n{len(in_stock_items)} item(s) in stock (already alerted).")
        else:
            logger.info("\nNothing in stock right now.")

        # Clear alert history for items that went back out of stock
        current_urls = {i["url"] for i in in_stock_items}
        gone_oos = _alerted_items - current_urls
        _alerted_items.difference_update(gone_oos)

        logger.info(f"\nNext check in {interval_minutes} minute(s)...")
        time.sleep(interval_minutes * 60)


if __name__ == "__main__":
    run()
