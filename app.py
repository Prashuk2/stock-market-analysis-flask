from flask import Flask, request, render_template, redirect
import sqlite3
import yfinance as yf
import requests
import os
import csv
from datetime import date
from difflib import get_close_matches

# =========================================================
# CONFIG
# =========================================================
NEWS_API_KEY = os.getenv("NEWS_API_KEY")
if not NEWS_API_KEY:
    raise RuntimeError("NEWS_API_KEY not found")

app = Flask(__name__)
DB_NAME = "database.db"

# =========================================================
# LOAD FULL NSE STOCK LIST (3000+ STOCKS)
# =========================================================
NSE_STOCKS = {}

def load_nse_stocks():
    with open("nse_symbols.csv", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            symbol = row["SYMBOL"].strip().upper()
            name = row["NAME OF COMPANY"].strip().upper()

            NSE_STOCKS[symbol] = symbol
            NSE_STOCKS[name] = symbol

load_nse_stocks()

# =========================================================
# DATABASE
# =========================================================
def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS portfolio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_name TEXT UNIQUE,
                total_qty INTEGER,
                avg_price REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sell_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_name TEXT,
                quantity INTEGER,
                sell_price REAL,
                sell_date TEXT
            )
        """)

init_db()

# =========================================================
# NORMALIZATION + NAME THINKING
# =========================================================
def normalize_stock_name(text: str) -> str:
    text = text.upper().strip()
    for w in [" LTD", " LIMITED", " INDUSTRIES", " CORP", " CORPORATION", " SERVICES"]:
        text = text.replace(w, "")
    return text.strip()

def resolve_stock_symbol(user_input: str):
    cleaned = normalize_stock_name(user_input)

    # Exact match
    if cleaned in NSE_STOCKS:
        return NSE_STOCKS[cleaned]

    # Fuzzy match across ALL NSE stocks
    matches = get_close_matches(
        cleaned,
        NSE_STOCKS.keys(),
        n=1,
        cutoff=0.65
    )

    if matches:
        return NSE_STOCKS[matches[0]]

    return None

# =========================================================
# PRICE FETCH + CACHE
# =========================================================
price_cache = {}

def clear_price_cache():
    price_cache.clear()

def get_current_price(stock_input):
    symbol = resolve_stock_symbol(stock_input)
    if not symbol:
        return None, None

    try:
        ticker = yf.Ticker(symbol + ".NS")

        # Intraday first
        data = ticker.history(period="1d", interval="5m")

        # Fallback
        if data.empty:
            data = ticker.history(period="5d")

        if data.empty:
            return symbol, None

        return symbol, round(data["Close"].iloc[-1], 2)

    except Exception:
        return symbol, None

def get_cached_price(stock):
    if stock not in price_cache:
        price_cache[stock] = get_current_price(stock)
    return price_cache[stock]

# =========================================================
# AI LOGIC
# =========================================================
def rule_based_reentry_verdict(stock, avg_price, current_price):
    if not current_price:
        return "WAIT", 50, "Insufficient price data"

    pct = ((current_price - avg_price) / avg_price) * 100

    try:
        hist = yf.Ticker(stock + ".NS").history(period="1mo")
        if hist.empty:
            return "WAIT", 50, "No trend data"
        trend = hist["Close"].iloc[-1] - hist["Close"].iloc[0]
    except Exception:
        return "WAIT", 50, "Trend unavailable"

    if pct < -5 and trend > 0:
        return "RE-ENTER", 82, "Price corrected, trend positive"
    if pct > 10:
        return "WAIT", 65, "Stock already moved up"
    if trend < 0:
        return "AVOID", 75, "Downtrend"

    return "WAIT", 55, "No strong signal"

# =========================================================
# ROUTES
# =========================================================
@app.route("/")
def home():
    return render_template("index.html", error=None, today=date.today())

@app.route("/add-stock-form", methods=["POST"])
def add_stock_form():
    try:
        raw = request.form["stock_name"]
        qty = int(request.form["quantity"])
        price = float(request.form["selling_price"])
        sell_date = request.form["sell_date"]
    except Exception:
        return render_template("index.html", error="❌ Invalid input")

    if qty <= 0 or price <= 0:
        return render_template("index.html", error="❌ Quantity & price must be positive")

    symbol, _ = get_current_price(raw)
    if not symbol:
        return render_template(
            "index.html",
            error="❌ Unsupported NSE stock"
        )

    with get_db() as conn:
        conn.execute("""
            INSERT INTO sell_history (stock_name, quantity, sell_price, sell_date)
            VALUES (?, ?, ?, ?)
        """, (symbol, qty, price, sell_date))

        row = conn.execute("""
            SELECT total_qty, avg_price FROM portfolio WHERE stock_name = ?
        """, (symbol,)).fetchone()

        if row:
            new_qty = row["total_qty"] + qty
            new_avg = round(
                (row["total_qty"] * row["avg_price"] + qty * price) / new_qty, 2
            )
            conn.execute("""
                UPDATE portfolio SET total_qty=?, avg_price=?
                WHERE stock_name=?
            """, (new_qty, new_avg, symbol))
        else:
            conn.execute("""
                INSERT INTO portfolio (stock_name, total_qty, avg_price)
                VALUES (?, ?, ?)
            """, (symbol, qty, price))

    return redirect("/portfolio")

@app.route("/portfolio")
def portfolio():
    clear_price_cache()

    with get_db() as conn:
        stocks = conn.execute("SELECT * FROM portfolio").fetchall()

    data = []
    for s in stocks:
        _, current_price = get_cached_price(s["stock_name"])
        avg = s["avg_price"]

        pct = round(((current_price - avg) / avg) * 100, 2) if current_price else None
        verdict, conf, reason = rule_based_reentry_verdict(
            s["stock_name"], avg, current_price
        )

        data.append({
            "id": s["id"],
            "stock_name": s["stock_name"],
            "quantity": s["total_qty"],
            "avg_price": avg,
            "current_price": current_price,
            "percent_change": pct,
            "verdict": verdict,
            "confidence": conf,
            "reason": reason
        })

    return render_template("portfolio.html", portfolio=data)

@app.route("/delete/<int:stock_id>", methods=["POST"])
def delete_stock(stock_id):
    with get_db() as conn:
        conn.execute("DELETE FROM portfolio WHERE id=?", (stock_id,))
    return redirect("/portfolio")

@app.route("/news/<stock>")
def news(stock):
    url = f"https://newsapi.org/v2/everything?q={stock}&apiKey={NEWS_API_KEY}"
    try:
        res = requests.get(url, timeout=5).json()
    except Exception:
        res = {}

    articles = [
        {"title": a.get("title"), "url": a.get("url"), "source": a.get("source", {}).get("name")}
        for a in res.get("articles", [])
    ]

    return render_template("news.html", stock=stock, articles=articles)

@app.route("/chart/<stock>")
def chart(stock):
    hist = yf.Ticker(stock + ".NS").history(period="1mo")

    dates = [d.strftime("%Y-%m-%d") for d in hist.index] if not hist.empty else []
    prices = hist["Close"].round(2).tolist() if not hist.empty else []

    with get_db() as conn:
        sells = conn.execute(
            "SELECT sell_date, sell_price FROM sell_history WHERE stock_name=?",
            (stock,)
        ).fetchall()

    sell_points = [{"x": s["sell_date"], "y": s["sell_price"]} for s in sells]

    return render_template(
        "chart.html",
        stock=stock,
        market_dates=dates,
        market_prices=prices,
        sell_points=sell_points
    )
@app.route('/learn')
def learn():
    return render_template('learn.html')
# =========================================================
# ENTRY
# =========================================================
if __name__ == "__main__":
    app.run(debug=True)
