#!/usr/bin/env python3
"""Steam Community Market tracker: price history, alerts, holdings and profit after fees, order book,
HTML dashboard, inventory value, fee maths.

Read-only: talks only to Steam's public market endpoints (no login, no API key, no cookies).
Standard library only, Python 3.9+.  Run `python steam_market.py -h` for the commands.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import random
import re
import smtplib
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

BASE = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (compatible; steam-market-tracker/1.0)"
MARKET = "https://steamcommunity.com/market"
HOUR, DAY = 3600, 86400
MIN_DELAY = 3.0  # Steam tolerates roughly 15-20 market requests a minute per IP
REPORT_DAYS = 14
LOCK_STALE = 2 * HOUR
BLOCKS = "▁▂▃▄▅▆▇█"
RULES = ("buy_below", "sell_above", "move", "dip", "spike", "margin", "take_profit", "stop_loss")
NO_PRICE = {"lowest": None, "median": None, "volume": None}

# Steam currency codes accepted by the market endpoints.
CURRENCIES = {
    1: "USD", 2: "GBP", 3: "EUR", 4: "CHF", 5: "RUB", 6: "PLN", 7: "BRL", 8: "JPY", 9: "NOK",
    10: "IDR", 11: "MYR", 12: "PHP", 13: "SGD", 14: "THB", 15: "VND", 16: "KRW", 17: "TRY",
    18: "UAH", 19: "MXN", 20: "CAD", 21: "AUD", 22: "NZD", 23: "CNY", 24: "INR", 25: "CLP",
    26: "PEN", 27: "COP", 28: "ZAR", 29: "HKD", 30: "TWD", 31: "SAR", 32: "AED",
}
GAMES = {730: "CS2", 440: "TF2", 570: "Dota 2", 753: "Steam items", 252490: "Rust"}
DEFAULTS = {
    "currency": 1,
    "delay_seconds": 3.5,
    "alert_cooldown_hours": 12,
    "move_window_hours": 24,
    "avg_days": 7,
    "min_samples": 6,
    "min_volume": 0,
    "refresh_minutes": 0,
    "items": [],
    "holdings": [],
}


# --------------------------------------------------------------------------- small helpers

def now():
    return int(time.time())


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def money(v, cur):
    return "n/a" if v is None else f"{v:,.2f} {CURRENCIES.get(cur, '')}".strip()


def num(v):
    return "-" if v is None else f"{v:,.2f}"


def vol_text(v):
    return "-" if v is None else f"{v:,}"


def thr(item, key):
    v = item.get(key)
    return "-" if v is None else f"{v:g}"


def when(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def ago(ts, ref):
    d = max(ref - ts, 0)
    if d < 90:
        return "just now"
    if d < 90 * 60:
        return f"{round(d / 60)} min ago"
    if d < 36 * HOUR:
        return f"{round(d / HOUR)} h ago"
    return f"{round(d / DAY)} d ago"


def pct_change(new, old):
    return None if not new or not old else (new / old - 1) * 100


def fmt_pct(p):
    return "-" if p is None else f"{p:+.1f}%"


def listing_url(appid, name):
    return f"{MARKET}/listings/{appid}/{urllib.parse.quote(name, safe='')}"


def parse_listing_url(text):
    m = re.search(r"/market/listings/(\d+)/([^/?#]+)", text)
    return (int(m.group(1)), urllib.parse.unquote(m.group(2))) if m else None


def parse_price(text):
    """'$1,234.56' / '1.234,56€' / '3,--€' / 'RM12.34' / 'Rp 12.345' -> float (None if unreadable)."""
    if not text:
        return None
    s = text.replace("\xa0", " ").replace(",--", ",00").replace(".--", ".00")
    s = re.sub(r"[^\d.,]", "", s).strip(".,")
    if not any(ch.isdigit() for ch in s):
        return None
    dots, commas = s.count("."), s.count(",")
    if dots and commas:
        dec = "." if s.rfind(".") > s.rfind(",") else ","
    elif dots or commas:
        sep = "." if dots else ","
        # one separator followed by exactly three digits is a thousands separator ("1,234", "12.345")
        dec = sep if (s.count(sep) == 1 and len(s.rsplit(sep, 1)[1]) != 3) else None
    else:
        dec = None
    if dec:
        whole, frac = s.rsplit(dec, 1)
        s = re.sub(r"[.,]", "", whole) + "." + frac
    else:
        s = re.sub(r"[.,]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def parse_volume(text):
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


def loose_price(v):
    """Steam sometimes sends minor units as a digit string ('2711'), sometimes formatted text ('$27.11')."""
    if v is None or v == "":
        return None
    text = str(v).strip()
    return int(text) / 100 if text.isdigit() else parse_price(text)


def graph_best(graph):
    """First point of an order-book graph [[price, cumulative_qty, text], ...] is the best price."""
    try:
        return float(graph[0][0])
    except (TypeError, ValueError, IndexError):
        return None


def graph_depth(graph):
    try:
        return int(graph[-1][1])
    except (TypeError, ValueError, IndexError):
        return None


def bucket(values, n):
    """Drop Nones and average down to at most n points."""
    vals = [v for v in values if v is not None]
    if len(vals) <= n:
        return vals
    size, out = len(vals) / n, []
    for i in range(n):
        chunk = vals[int(i * size): max(int((i + 1) * size), int(i * size) + 1)]
        out.append(sum(chunk) / len(chunk))
    return out


def sparkline(values, width=40):
    vals = bucket(values, width)
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    if hi == lo:
        return BLOCKS[3] * len(vals)
    return "".join(BLOCKS[round((v - lo) / (hi - lo) * (len(BLOCKS) - 1))] for v in vals)


def print_table(headers, rows, right=()):
    cols = list(zip(headers, *rows))
    widths = [max(len(str(c)) for c in col) for col in cols]

    def line(cells):
        return "  ".join(
            str(c).rjust(w) if i in right else str(c).ljust(w) for i, (c, w) in enumerate(zip(cells, widths))
        ).rstrip()

    print(line(headers))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(line(r))


def load_dotenv(path):
    """Tiny .env reader so cron jobs don't need exported variables."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if raw and not raw.startswith("#") and "=" in raw:
            k, v = raw.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


# --------------------------------------------------------------------------- Steam fees

def buyer_pays(received, steam_pct=0.05, game_pct=0.10):
    """Amounts in minor units (cents). Mirrors the arithmetic of Steam's own market page."""
    steam_fee = int(math.floor(max(received * steam_pct, 1)))
    game_fee = int(math.floor(max(received * game_pct, 1))) if game_pct > 0 else 0
    return received + steam_fee + game_fee, steam_fee, game_fee


def seller_receives(total, steam_pct=0.05, game_pct=0.10):
    """Largest payout whose buyer price does not exceed `total`."""
    est = int(total / (1 + steam_pct + game_pct))
    best = 0
    for r in range(max(est - 5, 1), est + 6):
        if buyer_pays(r, steam_pct, game_pct)[0] <= total:
            best = r
    return best


def net_of_fees(price, steam_pct=0.05, game_pct=0.10):
    """What the seller receives for one item listed at `price` (major units)."""
    return seller_receives(round(price * 100), steam_pct, game_pct) / 100


def break_even(cost, steam_pct=0.05, game_pct=0.10):
    """Lowest listing price at which selling returns `cost` after fees."""
    return buyer_pays(round(cost * 100), steam_pct, game_pct)[0] / 100


def flip_margin(bid, ask, steam_pct=0.05, game_pct=0.10):
    """Buy through a buy order one tick above the best bid, then list one tick under the best ask."""
    cost = round(bid * 100) + 1
    listed = max(round(ask * 100) - 1, 1)
    net = seller_receives(listed, steam_pct, game_pct)
    return {"cost": cost / 100, "list": listed / 100, "net": net / 100,
            "profit": (net - cost) / 100, "pct": (net - cost) / cost * 100}


def position(holding):
    """(quantity, total cost, average unit cost) across a holding's lots."""
    qty = sum(lot["qty"] for lot in holding["lots"])
    cost = sum(lot["qty"] * lot["cost"] for lot in holding["lots"])
    return qty, cost, (cost / qty if qty else 0.0)


# --------------------------------------------------------------------------- Steam client

class SteamError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class RateLimited(SteamError):
    pass


def retry_after(err):
    try:
        return int(err.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        return 0


class Steam:
    """Polite HTTP client: one request every few seconds, backs off on HTTP 429."""

    def __init__(self, delay=3.5, retries=2):
        self.delay = max(float(delay), MIN_DELAY)
        self.retries = retries
        self._last = 0.0

    def _throttle(self):
        wait = self.delay + random.uniform(0, 0.6) - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)

    def _get(self, url, params=None, parse=True):
        if params:
            url += "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        accept = "application/json" if parse else "text/html"
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
        for attempt in range(self.retries + 1):
            final = attempt == self.retries
            self._throttle()
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                self._last = time.monotonic()
                return json.loads(body) if parse else body
            except urllib.error.HTTPError as e:
                self._last = time.monotonic()
                code, hinted = e.code, retry_after(e)
                e.close()
                if code == 429:
                    if final:
                        raise RateLimited("Steam is rate-limiting this IP (HTTP 429)", 429) from e
                    pause = min(hinted or 60 * 2 ** attempt, 600)
                    log(f"HTTP 429 from Steam, pausing {pause}s")
                    time.sleep(pause)
                elif code >= 500 and not final:
                    time.sleep(5 * 2 ** attempt)
                else:
                    raise SteamError(f"HTTP {code} from Steam", code) from e
            except (OSError, ValueError) as e:  # network trouble, timeouts, bad JSON
                self._last = time.monotonic()
                if final:
                    raise SteamError(f"network or response error: {e}") from e
                time.sleep(5 * 2 ** attempt)

    def get_json(self, url, params=None):
        return self._get(url, params, parse=True)

    def get_text(self, url, params=None):
        return self._get(url, params, parse=False)

    def fetch_price(self, appid, name, cur):
        """priceoverview: lowest listing, 24h median and 24h volume. None if Steam doesn't know the item."""
        data = self.get_json(f"{MARKET}/priceoverview/", {"appid": appid, "currency": cur, "market_hash_name": name})
        if not isinstance(data, dict) or not data.get("success"):
            return None
        return {
            "lowest": parse_price(data.get("lowest_price")),
            "median": parse_price(data.get("median_price")),
            "volume": parse_volume(data.get("volume")),
        }

    def fetch_nameid(self, appid, name):
        """The numeric id the order-book endpoint needs. Steam only exposes it inside the listing page."""
        page = self.get_text(listing_url(appid, name))
        m = re.search(r"Market_LoadOrderSpread\(\s*(\d+)\s*\)", page)
        return int(m.group(1)) if m else None

    def fetch_orders(self, nameid, cur):
        """Best buy order (bid) and best sell order (ask), with how many orders the book shows."""
        data = self.get_json(f"{MARKET}/itemordershistogram", {
            "country": "US", "language": "english", "currency": cur, "item_nameid": nameid, "two_factor": 0})
        if not isinstance(data, dict) or not data.get("success"):
            return None
        buys, sells = data.get("buy_order_graph") or [], data.get("sell_order_graph") or []
        bid, ask = graph_best(buys), graph_best(sells)
        if bid is None:
            bid = loose_price(data.get("highest_buy_order"))
        if ask is None:
            ask = loose_price(data.get("lowest_sell_order"))
        return {"bid": bid, "ask": ask, "bid_orders": graph_depth(buys), "ask_orders": graph_depth(sells)}

    def fetch_inventory(self, steamid, appid, contextid):
        """Public inventory -> (Counter of marketable name -> qty, total items, not-marketable items)."""
        counts, total, locked, start, desc = Counter(), 0, 0, None, {}
        while True:
            params = {"l": "english", "count": 2000}
            if start:
                params["start_assetid"] = start
            try:
                data = self.get_json(f"https://steamcommunity.com/inventory/{steamid}/{appid}/{contextid}", params)
            except SteamError as e:
                if e.status == 403:
                    raise SteamError("inventory is private, or the SteamID64 is wrong") from e
                raise
            if not data:
                break
            desc.update({(d["classid"], d.get("instanceid", "0")): d for d in data.get("descriptions", [])})
            for a in data.get("assets", []):
                d = desc.get((a["classid"], a.get("instanceid", "0")))
                qty = int(a.get("amount", 1))
                total += qty
                if d and d.get("marketable") and d.get("market_hash_name"):
                    counts[d["market_hash_name"]] += qty
                else:
                    locked += qty
            start = data.get("last_assetid") if data.get("more_items") else None
            if not start:
                break
        return counts, total, locked


# --------------------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
  ts INTEGER NOT NULL, appid INTEGER NOT NULL, name TEXT NOT NULL, currency INTEGER NOT NULL,
  lowest REAL, median REAL, volume INTEGER);
CREATE INDEX IF NOT EXISTS prices_idx ON prices (appid, name, currency, ts);
CREATE TABLE IF NOT EXISTS alerts (
  appid INTEGER, name TEXT, rule TEXT, ts INTEGER, PRIMARY KEY (appid, name, rule));
CREATE TABLE IF NOT EXISTS snapshots (
  ts INTEGER NOT NULL, steamid TEXT NOT NULL, appid INTEGER NOT NULL, currency INTEGER NOT NULL,
  items INTEGER, uniques INTEGER, value REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS nameids (
  appid INTEGER, name TEXT, nameid INTEGER, PRIMARY KEY (appid, name));
CREATE TABLE IF NOT EXISTS books (
  ts INTEGER NOT NULL, appid INTEGER NOT NULL, name TEXT NOT NULL, currency INTEGER NOT NULL,
  bid REAL, ask REAL, bid_orders INTEGER, ask_orders INTEGER);
CREATE INDEX IF NOT EXISTS books_idx ON books (appid, name, currency, ts);
CREATE TABLE IF NOT EXISTS sales (
  ts INTEGER NOT NULL, appid INTEGER NOT NULL, name TEXT NOT NULL, currency INTEGER NOT NULL,
  qty INTEGER NOT NULL, unit_cost REAL NOT NULL, unit_net REAL NOT NULL);
CREATE TABLE IF NOT EXISTS alert_log (
  ts INTEGER NOT NULL, appid INTEGER, name TEXT, rule TEXT, text TEXT);
"""


class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(str(path))
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)

    def add_price(self, ts, appid, name, cur, p):
        with self.c:
            self.c.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,?)",
                           (ts, appid, name, cur, p["lowest"], p["median"], p["volume"]))

    def latest(self, appid, name, cur, min_ts=0):
        return self.c.execute(
            "SELECT * FROM prices WHERE appid=? AND name=? AND currency=? AND ts>=? ORDER BY ts DESC LIMIT 1",
            (appid, name, cur, min_ts)).fetchone()

    def series(self, appid, name, cur, since=0):
        return self.c.execute(
            "SELECT * FROM prices WHERE appid=? AND name=? AND currency=? AND ts>=? ORDER BY ts",
            (appid, name, cur, since)).fetchall()

    def ref_price(self, appid, name, cur, since, before):
        """Earliest lowest-price observation in [since, before)."""
        r = self.c.execute(
            "SELECT lowest FROM prices WHERE appid=? AND name=? AND currency=? AND ts>=? AND ts<? "
            "AND lowest IS NOT NULL ORDER BY ts LIMIT 1", (appid, name, cur, since, before)).fetchone()
        return r[0] if r else None

    def alert_ts(self, appid, name, rule):
        r = self.c.execute("SELECT ts FROM alerts WHERE appid=? AND name=? AND rule=?", (appid, name, rule)).fetchone()
        return r[0] if r else None

    def set_alert(self, appid, name, rule, ts):
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO alerts VALUES (?,?,?,?)", (appid, name, rule, ts))

    def clear_alert(self, appid, name, rule):
        with self.c:
            self.c.execute("DELETE FROM alerts WHERE appid=? AND name=? AND rule=?", (appid, name, rule))

    def add_snapshot(self, ts, steamid, appid, cur, items, uniques, value, detail):
        with self.c:
            self.c.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?)",
                           (ts, steamid, appid, cur, items, uniques, value, detail))

    def snapshots(self, cur, since=0):
        return self.c.execute("SELECT * FROM snapshots WHERE currency=? AND ts>=? ORDER BY ts", (cur, since)).fetchall()

    def last_snapshot(self, steamid, appid, cur):
        return self.c.execute(
            "SELECT * FROM snapshots WHERE steamid=? AND appid=? AND currency=? ORDER BY ts DESC LIMIT 1",
            (steamid, appid, cur)).fetchone()

    def avg_price(self, appid, name, cur, since, before):
        """(mean lowest price, number of readings) in [since, before)."""
        r = self.c.execute(
            "SELECT AVG(lowest), COUNT(lowest) FROM prices WHERE appid=? AND name=? AND currency=? "
            "AND ts>=? AND ts<?", (appid, name, cur, since, before)).fetchone()
        return (r[0], r[1]) if r and r[1] else (None, 0)

    def nameid(self, appid, name):
        r = self.c.execute("SELECT nameid FROM nameids WHERE appid=? AND name=?", (appid, name)).fetchone()
        return r[0] if r else None

    def set_nameid(self, appid, name, nameid):
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO nameids VALUES (?,?,?)", (appid, name, nameid))

    def add_book(self, ts, appid, name, cur, b):
        with self.c:
            self.c.execute("INSERT INTO books VALUES (?,?,?,?,?,?,?,?)",
                           (ts, appid, name, cur, b["bid"], b["ask"], b["bid_orders"], b["ask_orders"]))

    def latest_book(self, appid, name, cur, min_ts=0):
        return self.c.execute(
            "SELECT * FROM books WHERE appid=? AND name=? AND currency=? AND ts>=? ORDER BY ts DESC LIMIT 1",
            (appid, name, cur, min_ts)).fetchone()

    def add_sale(self, ts, appid, name, cur, qty, unit_cost, unit_net):
        with self.c:
            self.c.execute("INSERT INTO sales VALUES (?,?,?,?,?,?,?)", (ts, appid, name, cur, qty, unit_cost, unit_net))

    def sales(self, cur, since=0):
        return self.c.execute("SELECT * FROM sales WHERE currency=? AND ts>=? ORDER BY ts", (cur, since)).fetchall()

    def log_alert(self, ts, appid, name, rule, text):
        with self.c:
            self.c.execute("INSERT INTO alert_log VALUES (?,?,?,?,?)", (ts, appid, name, rule, text))

    def recent_alerts(self, since, limit=50):
        return self.c.execute("SELECT * FROM alert_log WHERE ts>=? ORDER BY ts DESC LIMIT ?", (since, limit)).fetchall()


def load_cfg(path):
    cfg = dict(DEFAULTS)
    cfg["items"], cfg["holdings"] = [], []
    if path.exists():
        try:
            cfg.update(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError as e:
            sys.exit(f"{path} is not valid JSON: {e}")
    for it in cfg["items"]:
        if "name" not in it or "appid" not in it:
            sys.exit(f'{path}: every item needs an "appid" and a "name" (got {it}).')
        it["appid"] = int(it["appid"])
    spelling = {(i["appid"], i["name"].lower()): i["name"] for i in cfg["items"]}
    for h in cfg["holdings"]:
        if not all(k in h for k in ("appid", "name", "lots")):
            sys.exit(f'{path}: every holding needs "appid", "name" and "lots" (got {h}).')
        if not all("qty" in lot and "cost" in lot for lot in h["lots"]):
            sys.exit(f'{path}: every lot of "{h["name"]}" needs a "qty" and a "cost".')
        h["appid"] = int(h["appid"])
        h["name"] = spelling.get((h["appid"], h["name"].lower()), h["name"])  # one spelling per item
        h["lots"] = [{**lot, "qty": int(lot["qty"]), "cost": float(lot["cost"])} for lot in h["lots"]]
    return cfg


def save_cfg(path, cfg):
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def tracked(cfg):
    """The watchlist, plus any held item that isn't on it, so profit and loss stay current."""
    seen = {(i["appid"], i["name"].lower()) for i in cfg["items"]}
    extra = []
    for h in cfg["holdings"]:
        if (h["appid"], h["name"].lower()) not in seen:
            seen.add((h["appid"], h["name"].lower()))
            extra.append({"appid": h["appid"], "name": h["name"]})
    return cfg["items"] + extra


def cur_of(args, cfg):
    return args.currency or int(cfg["currency"])


def resolve_item(cfg, text, appid=None):
    """Listing URL, exact name or unique fragment of a watchlist name -> (appid, name)."""
    parsed = parse_listing_url(text)
    if parsed:
        return parsed
    items = [i for i in tracked(cfg) if appid in (None, i["appid"])]
    found = [i for i in items if i["name"].lower() == text.lower()]
    found = found or [i for i in items if text.lower() in i["name"].lower()]
    if len(found) != 1:
        sys.exit(f'"{text}" matches {len(found)} tracked items; be more specific or pass --appid.'
                 if found else f'"{text}" is not on the watchlist or in your holdings.')
    return found[0]["appid"], found[0]["name"]


# --------------------------------------------------------------------------- one run at a time

class Busy(Exception):
    pass


class Lock:
    """Overlapping cron jobs would double the request rate, so Steam-facing runs take turns."""

    def __init__(self, db_path):
        self.path = Path(db_path).with_suffix(".lock")

    def _stale(self):
        try:
            pid, started = (int(x) for x in self.path.read_text().split())
        except (OSError, ValueError):
            return True
        if now() - started > LOCK_STALE:
            return True
        if os.name != "nt":  # on Windows os.kill(pid, 0) would send Ctrl+C, so only the age counts there
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
        return False

    def __enter__(self):
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if not self._stale():
                    raise Busy(f"another run is in progress ({self.path.name})") from None
                self.path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w") as f:
                f.write(f"{os.getpid()} {now()}")
            return self
        raise Busy(f"could not take {self.path.name}")

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- alerts

def evaluate(item, cfg, cur, p, ref, avg=None, book=None):
    """Alert rules that currently hold for one fresh observation -> [(rule, message)]."""
    lowest = p["lowest"]
    if lowest is None:
        return []
    floor_volume = item.get("min_volume", cfg["min_volume"])
    if floor_volume and (p["volume"] or 0) < floor_volume:
        return []  # thin markets make the lowest listing noisy
    name, link, hits = item["name"], listing_url(item["appid"], item["name"]), []
    code = CURRENCIES.get(cur, "")
    buy, sell, move = item.get("buy_below"), item.get("sell_above"), item.get("move_pct")
    if buy is not None and lowest <= buy:
        hits.append(("buy_below", f"BUY   {name}: {money(lowest, cur)} (target ≤ {buy:g})  {link}"))
    if sell is not None and lowest >= sell:
        hits.append(("sell_above", f"SELL  {name}: {money(lowest, cur)} (target ≥ {sell:g})  {link}"))
    chg = pct_change(lowest, ref)
    if move and chg is not None and abs(chg) >= move:
        hours = float(item.get("move_window_hours", cfg["move_window_hours"]))
        hits.append(("move", f"MOVE  {name}: {chg:+.1f}% in {hours:g}h, now {money(lowest, cur)}  {link}"))
    gap, days = pct_change(lowest, avg), float(item.get("avg_days", cfg["avg_days"]))
    dip, spike = item.get("dip_pct"), item.get("spike_pct")
    if dip and gap is not None and gap <= -dip:
        hits.append(("dip", f"DIP   {name}: {money(lowest, cur)} is {abs(gap):.1f}% under its "
                            f"{days:g}-day average of {money(avg, cur)}  {link}"))
    if spike and gap is not None and gap >= spike:
        hits.append(("spike", f"SPIKE {name}: {money(lowest, cur)} is {gap:.1f}% over its "
                              f"{days:g}-day average of {money(avg, cur)}  {link}"))
    want = item.get("margin_pct")
    if want is not None and book and book.get("bid") and book.get("ask") and book["ask"] > book["bid"]:
        f = flip_margin(book["bid"], book["ask"])
        if f["pct"] >= want:
            hits.append(("margin", f"FLIP  {name}: buy order at {f['cost']:.2f}, list at {f['list']:.2f}, "
                                   f"keep {f['net']:.2f} ({f['pct']:+.1f}% after fees, {code})  {link}"))
    return hits


def evaluate_holding(h, cfg, cur, p):
    """Take-profit and stop-loss rules, measured after Steam's fees against the average cost."""
    qty, _, avg_cost = position(h)
    lowest = p["lowest"]
    if not qty or not avg_cost or lowest is None:
        return []
    floor_volume = cfg["min_volume"]
    if floor_volume and (p["volume"] or 0) < floor_volume:
        return []
    net = net_of_fees(lowest)
    pl, total = (net / avg_cost - 1) * 100, (net - avg_cost) * qty
    name, link, code = h["name"], listing_url(h["appid"], h["name"]), CURRENCIES.get(cur, "")
    take, stop, hits = h.get("take_profit_pct"), h.get("stop_loss_pct"), []
    detail = f"{qty} held, average cost {avg_cost:.2f}, lists at {lowest:.2f}, nets {net:.2f} each"
    if take is not None and pl >= take:
        hits.append(("take_profit", f"PROFIT {name}: {pl:+.1f}% after fees ({total:+,.2f} {code}); {detail}  {link}"))
    if stop is not None and pl <= -stop:
        hits.append(("stop_loss", f"LOSS   {name}: {pl:+.1f}% after fees ({total:+,.2f} {code}); {detail}  {link}"))
    return hits


def post(url, payload=None, raw=None, headers=None):
    hdrs = {"User-Agent": UA, **(headers or {})}
    data = raw
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=15):
        pass


def send_email(title, text):
    env = os.environ.get
    port = int(env("SMTP_PORT") or 587)
    msg = EmailMessage()
    msg["Subject"], msg["To"] = title, env("MAIL_TO")
    msg["From"] = env("MAIL_FROM") or env("SMTP_USER") or env("MAIL_TO")
    msg.set_content(text)
    ctx = ssl.create_default_context()
    if port == 465:
        conn = smtplib.SMTP_SSL(env("SMTP_HOST"), port, timeout=20, context=ctx)
    else:
        conn = smtplib.SMTP(env("SMTP_HOST"), port, timeout=20)
    with conn as smtp:
        if port != 465 and env("SMTP_STARTTLS", "1") != "0":
            smtp.starttls(context=ctx)
        if env("SMTP_USER"):
            smtp.login(env("SMTP_USER"), env("SMTP_PASSWORD") or "")
        smtp.send_message(msg)


def send_alerts(lines, title="Steam Market alert"):
    """Push to whichever channels are configured through environment variables or .env."""
    text, env, targets = "\n".join(lines), os.environ.get, []
    if env("DISCORD_WEBHOOK_URL"):
        targets.append(("Discord", lambda: post(env("DISCORD_WEBHOOK_URL"), {"content": text[:1900]})))
    if env("SLACK_WEBHOOK_URL"):
        targets.append(("Slack", lambda: post(env("SLACK_WEBHOOK_URL"), {"text": text[:3000]})))
    if env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID"):
        tg_url = f"https://api.telegram.org/bot{env('TELEGRAM_BOT_TOKEN')}/sendMessage"
        targets.append(("Telegram", lambda: post(tg_url, {"chat_id": env("TELEGRAM_CHAT_ID"), "text": text[:4000]})))
    if env("NTFY_TOPIC"):
        ntfy_url = f"https://ntfy.sh/{env('NTFY_TOPIC')}"
        targets.append(("ntfy", lambda: post(ntfy_url, raw=text.encode("utf-8"), headers={"Title": title})))
    if env("WEBHOOK_URL"):
        targets.append(("webhook", lambda: post(env("WEBHOOK_URL"), {"title": title, "text": text, "lines": list(lines)})))
    if env("SMTP_HOST") and env("MAIL_TO"):
        targets.append(("email", lambda: send_email(title, text)))
    for label, send in targets:
        try:
            send()
            log(f"Sent to {label}")
        except Exception as e:  # a broken channel must never stop the tracker
            log(f"Could not send to {label}: {e}")


# --------------------------------------------------------------------------- one tracking pass

def wants_book(it):
    return bool(it.get("orders")) or it.get("margin_pct") is not None


def get_nameid(steam, db, it):
    if it.get("nameid"):
        return int(it["nameid"])
    nameid = db.nameid(it["appid"], it["name"])
    if nameid is None:
        nameid = steam.fetch_nameid(it["appid"], it["name"])
        if nameid:
            db.set_nameid(it["appid"], it["name"], nameid)
    return nameid


def fetch_book(steam, db, it, cur, p):
    """Order-book snapshot for one item, or None. RateLimited and SteamError are the caller's to handle."""
    nameid = get_nameid(steam, db, it)
    if not nameid:
        log(f"{it['name']}: couldn't find its order-book id. Set \"nameid\" on the item to override.")
        return None
    book = steam.fetch_orders(nameid, cur)
    ref, ask = p.get("lowest"), (book or {}).get("ask")
    if ref and ask and not 0.2 <= ask / ref <= 5:  # guards against a units mix-up
        log(f"{it['name']}: order-book prices look off (ask {ask} against a lowest listing of {ref}); ignoring them.")
        return None
    return book


def run_check(cfg, db, cur, send=True, steam=None, force=False):
    items = tracked(cfg)
    if not items:
        log('Watchlist is empty. Add something first, e.g.: add 730 "AK-47 | Redline (Field-Tested)" --buy-below 12')
        return 0
    steam = steam or Steam(cfg["delay_seconds"])
    cooldown = float(cfg["alert_cooldown_hours"]) * HOUR
    held = {(h["appid"], h["name"]): h for h in cfg["holdings"]}
    lines, ok, failed, skipped, deferred = [], 0, 0, 0, 0
    for idx, it in enumerate(items):
        appid, name = it["appid"], it["name"]
        every = float(it.get("refresh_minutes", cfg["refresh_minutes"])) * 60
        if every and not force and db.latest(appid, name, cur, now() - every * 0.9):
            skipped += 1  # fetched recently enough for this item's refresh rate
            continue
        try:
            p = steam.fetch_price(appid, name, cur)
        except RateLimited as e:
            log(f"{e}. Stopping this pass; the remaining items are retried next time.")
            deferred = len(items) - idx
            break
        except SteamError as e:
            log(f"{name}: {e}")
            failed += 1
            continue
        if p is None:
            log(f"{name}: Steam has no data. Check the exact market name.")
            failed += 1
            continue
        ts = now()
        db.add_price(ts, appid, name, cur, p)
        ok += 1
        log(f"{name}: {money(p['lowest'], cur)} (median {money(p['median'], cur)}, volume {p['volume']})")
        book, limited = None, False
        if wants_book(it):
            try:
                book = fetch_book(steam, db, it, cur, p)
            except RateLimited as e:
                log(f"{e}. Skipping the order book and stopping this pass.")
                limited = True
            except SteamError as e:
                log(f"{name}: order book unavailable ({e})")
            if book:
                db.add_book(ts, appid, name, cur, book)
        window = float(it.get("move_window_hours", cfg["move_window_hours"])) * HOUR
        avg = None
        if it.get("dip_pct") or it.get("spike_pct"):
            days = float(it.get("avg_days", cfg["avg_days"]))
            mean, readings = db.avg_price(appid, name, cur, ts - days * DAY, ts)
            avg = mean if readings >= int(it.get("min_samples", cfg["min_samples"])) else None
        hits = evaluate(it, cfg, cur, p, db.ref_price(appid, name, cur, ts - window, ts), avg, book)
        if (appid, name) in held:
            hits += evaluate_holding(held[(appid, name)], cfg, cur, p)
        active = {rule for rule, _ in hits}
        for rule, text in hits:
            last = db.alert_ts(appid, name, rule)
            if last is None or ts - last >= cooldown:  # alert on crossing, then remind once per cooldown
                db.set_alert(appid, name, rule, ts)
                db.log_alert(ts, appid, name, rule, text)
                lines.append(text)
        for rule in RULES:
            if rule not in active:
                db.clear_alert(appid, name, rule)  # condition cleared: next crossing alerts immediately
        if limited:
            deferred = len(items) - idx - 1
            break
    for text in lines:
        log("ALERT " + text)
    if lines and send:
        send_alerts(lines)
    note = (f", {skipped} not due" if skipped else "") + (f", {deferred} deferred by the rate limit" if deferred else "")
    log(f"Pass finished: {ok} updated, {failed} failed{note}.")
    return 0 if ok or not (failed or deferred) else 1


# --------------------------------------------------------------------------- HTML dashboard

CSS = """
:root{--bg:#eef2f5;--surface:#fff;--ink:#14202b;--mute:#5d6c7a;--line:#d9e0e6;--up:#0b7a5a;--down:#b3362b;--trace:#2c5d8f}
@media (prefers-color-scheme:dark){:root{--bg:#10171e;--surface:#17212b;--ink:#e4ebf1;--mute:#8b9aa8;--line:#25323f;--up:#52c79b;--down:#ff8a7a;--trace:#7fb0e0}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 "Segoe UI Variable","Segoe UI",system-ui,-apple-system,"Helvetica Neue",sans-serif}
main{max-width:1240px;margin:0 auto;padding:32px 20px 56px}
h1{font-size:24px;font-weight:650;margin:0 0 2px;letter-spacing:-.01em}
h2{font-size:17px;font-weight:600;margin:36px 0 10px}
.meta{color:var(--mute);margin:0 0 24px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:8px;overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:860px}
th,td{padding:11px;text-align:left;vertical-align:middle;border-bottom:1px solid var(--line)}
th{font-size:13px;font-weight:600;color:var(--mute);white-space:nowrap}
tbody tr:last-child td{border-bottom:0}
td:first-child{min-width:12rem}
.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.nw{white-space:nowrap}
.game{display:block;color:var(--mute);font-size:13px}
.mute{color:var(--mute)}.up{color:var(--up)}.down{color:var(--down)}
a{color:inherit;text-decoration-color:var(--mute);text-underline-offset:3px}
a:focus-visible{outline:2px solid var(--trace);outline-offset:2px}
svg{display:block;color:var(--trace)}
code{font-size:13px}
.feed{list-style:none;margin:0;padding:4px 0}
.feed li{display:flex;gap:16px;padding:10px 14px;border-bottom:1px solid var(--line)}
.feed li:last-child{border-bottom:0}
.feed li>span:first-child{min-width:6.5rem}
"""


def spark_svg(values, w=136, h=38):
    vals = bucket(values, 120)
    if len(vals) < 2:
        return '<span class="mute">not enough data</span>'
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    step = (w - 8) / (len(vals) - 1)
    pts = [(4 + i * step, h - 5 - (v - lo) / span * (h - 10)) for i, v in enumerate(vals)]
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    tone = "up" if vals[-1] >= vals[0] else "down"
    return (f'<svg class="{tone}" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
            f'<polyline points="{path}" fill="none" stroke="currentColor" stroke-width="1.6" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
            f'<circle cx="{pts[-1][0]:.1f}" cy="{pts[-1][1]:.1f}" r="2.6" fill="currentColor"/></svg>')


def html_row(*cells):
    return "<tr>" + "".join(f'<td class="{c}">{v}</td>' if c else f"<td>{v}</td>" for v, c in cells) + "</tr>"


RULE_LABELS = (("buy_below", "buy ≤ {}"), ("sell_above", "sell ≥ {}"), ("move_pct", "move {}%"),
               ("dip_pct", "dip {}%"), ("spike_pct", "spike {}%"), ("margin_pct", "flip {}%"))


def rule_bits(item):
    return [label.format(f"{item[key]:g}") for key, label in RULE_LABELS if item.get(key) is not None]


def strip_link(text):
    return re.sub(r"\s+https?://\S+\s*$", "", text)


def write_report(db, cfg, cur, days, out):
    t, esc, code = now(), html.escape, CURRENCIES.get(cur, "")

    def named(appid, name):
        url = esc(listing_url(appid, name), quote=True)
        game = esc(GAMES.get(appid, f"app {appid}"))
        return f'<a href="{url}" target="_blank" rel="noopener">{esc(name)}</a><span class="game">{game}</span>'

    def card(title, head, body_rows):
        return (f'<h2>{title}</h2><div class="card"><table><thead><tr>{head}</tr></thead>'
                f'<tbody>{"".join(body_rows)}</tbody></table></div>')

    books = {(i["appid"], i["name"]): db.latest_book(i["appid"], i["name"], cur) for i in cfg["items"]}
    show_books = any(books.values())
    rows = []
    for it in cfg["items"]:
        appid, name = it["appid"], it["name"]
        series = db.series(appid, name, cur, t - days * DAY)
        last = series[-1] if series else None
        lows = [r["lowest"] for r in series if r["lowest"] is not None]
        chg = pct_change(last["lowest"], db.ref_price(appid, name, cur, last["ts"] - DAY, last["ts"])) if last else None
        tone = "" if chg is None else ("up" if chg >= 0 else "down")
        cells = [
            (named(appid, name), ""),
            (num(last["lowest"]) if last else "-", "n"),
            (fmt_pct(chg), f"n {tone}".strip()),
            (num(last["median"]) if last else "-", "n"),
            (vol_text(last["volume"]) if last else "-", "n"),
        ]
        if show_books:
            book = books[(appid, name)]
            if book and book["bid"] is not None and book["ask"] is not None:
                spread = fmt_pct(pct_change(book["ask"], book["bid"])).lstrip("+")
                cells.append((f'{num(book["bid"])} / {num(book["ask"])}<span class="game">spread {spread}</span>', "n"))
            else:
                cells.append(("-", "n"))
        cells += [
            (f"{min(lows):,.2f} – {max(lows):,.2f}" if lows else "-", "n"),
            ("<br>".join(esc(bit) for bit in rule_bits(it)) or "-", "mute nw"),
            (spark_svg(lows), ""),
            (ago(last["ts"], t) if last else "never", "mute nw"),
        ]
        rows.append(html_row(*cells))
    head = (f'<th>Item</th><th class="n">Lowest ({esc(code)})</th><th class="n">24h</th>'
            '<th class="n">Median</th><th class="n">Volume</th>'
            + ('<th class="n">Bid / ask</th>' if show_books else "")
            + f'<th class="n">{days}-day range</th><th>Alerts</th><th>Trend</th><th>Updated</th>')
    watch = card("Watchlist", head, rows) if rows else (
        '<h2>Watchlist</h2><p class="mute">Nothing on the watchlist yet. Add an item with '
        '<code>python steam_market.py add 730 "AK-47 | Redline (Field-Tested)"</code>.</p>')

    hold_rows = []
    for h in cfg["holdings"]:
        qty, cost, avg = position(h)
        last = db.latest(h["appid"], h["name"], cur)
        price = last["lowest"] if last else None
        goals = [f"{label} {h[key]:g}%" for label, key in (("profit", "take_profit_pct"), ("loss", "stop_loss_pct"))
                 if h.get(key) is not None]
        worth, pl, tone = "-", "-", ""
        if price is not None:
            net = net_of_fees(price) * qty
            worth, tone = num(net), ("up" if net >= cost else "down")
            pl = f"{net - cost:+,.2f} ({fmt_pct(pct_change(net, cost))})"
        hold_rows.append(html_row(
            (named(h["appid"], h["name"]), ""), (qty, "n"), (num(avg), "n"), (num(price), "n"), (worth, "n"),
            (pl, f"n {tone}".strip()), (num(break_even(avg)), "n"), (esc(", ".join(goals)) or "-", "mute nw")))
    holdings = ""
    if hold_rows:
        holdings = card("Holdings", f'<th>Item</th><th class="n">Held</th><th class="n">Average cost</th>'
                        f'<th class="n">Lowest</th><th class="n">Worth after fees</th>'
                        f'<th class="n">Profit or loss</th><th class="n">Break-even</th><th>Alerts</th>', hold_rows)
    sales = db.sales(cur)
    if sales:
        realised = sum(x["qty"] * (x["unit_net"] - x["unit_cost"]) for x in sales)
        holdings += f'<p class="mute">Realised so far: {realised:+,.2f} {esc(code)} over {len(sales)} sale(s).</p>'

    groups = {}
    for r in db.snapshots(cur):
        groups.setdefault((r["steamid"], r["appid"]), []).append(r)
    inv_rows = []
    for (steamid, appid), rs in groups.items():
        vals = [r["value"] for r in rs]
        chg = pct_change(vals[-1], vals[0]) if len(vals) > 1 else None
        tone = "" if chg is None else ("up" if chg >= 0 else "down")
        game = esc(GAMES.get(appid, f"app {appid}"))
        inv_rows.append(html_row(
            (f'{game}<span class="game">{esc(steamid)}</span>', ""),
            (rs[-1]["items"], "n"),
            (num(vals[-1]), "n"),
            (fmt_pct(chg), f"n {tone}".strip()),
            (spark_svg(vals), ""),
            (ago(rs[-1]["ts"], t), "mute nw"),
        ))
    inventory = ""
    if inv_rows:
        inventory = card("Inventory value", f'<th>Inventory</th><th class="n">Items</th>'
                         f'<th class="n">Value ({esc(code)})</th><th class="n">Change</th><th>Trend</th><th>Saved</th>',
                         inv_rows)

    feed = ""
    recent = db.recent_alerts(t - 7 * DAY, limit=8)
    if recent:
        entries = "".join(f'<li><span class="mute nw">{ago(r["ts"], t)}</span><span>{esc(strip_link(r["text"]))}</span></li>'
                          for r in recent)
        feed = f'<h2>Recent alerts</h2><div class="card"><ul class="feed">{entries}</ul></div>'

    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<meta http-equiv="refresh" content="300">'
        f"<title>Steam Market tracker</title><style>{CSS}</style></head><body><main>"
        "<h1>Steam Market tracker</h1>"
        f'<p class="meta">Updated {when(t)}. Prices are the lowest current listing, in {esc(code)}. '
        "Steam and the game's publisher usually take about 15% of a sale, so what you receive is lower.</p>"
        f"{watch}{holdings}{inventory}{feed}</main></body></html>"
    )
    Path(out).write_text(page, encoding="utf-8")
    log(f"Report written to {out}")


# --------------------------------------------------------------------------- commands

def cmd_add(args, cfg):
    parsed = parse_listing_url(args.target)
    if parsed:
        appid, name = parsed
    elif args.target.isdigit() and args.name:
        appid, name = int(args.target), args.name
    else:
        sys.exit('Usage: add <market listing URL>   or   add <appid> "<exact market name>"')
    if not args.no_verify:
        try:
            p = Steam(cfg["delay_seconds"]).fetch_price(appid, name, cur_of(args, cfg))
        except SteamError as e:
            sys.exit(f"Could not verify the item ({e}). Use --no-verify to add it anyway.")
        if p is None:
            sys.exit(f'Steam has no market data for "{name}" in app {appid}. The name must match the listing '
                     'exactly, including the wear in brackets. Use --no-verify to add it anyway.')
        log(f"Found it: lowest listing {money(p['lowest'], cur_of(args, cfg))}")
    entry = next((i for i in cfg["items"] if i["appid"] == appid and i["name"].lower() == name.lower()), None)
    created = entry is None
    if created:
        entry = {"appid": appid, "name": name}
        cfg["items"].append(entry)
    for key in ("buy_below", "sell_above", "move_pct", "min_volume", "dip_pct", "spike_pct", "avg_days",
                "margin_pct", "refresh_minutes", "nameid", "orders"):
        if getattr(args, key) is not None:
            entry[key] = getattr(args, key)
    save_cfg(args.config, cfg)
    print(f"{'Added' if created else 'Updated'}: {entry['name']} (app {appid}) -> {args.config}")


def cmd_remove(args, cfg):
    appid, name = resolve_item(cfg, args.target, args.appid)
    kept = [i for i in cfg["items"] if not (i["appid"] == appid and i["name"] == name)]
    if len(kept) == len(cfg["items"]):
        sys.exit(f'"{name}" is not in the watchlist.')
    cfg["items"] = kept
    save_cfg(args.config, cfg)
    print(f"Removed: {name}. Its price history stays in the database.")


def cmd_status(args, cfg):
    cur, db, rows, books = cur_of(args, cfg), DB(args.db), [], False
    for it in tracked(cfg):
        appid, name = it["appid"], it["name"]
        last, book = db.latest(appid, name, cur), db.latest_book(appid, name, cur)
        books = books or book is not None
        if last:
            chg = pct_change(last["lowest"], db.ref_price(appid, name, cur, last["ts"] - DAY, last["ts"]))
            cells = [num(last["lowest"]), num(last["median"]), vol_text(last["volume"]), fmt_pct(chg)]
            stamp = when(last["ts"])
        else:
            cells, stamp = ["-", "-", "-", "-"], "never"
        bid, ask = (book["bid"], book["ask"]) if book else (None, None)
        rows.append([name] + cells + [thr(it, "buy_below"), thr(it, "sell_above"), num(bid), num(ask),
                                      fmt_pct(pct_change(ask, bid)).lstrip("+"), stamp])
    if not rows:
        sys.exit("Nothing is tracked yet.")
    headers = ["item", "lowest", "median", "volume", "24h", "buy<=", "sell>=", "bid", "ask", "spread", "updated"]
    if not books:  # no order-book data anywhere: drop those three columns
        rows, headers = [r[:7] + r[10:] for r in rows], headers[:7] + headers[10:]
    print_table(headers, rows, right=set(range(1, 10 if books else 7)))


def cmd_check(args, cfg):
    cur, db = cur_of(args, cfg), DB(args.db)
    try:
        with Lock(args.db):
            rc = run_check(cfg, db, cur, send=not args.no_notify, force=args.force)
    except Busy as e:
        log(f"Skipping this run: {e}.")
        return 0
    if args.report:
        write_report(db, cfg, cur, REPORT_DAYS, BASE / "report.html")
    return rc


def cmd_watch(args, cfg):
    db = DB(args.db)
    log(f"Checking every {args.every:g} minutes. Ctrl+C to stop.")
    while True:
        try:
            cfg = load_cfg(args.config)  # pick up watchlist edits between passes
        except SystemExit as e:  # a half-saved file must not kill the watcher
            log(f"Keeping the previous watchlist: {e}")
        cur = cur_of(args, cfg)
        try:
            with Lock(args.db):
                run_check(cfg, db, cur)
            if args.report:
                write_report(db, cfg, cur, REPORT_DAYS, BASE / "report.html")
        except Busy as e:
            log(f"Skipping this pass: {e}.")
        except Exception as e:  # the next pass retries
            log(f"Pass failed: {e}")
        time.sleep(args.every * 60)


def cmd_history(args, cfg):
    cur = cur_of(args, cfg)
    appid, name = resolve_item(cfg, args.item, args.appid)
    rows = DB(args.db).series(appid, name, cur, now() - args.days * DAY)
    if not rows:
        sys.exit("No data for this item yet. Run `check` first.")
    lows = [r["lowest"] for r in rows if r["lowest"] is not None]
    print(f"{name} (app {appid}, {CURRENCIES.get(cur, cur)}): {len(rows)} observations in the last {args.days} days")
    if lows:
        print(f"  now {lows[-1]:.2f}   min {min(lows):.2f}   max {max(lows):.2f}   "
              f"avg {sum(lows) / len(lows):.2f}   change {fmt_pct(pct_change(lows[-1], lows[0]))}")
        print("  " + sparkline(lows))
    print()
    print_table(["time", "lowest", "median", "volume"],
                [[when(r["ts"]), num(r["lowest"]), num(r["median"]), vol_text(r["volume"])]
                 for r in rows[-args.rows:]], right={1, 2, 3})


def cmd_report(args, cfg):
    write_report(DB(args.db), cfg, cur_of(args, cfg), args.days, args.out)


def cmd_export(args, cfg):
    since = now() - args.days * DAY if args.days else 0
    rows = DB(args.db).c.execute("SELECT * FROM prices WHERE ts>=? ORDER BY ts, name", (since,)).fetchall()
    with open(args.out, "w", newline="", encoding="utf-8-sig") as f:  # BOM so Excel reads the ™ in names
        w = csv.writer(f)
        w.writerow(["time_utc", "appid", "name", "currency", "lowest", "median", "volume"])
        for r in rows:
            stamp = datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            w.writerow([stamp, r["appid"], r["name"], CURRENCIES.get(r["currency"], r["currency"]),
                        r["lowest"], r["median"], r["volume"]])
    print(f"Wrote {len(rows)} rows to {args.out}")


def inventory_run(args, cfg):
    cur = cur_of(args, cfg)
    ctx = args.context or (6 if args.appid == 753 else 2)
    steam, db = Steam(cfg["delay_seconds"]), DB(args.db)
    try:
        counts, total, locked = steam.fetch_inventory(args.steamid, args.appid, ctx)
    except SteamError as e:
        sys.exit(f"Could not read the inventory: {e}")
    if not counts:
        sys.exit(f"No marketable items found ({total} items in total).")
    log(f"{total} items, {len(counts)} distinct marketable ({locked} not marketable).")
    fresh = now() - args.max_age * 60
    held, fetched, pending, limited = [], 0, 0, False
    for name, qty in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        price, known = None, False
        row = db.latest(args.appid, name, cur, fresh)  # reuse recent observations, including "no listings"
        if row is not None:
            price, known = (row["lowest"] if row["lowest"] is not None else row["median"]), True
        elif not limited and fetched < args.max_fetch:
            try:
                p = steam.fetch_price(args.appid, name, cur) or NO_PRICE
                fetched += 1
                db.add_price(now(), args.appid, name, cur, p)
                price, known = (p["lowest"] if p["lowest"] is not None else p["median"]), True
                log(f"{fetched}/{args.max_fetch}  {name}: {num(price)}")
            except RateLimited as e:
                limited = True
                log(f"{e}. Using cached prices for the rest.")
            except SteamError as e:
                log(f"{name}: {e}")
        pending += 0 if known else 1
        held.append((name, qty, price))
    held.sort(key=lambda h: -(h[1] * (h[2] or 0)))
    value = sum(q * p for _, q, p in held if p)
    items = sum(q for _, q, _ in held)
    print()
    print_table(["item", "qty", "price", "value"],
                [[n, q, num(p), num(q * p if p else None)] for n, q, p in held[:args.top]], right={1, 2, 3})
    if len(held) > args.top:
        print(f"... and {len(held) - args.top} more")
    print(f"\nTotal at the lowest listing: {money(value, cur)} ({items} marketable items, {len(held)} distinct)")
    if args.watch_top:
        known = {(i["appid"], i["name"].lower()) for i in tracked(cfg)}
        new = [n for n, q, p in held[:args.watch_top] if p and (args.appid, n.lower()) not in known]
        for n in new:
            cfg["items"].append({"appid": args.appid, "name": n})
        if new:
            save_cfg(args.config, cfg)
        print(f"Watchlist: added {len(new)} of your top {args.watch_top} items." if new
              else f"Watchlist: your top {args.watch_top} items are already tracked.")
    if pending:
        print(f"{pending} items are still unpriced (rate limit or --max-fetch). Run it again: "
              "prices fetched so far are cached. Snapshot not saved.")
        return 1
    prev = db.last_snapshot(args.steamid, args.appid, cur)
    if prev:
        print(f"\nSince the snapshot from {when(prev['ts'])}: {value - prev['value']:+,.2f} {CURRENCIES.get(cur, '')} "
              f"({fmt_pct(pct_change(value, prev['value']))})")
        for delta, name, why in snapshot_diff(prev["detail"], held)[:5]:
            print(f"  {delta:+,.2f}  {name} ({why})")
    db.add_snapshot(now(), args.steamid, args.appid, cur, items, len(held), value,
                    json.dumps({n: [q, p] for n, q, p in held}))
    print("Snapshot saved. It feeds the inventory section of the report.")
    return 0


def cmd_inventory(args, cfg):
    try:
        with Lock(args.db):
            return inventory_run(args, cfg)
    except Busy as e:
        sys.exit(f"{e}. Try again in a minute.")


def cmd_fees(args, cfg):
    steam_pct, game_pct = args.steam_fee, args.publisher_fee
    if (args.amount is None) == (args.receive is None):
        sys.exit("Give either the buyer's price (fees 12.34) or --receive <amount>.")
    if args.receive is not None:
        got = round(args.receive * 100)
    else:
        got = seller_receives(round(args.amount * 100), steam_pct, game_pct)
    total, steam_fee, game_fee = buyer_pays(got, steam_pct, game_pct)
    print(f"Buyer pays   {total / 100:.2f}")
    print(f"Steam fee    {steam_fee / 100:.2f}")
    print(f"Game fee     {game_fee / 100:.2f}")
    print(f"You receive  {got / 100:.2f}")
    if args.amount is not None and total != round(args.amount * 100):
        print("(Steam can't split exactly that price; this is the closest listing price at or below it.)")


def snapshot_diff(prev_detail, held):
    """What moved the inventory's value since the last snapshot: [(change in value, name, why)], biggest first."""
    before = json.loads(prev_detail or "{}")
    after = {n: (q, p) for n, q, p in held}
    rows = []
    for name in set(before) | set(after):
        q0, p0 = before.get(name, (0, None))
        q1, p1 = after.get(name, (0, None))
        delta = q1 * (p1 or 0) - q0 * (p0 or 0)
        if abs(delta) < 0.005:
            continue
        if name not in before:
            why = f"new, {q1} held"
        elif name not in after:
            why = "gone"
        elif q1 != q0:
            why = f"quantity {q0} to {q1}"
        else:
            why = f"price {num(p0)} to {num(p1)}"
        rows.append((delta, name, why))
    rows.sort(key=lambda r: -abs(r[0]))
    return rows


def hold_target(args, cfg):
    """(appid, name, already tracked?) from a listing URL, '<appid> <exact name>' or a tracked name."""
    parsed = parse_listing_url(args.target)
    if parsed:
        appid, name = parsed
    elif args.target.isdigit():
        if not args.name:
            sys.exit('Usage: hold add <listing URL>, or hold add <appid> "<exact market name>", or a name you already track.')
        appid, name = int(args.target), args.name
    else:
        appid, name = resolve_item(cfg, args.target)
    known = next((i["name"] for i in tracked(cfg) if i["appid"] == appid and i["name"].lower() == name.lower()), None)
    return appid, known or name, known is not None


def find_holding(cfg, appid, name):
    return next((h for h in cfg["holdings"] if h["appid"] == appid and h["name"] == name), None)


def cmd_hold_add(args, cfg):
    if args.qty < 1 or args.cost < 0:
        sys.exit("--qty must be at least 1 and --cost can't be negative.")
    cur = cur_of(args, cfg)
    appid, name, known = hold_target(args, cfg)
    if not known and not args.no_verify:
        try:
            p = Steam(cfg["delay_seconds"]).fetch_price(appid, name, cur)
        except SteamError as e:
            sys.exit(f"Could not verify the item ({e}). Use --no-verify to add it anyway.")
        if p is None:
            sys.exit(f'Steam has no market data for "{name}" in app {appid}. Paste the listing URL, or use --no-verify.')
    h = find_holding(cfg, appid, name)
    if h is None:
        h = {"appid": appid, "name": name, "lots": []}
        cfg["holdings"].append(h)
    h["lots"].append({"qty": args.qty, "cost": args.cost, "date": args.date or datetime.now().strftime("%Y-%m-%d")})
    for key in ("take_profit_pct", "stop_loss_pct"):
        if getattr(args, key) is not None:
            h[key] = getattr(args, key)
    save_cfg(args.config, cfg)
    qty, _, avg = position(h)
    print(f"Holding {qty} x {name} at an average cost of {avg:.2f}. "
          f"Break-even listing price after fees: {break_even(avg):.2f}.")


def cmd_hold_sell(args, cfg):
    cur, db = cur_of(args, cfg), DB(args.db)
    appid, name = resolve_item(cfg, args.target, args.appid)
    h = find_holding(cfg, appid, name)
    if h is None:
        sys.exit(f'You don\'t hold "{name}".')
    owned = position(h)[0]
    if not 1 <= args.qty <= owned:
        sys.exit(f"You hold {owned}; --qty has to be between 1 and that.")
    if args.received is not None:
        net = args.received
    else:
        listed = args.listed
        if listed is None:
            last = db.latest(appid, name, cur)
            if not last or last["lowest"] is None:
                sys.exit("No stored price to go on. Pass --listed (what buyers pay) or --received (what you get).")
            listed = last["lowest"]
        net = net_of_fees(listed)
    left, spent = args.qty, 0.0
    for lot in list(h["lots"]):  # oldest lots go first
        take = min(left, lot["qty"])
        spent += take * lot["cost"]
        lot["qty"] -= take
        left -= take
        if lot["qty"] == 0:
            h["lots"].remove(lot)
        if not left:
            break
    unit_cost = spent / args.qty
    db.add_sale(now(), appid, name, cur, args.qty, unit_cost, net)
    if not h["lots"]:
        cfg["holdings"].remove(h)
    save_cfg(args.config, cfg)
    print(f"Sold {args.qty} x {name} at {net:.2f} each after fees (cost {unit_cost:.2f}): "
          f"realised {(net - unit_cost) * args.qty:+,.2f} {CURRENCIES.get(cur, '')} "
          f"({fmt_pct(pct_change(net, unit_cost))})")


def cmd_hold_list(args, cfg):
    cur, db, rows = cur_of(args, cfg), DB(args.db), []
    code, cost_all, net_all = CURRENCIES.get(cur, ""), 0.0, 0.0
    for h in cfg["holdings"]:
        qty, cost, avg = position(h)
        last = db.latest(h["appid"], h["name"], cur)
        price = last["lowest"] if last else None
        if price is None:
            rows.append([h["name"], qty, num(avg), "-", "-", "-", "-", num(break_even(avg))])
            continue
        net = net_of_fees(price) * qty
        cost_all, net_all = cost_all + cost, net_all + net
        rows.append([h["name"], qty, num(avg), num(price), num(net), f"{net - cost:+,.2f}",
                     fmt_pct(pct_change(net, cost)), num(break_even(avg))])
    sales = db.sales(cur)
    if not rows and not sales:
        print('No holdings yet. Record a purchase with: hold add <listing URL> --qty 10 --cost 0.55')
        return
    if rows:
        print_table(["item", "qty", "avg cost", "lowest", "worth net", "P/L", "P/L %", "break-even"], rows,
                    right={1, 2, 3, 4, 5, 6, 7})
        if cost_all:
            print(f"\nPriced holdings: {cost_all:,.2f} paid, worth {net_all:,.2f} after fees, "
                  f"{net_all - cost_all:+,.2f} {code} ({fmt_pct(pct_change(net_all, cost_all))}). "
                  "Valued at the lowest listing, so big stacks are optimistic.")
    if sales:
        realised = sum(x["qty"] * (x["unit_net"] - x["unit_cost"]) for x in sales)
        print(f"Realised so far: {realised:+,.2f} {code} over {len(sales)} sale(s).")


def cmd_hold_remove(args, cfg):
    appid, name = resolve_item(cfg, args.target, args.appid)
    kept = [h for h in cfg["holdings"] if not (h["appid"] == appid and h["name"] == name)]
    if len(kept) == len(cfg["holdings"]):
        sys.exit(f'You don\'t hold "{name}".')
    cfg["holdings"] = kept
    save_cfg(args.config, cfg)
    print(f"Removed {name} from your holdings (no sale recorded).")


def cmd_book(args, cfg):
    cur = cur_of(args, cfg)
    appid, name = resolve_item(cfg, args.item, args.appid)
    it = next((i for i in tracked(cfg) if i["appid"] == appid and i["name"] == name), {"appid": appid, "name": name})
    db, steam = DB(args.db), Steam(cfg["delay_seconds"])
    try:
        with Lock(args.db):
            p = steam.fetch_price(appid, name, cur)
            if p is None:
                sys.exit(f'Steam has no market data for "{name}".')
            book = fetch_book(steam, db, it, cur, p)
    except Busy as e:
        sys.exit(f"{e}. Try again in a minute.")
    except SteamError as e:
        sys.exit(f"Could not read the order book: {e}")
    if not book or book["bid"] is None or book["ask"] is None:
        sys.exit("Steam returned no usable order book for this item.")
    ts = now()
    db.add_price(ts, appid, name, cur, p)
    db.add_book(ts, appid, name, cur, book)
    print(f"{name} (app {appid}, {CURRENCIES.get(cur, '')})")
    print(f"  lowest listing    {num(p['lowest'])}")
    print(f"  best buy order    {book['bid']:.2f}   ({vol_text(book['bid_orders'])} orders in the book)")
    print(f"  best sell order   {book['ask']:.2f}   ({vol_text(book['ask_orders'])} listings in the book)")
    print(f"  spread            {book['ask'] - book['bid']:.2f}   ({fmt_pct(pct_change(book['ask'], book['bid'])).lstrip('+')} of the bid)")
    if book["ask"] > book["bid"]:
        f = flip_margin(book["bid"], book["ask"])
        print(f"\nFlip: buy order at {f['cost']:.2f}, list at {f['list']:.2f}, you keep {f['net']:.2f}: "
              f"{f['profit']:+.2f} ({f['pct']:+.1f}%) after fees.")
        print("That only pays if your buy order fills, and it can sit there a long time.")


def cmd_movers(args, cfg):
    cur, db, t, rows = cur_of(args, cfg), DB(args.db), now(), []
    for it in tracked(cfg):
        last = db.latest(it["appid"], it["name"], cur)
        if not last or last["lowest"] is None:
            continue
        then = db.ref_price(it["appid"], it["name"], cur, t - args.days * DAY, last["ts"])
        chg = pct_change(last["lowest"], then)
        if chg is not None:
            rows.append((chg, it["name"], then, last["lowest"], last["volume"]))
    if not rows:
        sys.exit("Not enough history yet. Run `check` a few times first.")
    rows.sort(key=lambda r: -abs(r[0]))
    print(f"Biggest moves over the last {args.days:g} day(s):")
    print_table(["item", "then", "now", "change", "volume"],
                [[n, num(a), num(b), fmt_pct(c), vol_text(v)] for c, n, a, b, v in rows[:args.top]],
                right={1, 2, 3, 4})


def build_digest(cfg, db, cur, days):
    t, code = now(), CURRENCIES.get(cur, "")
    lines = [f"Steam Market digest, last {days:g} day(s)"]
    paid = worth = 0.0
    for h in cfg["holdings"]:
        last = db.latest(h["appid"], h["name"], cur)
        if last and last["lowest"] is not None:
            qty, cost, _ = position(h)
            paid, worth = paid + cost, worth + net_of_fees(last["lowest"]) * qty
    if paid:
        lines.append(f"Holdings: worth {worth:,.2f} {code} after fees against {paid:,.2f} paid "
                     f"({fmt_pct(pct_change(worth, paid))})")
    groups = {}
    for r in db.snapshots(cur):
        groups.setdefault((r["steamid"], r["appid"]), []).append(r)
    for (steamid, appid), rs in groups.items():
        older = [r for r in rs if r["ts"] <= t - days * DAY]
        base, game = (older[-1] if older else rs[0]), GAMES.get(appid, f"app {appid}")
        text = f"Inventory {game}: {rs[-1]['value']:,.2f} {code}"
        if base is not rs[-1]:
            text += f" ({fmt_pct(pct_change(rs[-1]['value'], base['value']))} since {when(base['ts'])})"
        lines.append(text)
    movers = []
    for it in tracked(cfg):
        last = db.latest(it["appid"], it["name"], cur)
        if last and last["lowest"] is not None:
            chg = pct_change(last["lowest"], db.ref_price(it["appid"], it["name"], cur, t - days * DAY, last["ts"]))
            if chg is not None:
                movers.append((chg, it["name"], last["lowest"]))
    movers.sort(key=lambda m: -abs(m[0]))
    if movers:
        lines.append("Biggest moves: " + ", ".join(f"{n} {fmt_pct(c)} (now {num(v)})" for c, n, v in movers[:3]))
    fired = db.recent_alerts(t - days * DAY, limit=500)
    if fired:
        kinds = Counter(r["rule"] for r in fired)
        lines.append(f"Alerts: {len(fired)} (" + ", ".join(f"{k} {n}" for k, n in kinds.most_common()) + ")")
    else:
        lines.append("Alerts: none")
    return lines


def cmd_digest(args, cfg):
    lines = build_digest(cfg, DB(args.db), cur_of(args, cfg), args.days)
    print("\n".join(lines))
    if not args.no_notify:
        send_alerts(lines, title="Steam Market digest")


def cmd_alerts(args, cfg):
    rows = DB(args.db).recent_alerts(now() - args.days * DAY, args.limit)
    if not rows:
        print(f"No alerts in the last {args.days:g} day(s).")
        return
    for r in rows:
        print(f"{when(r['ts'])}  {r['text']}")


def cmd_prune(args, cfg):
    db, cutoff, gone = DB(args.db), now() - args.keep_days * DAY, {}
    with db.c:
        for table in ("prices", "books"):
            gone[table] = db.c.execute(
                f"DELETE FROM {table} WHERE ts < ? AND rowid NOT IN ("
                f"SELECT MIN(rowid) FROM {table} WHERE ts < ? GROUP BY appid, name, currency, ts / 86400)",
                (cutoff, cutoff)).rowcount
    db.c.execute("VACUUM")
    print(f"Kept one reading per item per day from before {when(cutoff)}: "
          f"removed {gone['prices']} price rows and {gone['books']} order-book rows.")


# --------------------------------------------------------------------------- CLI

EPILOG = """examples:
  steam_market.py add "https://steamcommunity.com/market/listings/730/Fracture%20Case" --buy-below 0.60
  steam_market.py add 440 "Mann Co. Supply Crate Key" --sell-above 2.50 --move-pct 8 --dip-pct 6
  steam_market.py check --report             one pass: fetch, store, alert, rebuild report.html
  steam_market.py watch --every 30 --report  keep running
  steam_market.py hold add fracture --qty 100 --cost 0.55 --take-profit 20 --stop-loss 15
  steam_market.py hold list                  profit or loss after Steam's fees
  steam_market.py book redline               best buy and sell orders, spread, flip margin
  steam_market.py digest                     daily summary, pushed to your alert channels
  steam_market.py history fracture --days 30
  steam_market.py inventory 76561198000000000 --appid 730 --watch-top 10
  steam_market.py fees --receive 10.00

app ids: 730 CS2, 440 TF2, 570 Dota 2, 753 Steam items (cards, backgrounds), 252490 Rust
"""


def build_parser():
    p = argparse.ArgumentParser(prog="steam_market.py", description="Steam Community Market tracker (read-only).",
                                epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=BASE / "watchlist.json", help="watchlist and settings (default: next to this script)")
    p.add_argument("--db", type=Path, default=BASE / "market.db", help="SQLite history (default: next to this script)")
    p.add_argument("--currency", type=int, help="Steam currency code, overrides the config (1 = USD)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def command(name, fn, help_):
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(func=fn)
        return sp

    s = command("add", cmd_add, "add an item to the watchlist, or update its alert thresholds")
    s.add_argument("target", help="market listing URL, or an app id such as 730")
    s.add_argument("name", nargs="?", help='exact market name, e.g. "AK-47 | Redline (Field-Tested)" (only with an app id)')
    s.add_argument("--buy-below", type=float, help="alert when the lowest listing is at or below this price")
    s.add_argument("--sell-above", type=float, help="alert when the lowest listing is at or above this price")
    s.add_argument("--move-pct", type=float, help="alert on a move of at least this many percent within the window")
    s.add_argument("--min-volume", type=int, help="ignore alerts while the 24h volume is below this")
    s.add_argument("--dip-pct", type=float, help="alert when the price is this many percent under its recent average")
    s.add_argument("--spike-pct", type=float, help="alert when the price is this many percent over its recent average")
    s.add_argument("--avg-days", type=float, help="days of history behind that average (default 7)")
    s.add_argument("--margin-pct", type=float,
                   help="alert when buying at the best bid and selling at the best ask nets this percent after fees")
    s.add_argument("--orders", action="store_const", const=True, help="record the order book on every check")
    s.add_argument("--refresh-minutes", type=float, help="fetch this item at most every N minutes")
    s.add_argument("--nameid", type=int, help="order-book id, if it can't be found automatically")
    s.add_argument("--no-verify", action="store_true", help="skip the test lookup")

    s = command("remove", cmd_remove, "remove an item from the watchlist")
    s.add_argument("target", help="listing URL, name, or a unique part of the name")
    s.add_argument("--appid", type=int)

    command("status", cmd_status, "show the latest stored prices for the watchlist")

    s = command("check", cmd_check, "run one pass: fetch prices, store them, send alerts")
    s.add_argument("--report", action="store_true", help="also rebuild report.html")
    s.add_argument("--no-notify", action="store_true", help="print alerts but don't push them")
    s.add_argument("--force", action="store_true", help="ignore refresh_minutes and fetch every item now")

    s = command("watch", cmd_watch, "keep checking on an interval")
    s.add_argument("--every", type=float, default=30, help="minutes between passes (default 30)")
    s.add_argument("--report", action="store_true", help="rebuild report.html after every pass")

    s = command("history", cmd_history, "price history for one item")
    s.add_argument("item", help="listing URL, name, or a unique part of the name")
    s.add_argument("--appid", type=int)
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--rows", type=int, default=10, help="how many recent observations to list")

    s = command("report", cmd_report, "write the HTML dashboard")
    s.add_argument("--days", type=int, default=REPORT_DAYS)
    s.add_argument("--out", type=Path, default=BASE / "report.html")

    s = command("export", cmd_export, "export stored prices to CSV")
    s.add_argument("--out", type=Path, default=BASE / "prices.csv")
    s.add_argument("--days", type=int, help="only the last N days")

    s = command("inventory", cmd_inventory, "value a public inventory at the lowest listing and save a snapshot")
    s.add_argument("steamid", help="SteamID64 (the 17-digit number)")
    s.add_argument("--appid", type=int, default=730)
    s.add_argument("--context", type=int, help="inventory context id (default 2, or 6 for app 753)")
    s.add_argument("--max-age", type=int, default=180, help="reuse prices newer than this many minutes (default 180)")
    s.add_argument("--max-fetch", type=int, default=60, help="new price lookups per run (default 60)")
    s.add_argument("--top", type=int, default=20, help="rows to print (default 20)")
    s.add_argument("--watch-top", type=int, metavar="N", help="make sure your N most valuable items are on the watchlist")

    s = command("fees", cmd_fees, "Steam fee calculator")
    s.add_argument("amount", nargs="?", type=float, help="the buyer's price; shows what you would receive")
    s.add_argument("--receive", type=float, help="the amount you want to receive; shows the price to list at")
    s.add_argument("--steam-fee", type=float, default=0.05, help="Steam's cut (default 0.05)")
    s.add_argument("--publisher-fee", type=float, default=0.10, help="the game's cut (default 0.10, as for CS2, TF2 and Dota 2)")

    s = sub.add_parser("hold", help="what you own: cost basis, profit after fees, take-profit and stop-loss alerts",
                       description="Holdings and profit or loss.")
    hs = s.add_subparsers(dest="action", required=True, metavar="action")

    def hold_cmd(name, fn, help_):
        sp = hs.add_parser(name, help=help_, description=help_)
        sp.set_defaults(func=fn)
        return sp

    s = hold_cmd("add", cmd_hold_add, "record a purchase (adds a lot to the holding)")
    s.add_argument("target", help="listing URL, an app id, or the name of an item you already track")
    s.add_argument("name", nargs="?", help="exact market name (only with an app id)")
    s.add_argument("--qty", type=int, required=True)
    s.add_argument("--cost", type=float, required=True, help="price paid per item")
    s.add_argument("--date", help="purchase date, YYYY-MM-DD (default today)")
    s.add_argument("--take-profit", dest="take_profit_pct", type=float, help="alert at this profit percent after fees")
    s.add_argument("--stop-loss", dest="stop_loss_pct", type=float, help="alert at this loss percent after fees")
    s.add_argument("--no-verify", action="store_true")

    s = hold_cmd("sell", cmd_hold_sell, "record a sale (oldest lots first) and log the realised profit")
    s.add_argument("target", help="listing URL, name, or a unique part of the name")
    s.add_argument("--appid", type=int)
    s.add_argument("--qty", type=int, required=True)
    g = s.add_mutually_exclusive_group()
    g.add_argument("--listed", type=float, help="the price buyers paid (default: the latest stored lowest price)")
    g.add_argument("--received", type=float, help="what you actually received after fees")

    hold_cmd("list", cmd_hold_list, "holdings with profit or loss after fees")
    s = hold_cmd("remove", cmd_hold_remove, "forget a holding without recording a sale")
    s.add_argument("target", help="listing URL, name, or a unique part of the name")
    s.add_argument("--appid", type=int)

    s = command("book", cmd_book, "order book for one item: best buy and sell orders, spread, flip margin")
    s.add_argument("item", help="listing URL, name, or a unique part of the name")
    s.add_argument("--appid", type=int)

    s = command("movers", cmd_movers, "biggest price moves among tracked items, from stored history")
    s.add_argument("--days", type=float, default=1)
    s.add_argument("--top", type=int, default=10)

    s = command("digest", cmd_digest, "summary of holdings, inventory, movers and alerts, pushed to your channels")
    s.add_argument("--days", type=float, default=1)
    s.add_argument("--no-notify", action="store_true", help="print only")

    s = command("alerts", cmd_alerts, "alerts that fired recently")
    s.add_argument("--days", type=float, default=7)
    s.add_argument("--limit", type=int, default=50)

    s = command("prune", cmd_prune, "thin out old history to one reading per item per day")
    s.add_argument("--keep-days", type=int, default=90, help="keep full detail this long (default 90)")
    return p


def main(argv=None):
    load_dotenv(BASE / ".env")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    cfg = load_cfg(args.config)
    try:
        return args.func(args, cfg) or 0
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
