"""
Portfolio Tracker Dashboard
Serves a live dashboard showing positions, current prices, and buy signals.

Usage:
    python3 dashboard.py
    Open http://localhost:5000 in your browser
"""

import json
import logging
from datetime import datetime
from flask import Flask, render_template, jsonify
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)


def load_portfolio() -> dict:
    with open("portfolio.json") as f:
        return json.load(f)


def fetch_quote(symbol: str, session) -> dict:
    """Fetch current price, previous close, and day change for a symbol."""
    try:
        ticker = yf.Ticker(symbol)
        info = ticker.fast_info
        price = getattr(info, "last_price", None)
        prev_close = getattr(info, "previous_close", None)

        if price is None or prev_close is None:
            hist = ticker.history(period="2d")
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])
                prev_close = float(hist["Close"].iloc[-2]) if len(hist) > 1 else price

        if price is None:
            return {"price": None, "prev_close": None, "change_pct": None}

        change_pct = ((price - prev_close) / prev_close * 100) if prev_close else 0.0
        return {
            "price": round(float(price), 2),
            "prev_close": round(float(prev_close), 2) if prev_close else None,
            "change_pct": round(float(change_pct), 2),
        }
    except Exception as exc:
        logger.warning(f"Could not fetch {symbol}: {exc}")
        return {"price": None, "prev_close": None, "change_pct": None}


def signal_for(price: float | None, buy_level: float | None) -> str:
    """Return BUY / NEAR / HOLD signal based on price vs buy level."""
    if price is None or not buy_level:
        return "—"
    if price <= buy_level:
        return "BUY"
    if price <= buy_level * 1.05:
        return "NEAR"
    return "HOLD"


@app.route("/")
def index():
    portfolio = load_portfolio()
    return render_template("dashboard.html", portfolio=portfolio)


@app.route("/api/prices")
def api_prices():
    portfolio = load_portfolio()
    all_positions = (
        portfolio["positions"]["long_term"]
        + portfolio["positions"]["swing"]
        + portfolio["positions"]["etfs"]
    )

    import yfinance as yf
    session = None  # yfinance manages its own session

    results = {}
    for pos in all_positions:
        symbol = pos["symbol"]
        quote = fetch_quote(symbol, session)
        quote["signal"] = signal_for(quote["price"], pos.get("buy_level"))
        quote["buy_level"] = pos.get("buy_level")
        if pos.get("entry_price"):
            quote["entry_price"] = pos["entry_price"]
            ep = pos["entry_price"]
            if quote["price"] is not None:
                quote["entry_pnl_pct"] = round((quote["price"] - ep) / ep * 100, 2)
        results[symbol] = quote

    return jsonify({
        "prices": results,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


if __name__ == "__main__":
    logger.info("Starting Portfolio Tracker Dashboard at http://localhost:5000")
    app.run(debug=True, host="0.0.0.0", port=5000)
