#!/usr/bin/env python3
"""
zerodha-portfolio-analyser: a small local app for your Zerodha Kite portfolio.

Run:  python3 app.py        (opens http://localhost:8000)

- Each Zerodha account has its own folder: data/accounts/<client ID>/. Deleting that
  folder deletes that account's data and nothing else.
- Trades come from Kite Console tradebook CSV files you add with "Sync".
  They are saved in the account's trades.csv. Only new trades are added (matched by trade ID).
- The Kite holdings file (optional) tells the app about shares that never were trades
  (IPO, bonus, demerger, transfers, gold bonds) and is saved in the account's holdings.json.
- Daily prices come from Yahoo Finance (free) and are cached in data/prices/ once a day,
  shared by all accounts.
No packages to install: only the Python standard library is used.
"""
import base64
import csv
import itertools
import difflib
import io
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA = Path(os.environ.get("DATA_DIR", ROOT / "data")).resolve()
PRICES = DATA / "prices"  # shared by all accounts: prices are not personal
TICKERS = DATA / "tickers.json"  # optional, shared: {"KITE_SYMBOL or ISIN": "YAHOO.TICKER"}
ACCOUNTS = DATA / "accounts"  # one folder per account, named by its Zerodha client ID
# Files inside an account folder
TRADES = "trades.csv"
HOLDINGS = "holdings.json"
META = "meta.json"
OUTSIDE = "outside_lots.json"  # shares that came without a trade, dated as Console shows them
COST_SPLITS = "cost_splits.json"  # a demerger: {parent ISIN: {"date", "keep", "child"}}, worked out by --pnl
VERIFIED = "verified.json"  # what was last checked against Zerodha Console: see --verify
CATEGORIES = "categories.json"  # your own groups, like Gold or Stocks, and which holding is in which
ACCOUNT = "account.json"  # {"id": client ID, "name": account holder}
CLIENT_ID = re.compile(r"^[A-Z0-9]{2,12}$")
PORT = int(os.environ.get("PORT", "8000"))
EPS = 1e-6

FIELDS = ["symbol", "isin", "trade_date", "exchange", "segment", "series", "trade_type",
          "quantity", "price", "trade_id", "order_id", "order_execution_time"]
REQUIRED = ["symbol", "trade_date", "trade_type", "quantity", "price", "trade_id"]
ALIASES = {
    "trade_time": "order_execution_time", "execution_time": "order_execution_time",
    "type": "trade_type", "qty": "quantity", "qty.": "quantity", "date": "trade_date",
    "tradingsymbol": "symbol",
}
# Kite adds a series code to some symbols in the holdings file, e.g. GOLDBEES-E, SGBJUN28-GB
SERIES_SUFFIX = re.compile(r"-(E|F|GB|BE|BZ|SM|ST|GS|TB|N\d|X\d)$")
lock = threading.Lock()


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".%d.tmp" % threading.get_ident())
    tmp.write_text(text)
    tmp.replace(path)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def utc_day(ts, offset):
    return datetime.fromtimestamp(ts + offset, tz=timezone.utc).date().isoformat()


# ---------- reading files ----------

def norm_header(h):
    h = str(h or "").strip().lower().replace(" ", "_")
    return ALIASES.get(h, h)


def parse_date(s):
    s = str(s or "").strip()
    if re.fullmatch(r"\d{5}(\.\d+)?", s):  # a date cell from an .xlsx file (days since 1899-12-30)
        return (date(1899, 12, 30) + timedelta(days=int(float(s)))).isoformat()
    s = s[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError("unknown date: " + s)


def norm_id(s):
    """A trade or order ID as text. Undoes what Excel does to long numbers, or stops if it can't."""
    s = str(s or "").strip().lstrip("'")
    if re.fullmatch(r"\d+\.0*", s):  # 71500.0 -> 71500
        s = s.split(".")[0]
    if re.fullmatch(r"\d(\.\d+)?[eE]\+?\d+", s):
        raise ValueError("The trade IDs in this file were cut short by Excel (they look like " + s
                         + "). Please download the file again from Kite and add it without opening "
                         "and saving it in Excel.")
    return s


def num(s):
    s = str(s if s is not None else "").replace(",", "").strip()
    return float(s) if s else 0.0


def read_xlsx(data):
    """Read every sheet of an .xlsx file into lists of rows, with the standard library only."""
    m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    r_id = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    z = zipfile.ZipFile(io.BytesIO(data))
    names = set(z.namelist())
    shared = []
    if "xl/sharedStrings.xml" in names:
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(m + "si"):
            shared.append("".join(t.text or "" for t in si.iter(m + "t")))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    sheets = {}
    for sh in ET.fromstring(z.read("xl/workbook.xml")).iter(m + "sheet"):
        target = rels.get(sh.get(r_id), "").lstrip("/")
        path = target if target.startswith("xl/") else "xl/" + target
        if path not in names:
            continue
        rows = []
        for row in ET.fromstring(z.read(path)).iter(m + "row"):
            cells = {}
            for c in row.iter(m + "c"):
                col = 0
                for ch in re.match(r"[A-Z]+", c.get("r", "A")).group(0):
                    col = col * 26 + ord(ch) - 64
                t, v = c.get("t"), c.find(m + "v")
                if t == "s" and v is not None:
                    val = shared[int(v.text)]
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(m + "t"))
                else:
                    val = v.text if v is not None else ""
                cells[col - 1] = val
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
        sheets[sh.get("name")] = rows
    return sheets


def file_rows(f):
    """Returns a list of (sheet name, rows) for an uploaded file (CSV or XLSX)."""
    if f.get("b64"):
        raw = base64.b64decode(f["b64"])
        if raw[:2] == b"PK":
            return list(read_xlsx(raw).items())
        text = raw.decode("utf-8-sig", errors="replace")
    else:
        text = f.get("text", "")
    return [("csv", list(csv.reader(io.StringIO(text.lstrip("﻿")))))]


def find_header(rows, must):
    for i, r in enumerate(rows):
        if must <= {norm_header(c) for c in r}:
            return i
    return None


def parse_tradebook(rows):
    """Rows of one Kite tradebook. Returns (equity_trades, skipped_other_segment)."""
    head_i = find_header(rows, {"symbol", "trade_id"})
    header = [norm_header(c) for c in rows[head_i]]
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise ValueError("Missing columns: " + ", ".join(missing))
    trades, skipped = [], 0
    for r in rows[head_i + 1:]:
        if not any(str(c).strip() for c in r):
            continue
        d = {header[i]: (str(r[i]).strip() if i < len(r) else "") for i in range(len(header))}
        seg = d.get("segment", "EQ").upper()
        typ = d.get("trade_type", "").lower()
        if (seg and seg not in ("EQ", "EQUITY")) or typ not in ("buy", "sell"):
            skipped += 1
            continue
        t = {f: d.get(f, "") for f in FIELDS}
        t.update(
            symbol=t["symbol"].upper(), isin=t["isin"].upper(), exchange=t["exchange"].upper(),
            trade_date=parse_date(t["trade_date"]), trade_type=typ,
            quantity="%g" % num(t["quantity"]), price="%g" % num(t["price"]),
        )
        t["trade_id"], t["order_id"] = norm_id(t["trade_id"]), norm_id(t["order_id"])
        if not t["trade_id"]:
            raise ValueError("A row has no trade ID, so repeats can't be found. Please download "
                             "the tradebook again from Kite.")
        t["order_id"] = t["order_id"] or t["trade_id"]
        trades.append(t)
    return trades, skipped


def parse_holdings(rows):
    """Rows of the Equity sheet of a Kite Console holdings file."""
    head_i = find_header(rows, {"symbol", "quantity_available"})
    header = [norm_header(c) for c in rows[head_i]]
    as_on = None
    for r in rows[:head_i]:
        m = re.search(r"as on (\d{4}-\d{2}-\d{2})", " ".join(str(c) for c in r))
        if m:
            as_on = m.group(1)
    items = {}
    for r in rows[head_i + 1:]:
        d = {header[i]: r[i] for i in range(min(len(header), len(r)))}
        sym = str(d.get("symbol") or "").strip().upper()
        if not sym:
            continue
        qty = sum(num(d.get(k)) for k in ("quantity_available", "quantity_discrepant",
                                           "quantity_pledged_(margin)", "quantity_pledged_(loan)"))
        isin = str(d.get("isin") or "").strip().upper()
        items[isin or sym] = {
            "symbol": SERIES_SUFFIX.sub("", sym), "isin": isin, "qty": qty,
            "avg": num(d.get("average_price")), "prevClose": num(d.get("previous_closing_price")),
            "sector": str(d.get("sector") or "").strip(),
        }
    return {"date": as_on or date.today().isoformat(), "items": items}


def file_client(f, sheets):
    """The Zerodha client ID a file belongs to, if it says: Kite's .xlsx files have a
    "Client ID" row, and its downloads are named like tradebook-AB1234-EQ.csv."""
    for _, rows in sheets:
        for r in rows[:15]:
            cells = [str(c).strip() for c in r if str(c).strip()]
            if len(cells) >= 2 and cells[0].lower() == "client id":
                return cells[1].upper()
    m = re.match(r"(?:tradebook|holdings)-([A-Za-z]{2,4}[0-9]{3,7})(?:[-_.]|$)", f.get("name") or "", re.I)
    return m.group(1).upper() if m else None


def classify(f, account):
    """Read one uploaded file. Returns ('trades', trades, skipped) or ('holdings', snapshot)."""
    sheets = file_rows(f)
    client = file_client(f, sheets)
    if client and client != account:
        raise ValueError("This file is from account %s, not %s. Pick %s in the account list "
                         "first, or add it as a new account." % (client, account, client))
    # A holdings .xlsx has Equity, Mutual Funds and Combined sheets: only Equity is used
    sheets = [s for s in sheets if s[0] in ("csv", "Equity")] or sheets
    for name, rows in sheets:
        if find_header(rows, {"symbol", "quantity_available"}) is not None:
            return ("holdings", parse_holdings(rows))
        if find_header(rows, {"symbol", "trade_id"}) is not None:
            trades, skipped = parse_tradebook(rows)
            return ("trades", trades, skipped)
    raise ValueError("Not a Kite tradebook or holdings file. Use the CSV from Console → Reports → "
                     "Tradebook, or the file from Console → Portfolio → Holdings.")


# ---------- saved data ----------

def trade_key(t):
    """What makes a trade one of a kind. The same trade in two files (overlapping dates,
    the same file twice, CSV and Excel) gets the same key, so it is saved once.
    An exchange never gives two orders the same order ID, and a trade ID is one fill of
    that order. The name and the date are left out on purpose: a stock can be renamed,
    and Excel can rewrite a date."""
    tid, oid = norm_id(t["trade_id"]), norm_id(t["order_id"])
    if oid and oid != tid:
        return (t["exchange"].upper(), oid, tid)
    return (t["exchange"].upper(), oid or tid, tid, t["trade_date"], t.get("isin") or t["symbol"])


def load_trades(acc):
    if not (acc / TRADES).exists():
        return []
    with (acc / TRADES).open(newline="") as f:
        return list(csv.DictReader(f))


def save_trades(acc, trades):
    trades.sort(key=lambda t: (t["trade_date"], t["order_execution_time"], t["symbol"]))
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=FIELDS, lineterminator="\n")
    w.writeheader()
    w.writerows({k: t.get(k, "") for k in FIELDS} for t in trades)
    write_atomic(acc / TRADES, out.getvalue())


def sync(acc, files, commit):
    if not commit:
        return _sync(acc, files, False)
    with lock:  # one commit at a time, from reading saved trades to writing them
        return _sync(acc, files, True)


def _sync(acc, files, commit):
    saved = load_trades(acc)
    keys = {trade_key(t) for t in saved}
    report = {"files": [], "new": 0, "already": 0, "repeated": 0, "skipped": 0, "symbols": [],
              "from": None, "to": None, "holdings": None}
    new, snapshot, batch = [], None, set()
    for f in files:
        try:
            got = classify(f, acc.name)
        except Exception as e:  # noqa: BLE001 - shown to the user
            report["files"].append({"name": f.get("name"), "error": str(e)})
            continue
        if got[0] == "holdings":
            snap = got[1]
            if snapshot is None or snap["date"] >= snapshot["date"]:
                snapshot = snap
            report["files"].append({"name": f.get("name"), "kind": "holdings",
                                    "rows": len(snap["items"]), "date": snap["date"]})
            continue
        trades, skipped = got[1], got[2]
        report["files"].append({"name": f.get("name"), "kind": "trades", "rows": len(trades)})
        report["skipped"] += skipped
        for t in trades:
            k = trade_key(t)
            if k in keys:
                report["already"] += 1
                continue
            if k in batch:  # in two of the files dropped now (overlapping dates, same file twice)
                report["repeated"] += 1
                continue
            batch.add(k)
            new.append(t)
            report["from"] = min(report["from"] or t["trade_date"], t["trade_date"])
            report["to"] = max(report["to"] or t["trade_date"], t["trade_date"])
    report["new"] = len(new)
    report["symbols"] = sorted({t["symbol"] for t in new})
    if snapshot:
        old = read_json(acc / HOLDINGS, {})
        report["holdings"] = {"date": snapshot["date"], "count": len(snapshot["items"]),
                              "older": bool(old.get("date") and old["date"] > snapshot["date"])}
    if commit and (new or snapshot):
        if new:
            save_trades(acc, saved + new)
        if snapshot and not report["holdings"]["older"]:
            write_atomic(acc / HOLDINGS, json.dumps(snapshot, indent=1))
        meta = read_json(acc / META, {})
        meta["lastSynced"] = date.today().isoformat()
        write_atomic(acc / META, json.dumps(meta, indent=2))
    return report


# ---------- prices (Yahoo Finance, cached once a day) ----------

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def fetch_yahoo(ticker, start):
    p1 = int(datetime.combine(start, datetime.min.time()).timestamp())
    p2 = int(datetime.now().timestamp()) + 86400
    res = http_json("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(ticker)
                    + "?period1=%d&period2=%d&interval=1d&events=split" % (p1, p2))["chart"]["result"][0]
    meta = res.get("meta", {})
    off = meta.get("gmtoffset", 19800)
    quote = (res.get("indicators", {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    volumes = quote.get("volume") or [None] * len(closes)
    prices, prev = {}, None
    for ts, c, v in zip(res.get("timestamp") or [], closes, volumes):
        if c is None:
            continue
        if v == 0 and prev is not None and round(c, 2) == prev:
            continue  # on market holidays Yahoo repeats the last close with no trading: skip it
        prices[utc_day(ts, off)] = prev = round(c, 2)
    if not prices:
        raise ValueError("no prices")
    splits = [{"date": utc_day(s["date"], off), "num": s["numerator"], "den": s["denominator"]}
              for s in (res.get("events", {}).get("splits") or {}).values()
              if s.get("numerator") and s.get("denominator")]
    return {
        "ticker": ticker,
        "name": meta.get("longName") or meta.get("shortName") or "",
        "type": meta.get("instrumentType", ""),
        "prices": sorted(prices.items()),
        "splits": sorted(splits, key=lambda s: s["date"]),
    }


def search_by_isin(isin):
    """Find the current Yahoo ticker of a share by its ISIN (works after a rename)."""
    quotes = http_json("https://query1.finance.yahoo.com/v1/finance/search?quotesCount=5&newsCount=0&q="
                       + urllib.parse.quote(isin)).get("quotes", [])
    found = [q["symbol"] for q in quotes if q.get("symbol", "").endswith((".NS", ".BO"))]
    found.sort(key=lambda s: not s.endswith(".NS"))
    out = []
    for s in found:  # a BSE hit may also trade on NSE under the same name
        out += [s.rsplit(".", 1)[0] + ".NS", s] if s.endswith(".BO") else [s]
    return out


def fill_old_names(data, path, old_symbols, start):
    """A renamed share starts a new Yahoo history on the day of the rename: add what the old names have."""
    first = data["prices"][0][0]
    if first <= (date.fromisoformat(start) + timedelta(days=10)).isoformat():
        return data
    have = {d for d, _ in data["prices"]}
    for old in old_symbols:
        for tk in (old + ".NS", old + ".BO"):
            try:
                older = fetch_yahoo(tk, date.fromisoformat(start))
            except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError):
                continue
            data["prices"] = sorted(data["prices"] + [p for p in older["prices"] if p[0] < first and p[0] not in have])
            have = {d for d, _ in data["prices"]}
            first = data["prices"][0][0]
            break
    write_atomic(path, json.dumps(data))
    return data


def get_prices(symbol, isin, first_date, ticker=None, old_symbols=()):
    path = PRICES / (re.sub(r"[^A-Za-z0-9_.&-]", "_", symbol) + ".json")
    today = date.today().isoformat()
    start = (date.fromisoformat(first_date) - timedelta(days=30)).isoformat()
    cached = read_json(path, None)
    if cached and cached.get("fetched") == today and cached.get("start", "9") <= start:
        return cached
    overrides = read_json(TICKERS, {})
    forced = ticker or overrides.get(symbol) or overrides.get(isin)
    offline = False  # True when Yahoo could not be reached at all (no internet, timeout)

    def attempt(tickers, tried):
        nonlocal offline
        for tk in tickers:
            if tk in tried:
                continue
            tried.add(tk)
            try:
                data = fetch_yahoo(tk, date.fromisoformat(start))
                data.update(fetched=today, start=start)
                write_atomic(path, json.dumps(data))
                return data
            except urllib.error.HTTPError:
                pass  # Yahoo answered: it doesn't know this name
            except (urllib.error.URLError, OSError):
                offline = True
            except (ValueError, KeyError, IndexError, TypeError):
                pass  # Yahoo answered with no usable prices
        return None

    tried = set()
    data = attempt([forced] if forced else [symbol + ".NS"], tried)
    if data is None and not forced and not offline:
        more = []
        if isin:
            try:
                more = search_by_isin(isin)  # finds the new name of a renamed stock
            except (urllib.error.URLError, OSError):
                offline = True
            except (ValueError, KeyError, TypeError):
                pass
        data = attempt(more + [symbol + ".BO"], tried)
    if data is not None:
        return fill_old_names(data, path, old_symbols, start)
    if cached and cached.get("prices"):  # keep the older prices if today's fetch failed
        cached["error"] = "Could not refresh prices today; showing prices up to %s." % cached["prices"][-1][0]
        return cached
    if offline:  # don't remember this: try again on the next page load
        return {"error": "Could not reach Yahoo Finance for prices. Check your internet connection.",
                "prices": [], "splits": [], "name": ""}
    data = {"error": "no prices", "prices": [], "splits": [], "name": "", "fetched": today, "start": start}
    write_atomic(path, json.dumps(data))  # Yahoo doesn't have it: don't ask again until tomorrow
    return data


# ---------- returns ----------

def xirr(flows):
    """Yearly return of dated cash flows [(YYYY-MM-DD, amount)]: money in is minus, money out is plus.
    The same idea as XIRR in Excel. None when it can't be worked out."""
    flows = [(date.fromisoformat(d), a) for d, a in flows if abs(a) > 0.005]
    if not flows or not any(a > 0 for _, a in flows) or not any(a < 0 for _, a in flows):
        return None
    d0 = min(d for d, _ in flows)
    ts = [((d - d0).days / 365.0, a) for d, a in flows]

    def npv(r):
        return sum(a / (1 + r) ** t for t, a in ts)

    lo, hi = -0.9999, 1.0
    while npv(hi) > 0 and hi < 1e6:  # make the range wide enough for big gains
        hi *= 4
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):  # halve the range until it is tiny (slow but never fails)
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if (f_mid > 0) == (f_lo > 0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
        if hi - lo < 1e-7:
            break
    return (lo + hi) / 2


def span_days(flows):
    ds = [d for d, a in flows if abs(a) > 0.005]
    return (date.fromisoformat(max(ds)) - date.fromisoformat(min(ds))).days if ds else 0


def fin_year(day):
    """Indian financial year (April to March) of a YYYY-MM-DD date, like '2025-26'."""
    y, m = int(day[:4]), int(day[5:7])
    y = y if m >= 4 else y - 1
    return "%d-%02d" % (y, (y + 1) % 100)


MIN_XIRR_DAYS = 90  # a yearly return from a few weeks of history is too jumpy to mean much


# ---------- portfolio ----------

def split_factor(splits, day):
    """How many of today's shares one share bought on `day` became."""
    f = 1.0
    for s in splits:
        if day < s["date"]:
            f *= s["num"] / s["den"]
    return f


def by_day(orders):
    """Orders in the order they are worked through: a day's buys before its sells."""
    return sorted(orders, key=lambda o: (o["date"], o["type"] == "SELL"))


def build_holding(key, isin, symbol, trades, px, snap_item, snap_date, outside_lots=(), cost_split=None):
    splits = px.get("splits", [])
    if trades:
        first = min(t["trade_date"] for t in trades)
        splits = [s for s in splits if s["date"] > first]  # older splits don't matter

    # One dot per order: an order filled in parts has several trades with the same order ID
    orders = {}
    for t in sorted(trades, key=lambda t: (t["trade_date"], t["order_execution_time"])):
        f = split_factor(splits, t["trade_date"])
        q, p = float(t["quantity"]) * f, float(t["price"]) / f
        o = orders.setdefault((t["order_id"], t["trade_type"]), {
            "id": "%s-%s" % (t["order_id"], t["trade_type"]), "orderId": t["order_id"],
            "symbol": t["symbol"], "date": t["trade_date"], "time": t["order_execution_time"][11:19],
            "type": t["trade_type"].upper(), "exchange": t["exchange"],
            "qty": 0.0, "value": 0.0, "fills": 0, "adjusted": f != 1.0})
        o["qty"] += q
        o["value"] += q * p
        o["fills"] += 1
    for i, x in enumerate(outside_lots):  # shares that came without a trade, with the date and price Console has
        orders["outside-%d" % i] = {"id": "outside-%d" % i, "orderId": "outside", "symbol": symbol, "date": x["date"], "time": "",
                                    "type": "BUY", "exchange": "", "qty": float(x["qty"]), "value": float(x["qty"]) * float(x["price"]),
                                    "fills": 1, "adjusted": False, "outside": x.get("kind", "outside"), "estimated": bool(x.get("estimated"))}
    orders = sorted(orders.values(), key=lambda o: (o["date"], o["time"]))
    for o in orders:
        o["price"] = o["value"] / o["qty"] if o["qty"] else 0.0

    # First in, first out (the same method Kite uses for the average price)
    lots, realised, missing, booked = [], 0.0, False, {}
    # Money in (buys, minus) and out (sells, plus) by date, for the yearly return
    flows = [(o["date"], o["value"] if o["type"] == "SELL" else -o["value"]) for o in orders]
    outside = 0.0  # cost of shares that came or went without a trade (IPO, demerger, moved in…)

    steps = []  # [date, shares held, money in them] after each change, to draw value over time

    def mark(day):
        steps.append([day, round(held(), 6), round(cost(), 2)])

    unmatched = [0.0]  # shares sold that no buy in the trades covers
    demerged = []  # the lots a demerger took cost from: [date, shares, price before]
    event = [bool(cost_split)]

    def run(o):
        nonlocal realised, missing
        if event[0] and o["date"] >= cost_split["date"]:  # a demerger moved part of the cost to the new shares
            event[0] = False
            demerged.extend([l[2], l[0], l[1]] for l in lots)
            for l in lots:
                l[1] *= cost_split["keep"]
        if o["type"] == "BUY":
            lots.append([o["qty"], o["price"], o["date"]])
            mark(o["date"])
            return
        left, gain = o["qty"], 0.0
        # Kite first sets a sale against shares bought the same day, then the oldest shares
        for lot in sorted(lots, key=lambda l: l[2] != o["date"]):
            if left <= EPS:
                break
            take = min(left, lot[0])
            gain += (o["price"] - lot[1]) * take
            lot[0] -= take
            left -= take
        lots[:] = [l for l in lots if l[0] > EPS]
        realised += gain
        booked[fin_year(o["date"])] = booked.get(fin_year(o["date"]), 0.0) + gain
        if left > EPS:
            missing = True  # sold more than the trades show was bought
            unmatched[0] += left
        mark(o["date"])

    def held():
        return sum(lot[0] for lot in lots)

    def cost():
        return sum(lot[0] * lot[1] for lot in lots)

    recon = None
    if snap_date is not None:
        for o in by_day(orders):
            if o["date"] < snap_date:  # the holdings file doesn't include that day's trades yet
                run(o)
        trade_qty, trade_avg = held(), (cost() / held() if held() > EPS else 0.0)
        cost_before = cost()
        f = split_factor(splits, snap_date)  # a split after the holdings file date
        k_qty = snap_item["qty"] * f if snap_item else 0.0
        k_avg = snap_item["avg"] / f if snap_item else 0.0
        diff = k_qty - trade_qty
        if diff > EPS:
            lots.append([diff, k_avg, snap_date])
        elif diff < -EPS:
            drop = -diff
            if drop < 1 and k_qty < EPS and orders:  # a share left over after a split, all sold: Console books its cost as a loss
                day = max(o["date"] for o in orders if o["date"] < snap_date)
                lost = sum(min(drop, l[0]) * l[1] for l in lots[:1])
                realised -= lost
                booked[fin_year(day)] = booked.get(fin_year(day), 0.0) - lost
            while drop > EPS and lots:  # shares that left without a sell (demerger, transfer out…)
                take = min(drop, lots[0][0])
                lots[0][0] -= take
                drop -= take
                if lots[0][0] <= EPS:
                    lots.pop(0)
        cost_changed = False
        if k_qty > EPS and cost() > EPS and k_avg > 0:
            scale = k_qty * k_avg / cost()
            cost_changed = abs(scale - 1) > 0.002 and abs(diff) <= EPS
            for lot in lots:
                lot[1] *= scale
        if abs(diff) > EPS or cost_changed:
            recon = {"date": snap_date, "kiteQty": k_qty, "tradeQty": trade_qty,
                     "kiteAvg": k_avg, "tradeAvg": trade_avg, "costChanged": cost_changed}
        missing = False  # the holdings file settles the count
        outside = cost() - cost_before
        mark(snap_date)
        if abs(outside) > 0.005:  # counted as if put in (or taken out) on the holdings file date
            flows.append((snap_date, -outside))
        for o in by_day(orders):
            if o["date"] >= snap_date:
                run(o)
    else:
        for o in by_day(orders):
            run(o)
        # A split or bonus can leave part of a share; Kite pays that part in cash
        frac = held() - int(held() + EPS)
        if splits and frac > EPS and lots:
            lots[-1][0] -= frac
            if lots[-1][0] <= EPS:
                lots.pop()
            mark(orders[-1]["date"])

    qty = held() if held() > EPS else 0.0
    invested = cost() if qty else 0.0
    prices = px.get("prices", [])
    last_date, price_from = None, None
    if prices:
        last, prev, last_date, price_from = prices[-1][1], (prices[-2][1] if len(prices) > 1 else prices[-1][1]), prices[-1][0], "yahoo"
    elif snap_item and snap_item.get("prevClose"):
        last = prev = snap_item["prevClose"]
        last_date, price_from = snap_date, "kite"
    else:
        last = prev = None
    current = qty * last if last is not None else invested
    end = [(date.today().isoformat(), current)] if qty else []  # as if sold today
    days = span_days(flows + end)
    rate = xirr(flows + end) if days >= MIN_XIRR_DAYS else None
    name = px.get("name") or symbol
    sector = (snap_item or {}).get("sector", "")
    is_etf = (px.get("type") == "ETF" or sector == "ETF" or "ETF" in name.upper()
              or "BEES" in symbol or symbol.endswith("ETF") or isin.startswith("INF"))
    kind = "Gold bond" if symbol.startswith("SGB") else ("ETF" if is_etf else "Stock")
    for o in orders:
        o["qty"] = round(o["qty"], 4)
        del o["value"]
    return {
        "key": key, "symbol": symbol, "isin": isin, "name": name, "kind": kind,
        "sector": sector, "qty": round(qty, 4), "avg": invested / qty if qty else 0.0,
        "invested": invested, "current": current, "pnl": current - invested,
        "pnlPct": (current - invested) / invested if invested else 0.0, "realised": realised,
        "last": last, "lastDate": last_date, "priceFrom": price_from,
        "dayChange": (last - prev) / prev if last is not None and prev else 0.0,
        "xirr": rate, "xirrDays": days, "outsideCost": outside, "booked": booked, "flows": flows,
        "steps": steps, "lots": [[round(q, 6), round(p, 4), d] for q, p, d in lots] if qty else [],
        "missingBuys": missing, "unmatchedQty": round(unmatched[0], 6), "demerged": demerged,
        "plugQty": round(max(recon["kiteQty"] - recon["tradeQty"], 0.0), 6) if recon else 0.0,
        "recon": recon, "priceError": px.get("error"), "splits": splits,
        "symbols": sorted({o["symbol"] for o in orders}),
        "orders": orders, "prices": prices,
    }


def relink_isins(groups, snap_items):
    """A split or face value change gives a share a new ISIN. Trades stay under the old one and the
    holdings file shows the new one: move the trades to the new ISIN, so one share is not two rows."""
    def newest(g):
        return max(g, key=lambda t: (t["trade_date"], t["order_execution_time"]))["symbol"]

    lone_trades = {k: newest(g) for k, g in groups.items() if k not in snap_items}
    lone_snaps = {k: v["symbol"] for k, v in snap_items.items() if k not in groups}
    pairs = sorted(((difflib.SequenceMatcher(None, ts, ss).ratio(), tk, sk)
                    for tk, ts in lone_trades.items() for sk, ss in lone_snaps.items()
                    if len(tk) == 12 and tk[:9] == sk[:9] or ts == ss), reverse=True)  # same fund / company
    done_t, done_s = set(), set()
    for ratio, tk, sk in pairs:
        if tk in done_t or sk in done_s or ratio < 0.6:
            continue
        done_t.add(tk)
        done_s.add(sk)
        for t in groups.pop(tk):
            t["isin"] = sk
            groups.setdefault(sk, []).append(t)


def estimate_outside(built, outside, pxs, snap_date):
    """Dated lots for held shares that have no trades and no date from Console.
    A demerger child is dated on the buys of its parent: the parent's average price fell by the child's cost."""
    orphans = {k: h for k, h in built.items() if h["qty"] > 0 and not h["orders"] and k not in outside}
    if not orphans:
        return {}
    out, left = {}, dict(orphans)
    parents = [h for h in built.values() if h["recon"] and h["recon"]["costChanged"] and h["lots"]]
    for p in parents:
        drop = (p["recon"]["tradeAvg"] - p["recon"]["kiteAvg"]) * p["recon"]["kiteQty"]
        if drop <= 0:
            continue
        cands = list(left.items())
        for n in range(len(cands), 0, -1):
            hit = next((c for c in itertools.combinations(cands, n)
                        if abs(sum(h["invested"] for _, h in c) - drop) <= max(1.0, 0.02 * drop)), None)
            if hit:
                for k, h in hit:
                    total = sum(l[0] for l in p["lots"])
                    out[k] = [{"date": l[2], "qty": h["qty"] * l[0] / total, "price": h["avg"], "kind": "demerger", "estimated": True,
                               "from": p["symbol"]} for l in p["lots"]]
                    left.pop(k)
                break
    for k, h in left.items():  # no parent found: the first day we have a price, else the holdings file day
        first = pxs[k]["prices"][0][0] if pxs.get(k, {}).get("prices") else snap_date
        kind = "gold bond" if h["symbol"].startswith("SGB") else "moved in"
        out[k] = [{"date": first, "qty": h["qty"], "price": h["avg"], "kind": kind, "estimated": True}]
    return out


def portfolio(acc, extra=None):
    trades = load_trades(acc)
    snap = read_json(acc / HOLDINGS, None)
    snap_items = snap["items"] if snap else {}
    groups = {}
    for t in trades:
        groups.setdefault(t.get("isin") or t["symbol"], []).append(t)
    relink_isins(groups, snap_items)
    keys = set(groups) | set(snap_items)

    def symbol_of(k):  # the newest name: from the holdings file, else the latest trade
        if k in snap_items:
            return snap_items[k]["symbol"]
        return max(groups[k], key=lambda t: (t["trade_date"], t["order_execution_time"]))["symbol"]

    def old_names(k):
        return sorted({t["symbol"] for t in groups.get(k, [])} - {symbol_of(k)})

    def isin_of(k):
        if k in groups and groups[k][0].get("isin"):
            return groups[k][0]["isin"]
        return snap_items.get(k, {}).get("isin", "")

    def first_date(k):
        if k in groups:
            return min(t["trade_date"] for t in groups[k])
        return (date.fromisoformat(snap["date"]) - timedelta(days=365)).isoformat()

    outside = read_json(acc / OUTSIDE, {})
    splits_file = read_json(acc / COST_SPLITS, {})
    if extra:  # trial values from --pnl, not saved
        outside.update(extra.get("outside", {}))
        splits_file.update(extra.get("splits", {}))

    def price_start(k):  # the oldest day we need prices for: a trade, or shares that came without one
        return min([first_date(k)] + [x["date"] for x in outside.get(k, [])])

    PRICES.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=8) as ex:
        pxs = dict(zip(keys, ex.map(lambda k: get_prices(symbol_of(k), isin_of(k), price_start(k), old_symbols=old_names(k)), keys)))
    snap_date = snap["date"] if snap else None

    def build(k):
        return build_holding(k, isin_of(k), symbol_of(k), groups.get(k, []), pxs[k], snap_items.get(k), snap_date,
                             outside.get(k, []), splits_file.get(k))

    built = {}
    for k in sorted(keys, key=lambda k: k not in splits_file):  # a demerged share first: its new shares get its cost
        built[k] = build(k)
        sp = splits_file.get(k)
        if sp and sp.get("child") in keys:
            outside[sp["child"]] = [{"date": d, "qty": q * sp.get("ratio", 1), "price": p * (1 - sp["keep"]) / sp.get("ratio", 1),
                                     "kind": "demerger"} for d, q, p in built[k]["demerged"]]
    # Shares Kite holds that no trade explains (a demerger, shares moved in, a gold bond) get a dated lot, so they show on the chart
    estimates = estimate_outside(built, outside, pxs, snap_date)
    if estimates:
        outside.update(estimates)
        for k in estimates:
            pxs[k] = get_prices(symbol_of(k), isin_of(k), price_start(k), old_symbols=old_names(k))
            built[k] = build(k)
    holdings = list(built.values())
    holdings.sort(key=lambda h: (-h["current"], h["symbol"]))
    insights = make_insights(holdings, min((first_date(k) for k in keys), default=None))
    for h in holdings:
        h["autoCategory"] = asset_class(h)  # used until you put it in a category yourself
    ver = read_json(acc / VERIFIED, {}).get("holdings", {})
    for h in holdings:
        h["verified"] = ver.get(h["key"]) or ver.get(h["symbol"])
    meta = read_json(acc / META, {})
    return {
        "account": account_info(acc),
        "holdings": holdings,
        "insights": insights,
        "categories": read_json(acc / CATEGORIES, None),
        "tradeCount": len(trades),
        "lastSynced": meta.get("lastSynced"),
        "lastTradeDate": max((t["trade_date"] for t in trades), default=None),
        "holdingsDate": snap["date"] if snap else None,
    }


def asset_class(h):
    """A plain group for a holding: what kind of thing the money is in."""
    text = (h["symbol"] + " " + h["name"]).upper()
    if h["kind"] == "Stock":
        return "Stocks"
    if h["kind"] == "Gold bond" or "GOLD" in text:
        return "Gold"
    if "SILV" in text:
        return "Silver"
    if "LIQUID" in text or "MONEY MARKET" in text or "OVERNIGHT" in text:
        return "Liquid"
    return "Other ETFs"


def nice_sector(s):
    """'FINANCIAL SERVICES' -> 'Financial Services', but 'FMCG' and 'IT' stay as they are."""
    if not s:
        return "Not known"
    return " ".join(w if w in ("FMCG", "IT", "PSU", "NBFC", "&") else w.capitalize() for w in s.split())


def split(items):
    """[(name, value)] -> [{name, value, share}] largest first, names merged."""
    total, out = sum(v for _, v in items), {}
    for n, v in items:
        out[n] = out.get(n, 0.0) + v
    return [{"name": n, "value": v, "share": v / total if total else 0.0}
            for n, v in sorted(out.items(), key=lambda x: -x[1])]


def bench_close(closes, day):
    """Nifty close on that day, or the last trading day before it."""
    i = bisect_right(closes, (day, float("inf"))) - 1
    return closes[max(i, 0)][1] if closes else None


def make_insights(holdings, first):
    held = [h for h in holdings if h["qty"] > 0]
    today = date.today().isoformat()
    paid = [f for h in holdings for f in h["flows"]]  # every buy, sell and outside share
    flows = paid + [(today, sum(h["current"] for h in held))]  # plus everything as if sold today
    days = span_days(flows)
    booked = {}
    for h in holdings:
        for fy, v in h["booked"].items():
            booked[fy] = booked.get(fy, 0.0) + v

    # Nifty 50: the same money on the same days, put in (or taken out of) the index instead
    nifty = {"xirr": None, "value": None, "error": None}
    if first and flows:
        px = get_prices("NIFTY50", "", first, ticker="^NSEI")
        closes = [tuple(p) for p in px.get("prices", [])]
        if closes:
            units = 0.0
            for d, a in paid:
                units -= a / bench_close(closes, d)  # buy index units with money in, sell with money out
            value = units * closes[-1][1]
            nifty["value"] = value
            nifty["xirr"] = xirr(paid + [(today, value)]) if days >= MIN_XIRR_DAYS else None
        else:
            nifty["error"] = px.get("error") or "no prices"
    return {
        "xirr": xirr(flows) if days >= MIN_XIRR_DAYS else None,
        "xirrDays": days,
        "nifty": nifty,
        "booked": sum(booked.values()),
        "bookedByYear": [{"year": fy, "value": v} for fy, v in sorted(booked.items())],
        "sectors": split([(nice_sector(h["sector"]), h["current"])
                          for h in held if h["kind"] == "Stock"]),
        "outside": sum(1 for h in holdings if abs(h["outsideCost"]) > 0.005),
    }


def save_categories(acc, body):
    """Save your categories: {"names": [...], "assign": {holding key: name}}."""
    names = body.get("names")
    assign = body.get("assign")
    if not isinstance(names, list) or not isinstance(assign, dict):
        raise ValueError("Send names (a list) and assign (holding -> category name).")
    clean = []
    for n in names:
        n = str(n).strip()[:40]
        if n and n not in clean:
            clean.append(n)
    if len(clean) > 50:
        raise ValueError("Up to 50 categories.")
    assign = {str(k)[:40]: str(v) for k, v in assign.items() if str(v) in clean}
    with lock:
        write_atomic(acc / CATEGORIES, json.dumps({"names": clean, "assign": assign}, indent=1))
    return {"names": clean, "assign": assign}


# ---------- accounts (one folder each) ----------

def account_info(acc):
    info = read_json(acc / ACCOUNT, {})
    return {"id": acc.name, "name": str(info.get("name") or acc.name)}


def list_accounts():
    if not ACCOUNTS.is_dir():
        return []
    return [account_info(d) for d in sorted(ACCOUNTS.iterdir()) if d.is_dir() and CLIENT_ID.match(d.name)]


def account_dir(aid):
    """The folder of an account. With no account given, the first one."""
    if not aid:
        accounts = list_accounts()
        if not accounts:
            raise LookupError("No account yet. Add one on the Sync page.")
        aid = accounts[0]["id"]
    aid = str(aid).upper()
    acc = ACCOUNTS / aid
    if not CLIENT_ID.match(aid) or not acc.is_dir():
        raise LookupError("No account %s. It may have been deleted." % aid)
    return acc


def add_account(body):
    """Add an account, or with "rename": true change the holder name of one."""
    aid = str(body.get("id") or "").strip().upper()
    name = " ".join(str(body.get("name") or "").split())[:60]
    if body.get("rename"):
        acc = account_dir(aid)
        if not name:
            raise ValueError("Type the account holder's name.")
        with lock:
            write_atomic(acc / ACCOUNT, json.dumps({"id": acc.name, "name": name}, indent=2))
        return {"accounts": list_accounts(), "added": acc.name}
    if not CLIENT_ID.match(aid):
        raise ValueError("Client ID is letters and numbers only, like AB1234. Find it at the top "
                         "right of Kite.")
    if not name:
        raise ValueError("Type the account holder's name.")
    with lock:
        acc = ACCOUNTS / aid
        if acc.is_dir():
            raise ValueError("Account %s is already added." % aid)
        acc.mkdir(parents=True)
        write_atomic(acc / ACCOUNT, json.dumps({"id": aid, "name": name}, indent=2))
    return {"accounts": list_accounts(), "added": aid}


def move_old_data():
    """Before accounts, the data was right inside data/. Move it into an account folder once.
    The client ID comes from a Kite .xlsx file saved in data/imports, if there is one."""
    old = [n for n in (TRADES, HOLDINGS, META, CATEGORIES, "imports") if (DATA / n).exists()]
    if not old:
        return
    aid = None
    for x in sorted((DATA / "imports").glob("*.xlsx")) if (DATA / "imports").is_dir() else []:
        try:
            sheets = list(read_xlsx(x.read_bytes()).items())
        except Exception:  # noqa: BLE001 - only a hint
            continue
        aid = file_client({"name": x.name}, sheets)
        if aid:
            break
    aid = aid if aid and CLIENT_ID.match(aid) else "ACCOUNT1"
    acc = ACCOUNTS / aid
    acc.mkdir(parents=True, exist_ok=True)
    for n in old:
        if not (acc / n).exists():
            (DATA / n).replace(acc / n)
    if not (acc / ACCOUNT).exists():
        write_atomic(acc / ACCOUNT, json.dumps({"id": aid, "name": aid}, indent=2))
    print("Moved your saved data into " + str(acc))


# ---------- web server ----------

TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
         ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json"}
ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        # Only answer pages opened as localhost, so other websites can't read or change your data
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        # Also your own Tailscale address (…ts.net), so your phone can open it through `tailscale serve`
        return host in ALLOWED_HOSTS or host.endswith(".ts.net")

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, b"Forbidden", "text/plain")
        url = urllib.parse.urlparse(self.path)
        path = url.path
        if path == "/api/accounts":
            return self.send(200, {"accounts": list_accounts()})
        if path == "/api/portfolio":
            try:
                aid = urllib.parse.parse_qs(url.query).get("account", [""])[0]
                return self.send(200, portfolio(account_dir(aid)))
            except LookupError as e:
                return self.send(404, {"error": str(e), "noAccount": True})
            except Exception as e:  # noqa: BLE001
                return self.send(500, {"error": str(e)})
        file = (WEB / (urllib.parse.unquote(path).lstrip("/") or "index.html")).resolve()
        if WEB not in file.parents or not file.is_file():
            return self.send(404, b"Not found", "text/plain")
        self.send(200, file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"))

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        path = url.path
        if not self.host_ok() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send(403, {"error": "Forbidden"})
        if path not in ("/api/sync/preview", "/api/sync/commit", "/api/categories", "/api/accounts"):
            return self.send(404, {"error": "Not found"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 50 * 1024 * 1024:
                return self.send(413, {"error": "Files too big (over 50 MB)"})
            body = json.loads(self.rfile.read(size) or b"{}")
            if path == "/api/accounts":
                return self.send(200, add_account(body))
            acc = account_dir(urllib.parse.parse_qs(url.query).get("account", [""])[0])
            if path == "/api/categories":
                return self.send(200, save_categories(acc, body))
            return self.send(200, sync(acc, body.get("files", []), commit=path.endswith("commit")))
        except Exception as e:  # noqa: BLE001
            return self.send(400, {"error": str(e)})


# ---------- check the numbers against Zerodha Console: python3 app.py --verify snapshot.json ----------

def day_lots(lots):
    """[(date, shares, price)] with the buys of one day joined, so one order in parts equals one lot."""
    by = {}
    for lot in lots:
        d, q, p = lot["date"], float(lot["qty"]), float(lot["price"])
        a = by.setdefault(d, [0.0, 0.0])
        a[0] += q
        a[1] += q * p
    return sorted((d, q, c / q if q else 0.0) for d, (q, c) in by.items())


def check_holding(h, c):
    """What differs between the app's holding h and Console's c (a list of plain sentences)."""
    diffs = []
    mine_qty = h["qty"]
    if abs(mine_qty - float(c["qty"])) > 1e-4:
        diffs.append("quantity: app %s, Console %s" % (mine_qty, c["qty"]))
    if c.get("avg") is not None and abs(h["avg"] - float(c["avg"])) > 0.01:
        diffs.append("average price: app %.2f, Console %.2f" % (h["avg"], float(c["avg"])))
    if c.get("invested") is not None and abs(h["invested"] - float(c["invested"])) > 1:
        diffs.append("invested: app %.2f, Console %.2f" % (h["invested"], float(c["invested"])))
    if c.get("lots"):
        mine = day_lots({"date": d, "qty": q, "price": p} for q, p, d in h.get("lots", []))
        theirs = day_lots(c["lots"])
        for d, q, p in mine:
            m = next((t for t in theirs if t[0] == d), None)
            if m is None:
                diffs.append("buy on %s (%s @ %.2f) is in the app but not in Console" % (d, q, p))
            elif abs(m[1] - q) > 1e-4 or abs(m[2] - p) > 0.01:
                diffs.append("buy on %s: app %s @ %.2f, Console %s @ %.2f" % (d, q, p, m[1], m[2]))
        for d, q, p in theirs:
            if not any(m[0] == d for m in mine):
                diffs.append("buy on %s (%s @ %.2f) is in Console but not in the app" % (d, q, p))
    return diffs


def notes_to_lots(note):
    """Console's non-trade entries 'yymmdd:qty:price:type' -> lots. A bonus is left out: the split logic already adds it."""
    out = []
    for part in (note or "").split(","):
        bits = part.split(":")
        if len(bits) != 4 or bits[3] not in ("discrepant", "demerger"):
            continue
        d = bits[0]
        out.append({"date": "20%s-%s-%s" % (d[:2], d[2:4], d[4:6]), "qty": float(bits[1]), "price": float(bits[2]), "kind": bits[3]})
    return out


def compare_all(acc, snap, day):
    data = portfolio(acc)
    mine = [h for h in data["holdings"] if h["qty"] > 0]
    by_isin = {h["isin"]: h for h in mine if h["isin"]}
    by_symbol = {s: h for h in mine for s in h["symbols"] + [h["symbol"]]}
    out, only_console, seen, pairs = {}, [], set(), {}
    for c in snap.get("holdings", []):
        h = by_isin.get(c.get("isin")) or by_symbol.get(c.get("symbol"))
        if h is None:
            only_console.append(c.get("symbol") or c.get("isin"))
            continue
        seen.add(h["key"])
        pairs[h["key"]] = (h, c)
        diffs = check_holding(h, c)
        out[h["key"]] = {"symbol": h["symbol"], "date": day, "status": "mismatch" if diffs else "ok", "diffs": diffs}
    for h in mine:
        if h["key"] not in seen:
            out[h["key"]] = {"symbol": h["symbol"], "date": day, "status": "mismatch",
                             "diffs": ["in the app (%s shares) but not in Console" % h["qty"]]}
    return out, only_console, pairs


def verify(snapshot_path):
    snap = json.loads(Path(snapshot_path).read_text())
    acc = account_dir(snap.get("account"))
    day = snap.get("date") or date.today().isoformat()
    outside = {k: [x for x in v if x.get("kind") != "console-dated"] for k, v in read_json(acc / OUTSIDE, {}).items()}
    outside = {k: v for k, v in outside.items() if v}
    for c in snap.get("holdings", []):  # Console's own record of shares that came without a trade
        if c.get("isin") and c.get("console_note"):
            lots = notes_to_lots(c["console_note"])
            if lots:
                outside[c["isin"]] = lots
    write_atomic(acc / OUTSIDE, json.dumps(outside, indent=1))
    out, only_console, pairs = compare_all(acc, snap, day)
    # Shares the app can only place on the holdings-file day, while Console dates them (a renamed or demerged share)
    fixed = False
    for k, v in out.items():
        if v["status"] == "ok" or k not in pairs or k in outside:
            continue
        h, c = pairs[k]
        mine = {d for _, _, d in h["lots"]}
        extra = [l for l in day_lots(c.get("lots") or []) if l[0] not in mine]
        stray = [l for l in h["lots"] if l[2] == (data_date := read_json(acc / HOLDINGS, {}).get("date"))]
        if extra and stray and abs(sum(l[1] for l in extra) - sum(l[0] for l in stray)) < 1e-4:
            outside[k] = [{"date": d, "qty": q, "price": p, "kind": "console-dated"} for d, q, p in extra]
            fixed = True
    if fixed:
        write_atomic(acc / OUTSIDE, json.dumps(outside, indent=1))
        out, only_console, pairs = compare_all(acc, snap, day)
    write_atomic(acc / VERIFIED, json.dumps({"date": day, "holdings": out, "onlyInConsole": only_console}, indent=1))
    bad = {k: v for k, v in out.items() if v["status"] != "ok"}
    print("Account %s, checked on %s: %d holdings matched, %d with a difference." % (acc.name, day, len(out) - len(bad), len(bad)))
    for v in sorted(bad.values(), key=lambda v: v["symbol"]):
        print("  " + v["symbol"])
        for d in v["diffs"]:
            print("    - " + d)
    if only_console:
        print("In Console but not in the app: " + ", ".join(only_console))
    print("Saved to " + str(acc / VERIFIED))


# ---------- check the profit booked on sales against Console's P&L report: python3 app.py --pnl file --account ID ----------

def read_pnl(path):
    """Lines 'isin|symbol|FY24-25|FY25-26|FY26-27' -> {isin: {"symbol", "fy": {"2025-26": profit}}}."""
    years = ["2024-25", "2025-26", "2026-27"]
    out = {}
    for line in Path(path).read_text().splitlines():
        bits = line.strip().split("|")
        if len(bits) < 5 or not bits[0].startswith("IN"):
            continue
        out[bits[0]] = {"symbol": bits[1], "fy": {y: float(v) for y, v in zip(years, bits[2:5]) if v.strip()}}
    return out


def booked_by_isin(data, console):
    """{isin: {fy: profit}} from the app. A holding Console lists under another ISIN (a rename) is matched by its name."""
    by_symbol = {v["symbol"]: i for i, v in console.items()}
    out = {}
    for h in data["holdings"]:
        isin = h["isin"] if h["isin"] in console else next((by_symbol[s] for s in h["symbols"] + [h["symbol"]] if s in by_symbol), h["isin"])
        for fy, v in h["booked"].items():
            out.setdefault(isin, {})
            out[isin][fy] = out[isin].get(fy, 0.0) + v
    return out


def pnl_differences(data, console):
    app = booked_by_isin(data, console)
    diffs = []
    for isin in sorted(set(app) | set(console)):
        for fy in sorted(set(app.get(isin, {})) | set(console.get(isin, {}).get("fy", {}))):
            a, c = app.get(isin, {}).get(fy, 0.0), console.get(isin, {}).get("fy", {}).get(fy, 0.0)
            if fy != "2024-25" and abs(a - c) > 1.0:
                diffs.append((isin, console.get(isin, {}).get("symbol", ""), fy, a, c))
    return diffs


def pnl(path, account, totals):
    console = read_pnl(path)
    acc = account_dir(account)
    outside = {k: [x for x in v if x.get("kind") != "console-dated"] for k, v in read_json(acc / OUTSIDE, {}).items()}
    splits = read_json(acc / COST_SPLITS, {})
    first_day = min(t["trade_date"] for t in load_trades(acc))
    for round_no in range(2):
        data = portfolio(acc, {"outside": outside, "splits": splits})
        diffs = pnl_differences(data, console)
        if not diffs or round_no:
            break
        H = {h["isin"]: h for h in data["holdings"]}
        done = set()
        for isin, sym, fy, a, c in diffs:
            h = H.get(isin) or next((x for x in data["holdings"] if sym in x["symbols"] + [x["symbol"]]), None)
            if h is None or h["key"] in done:
                continue
            total_c = sum(console.get(isin, {}).get("fy", {}).values())
            q0 = max(h["unmatchedQty"], h["plugQty"])
            if q0 > 0 and not (h["qty"] == 0 and h["unmatchedQty"] > 0 and any(
                    d[0] != isin and d[1][:4] == sym[:4] for d in diffs)):
                # sold shares came from before the tradebook starts: work out their cost from Console's profit
                def booked_with(p):
                    d2 = portfolio(acc, {"outside": {**outside, h["key"]: [{"date": first_day, "qty": q0, "price": p, "kind": "discrepant"}]}, "splits": splits})
                    return sum(next(x for x in d2["holdings"] if x["key"] == h["key"])["booked"].values())
                r0, r1 = booked_with(0.0), booked_with(1.0)
                if r0 - r1 > 1e-9:
                    price = (r0 - total_c) / (r0 - r1)
                    outside[h["key"]] = [{"date": first_day, "qty": q0, "price": round(price, 4), "kind": "discrepant"}]
                    done.add(h["key"])
                continue
            sells = [o for o in h["orders"] if o["type"] == "SELL"]
            child = next((x for x in data["holdings"] if x["unmatchedQty"] > 0 and x["key"] != h["key"] and x["symbol"][:4] == h["symbol"][:4]), None)
            if sells and child and h["qty"] == 0:
                proceeds = sum(o["qty"] * o["price"] for o in sells)
                cost_full = proceeds - sum(h["booked"].values())
                if cost_full > 0:
                    splits[h["key"]] = {"date": min(o["date"] for o in sells), "keep": round((proceeds - total_c) / cost_full, 5),
                                        "child": child["key"], "ratio": 1}
                    done.add(h["key"])
        if not done:
            break
        write_atomic(acc / OUTSIDE, json.dumps(outside, indent=1))
        write_atomic(acc / COST_SPLITS, json.dumps(splits, indent=1))
    app = booked_by_isin(data, console)
    print("Profit booked on sales, account %s (app vs Console):" % acc.name)
    for fy in ("2024-25", "2025-26", "2026-27"):
        a = sum(v.get(fy, 0.0) for v in app.values())
        c = totals.get(fy, sum(v["fy"].get(fy, 0.0) for v in console.values()))
        print("  FY %s: app %.2f, Console %.2f, difference %.2f%s" % (fy, a, c, a - c, "" if fy in totals or fy != "2024-25" else "  (no per-share rows)"))
    diffs = pnl_differences(data, console)
    print("Differences left: %d" % len(diffs))
    for isin, sym, fy, a, c in diffs:
        print("  %s (%s) FY %s: app %.2f, Console %.2f" % (sym, isin, fy, a, c))


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    move_old_data()
    if "--pnl" in sys.argv:
        arg = lambda n: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else None
        totals = {k: float(v) for k, v in (t.split("=") for t in sys.argv if re.fullmatch(r"\d{4}-\d{2}=-?[\d.]+", t))}
        return pnl(arg("--pnl"), arg("--account"), totals)
    if "--verify" in sys.argv:
        return verify(sys.argv[sys.argv.index("--verify") + 1])
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = "http://localhost:%d" % PORT
    print("Portfolio running at " + url + "   (Ctrl+C to stop)")
    if "--no-open" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
