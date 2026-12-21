"""Bring a hand-kept bookkeeping workbook into Books, on this Mac only.

Reads an .xlsx (or one tab saved as .csv) in memory and never saves the file. Tabs are recognised by their
column names, not their names or contents:

- Inventory: Item, Quantity (or Qty), a "unit cost" column  -> in-person orders (a lot is an order), unless an
  order of yours already has that item, or the row's status says it was sold
- In-person sales: Date, a "buyer" column, a "total" column, optional "how ... paid"  -> in-person sales
- Sales by channel (eBay, Vinted, Mercari, TradePost or any tab named after where you sell): Item, a payout
  or net column, optional sale price, fees, date, status, order number  -> sales

Cash basis: a channel sale whose status says it hasn't paid out yet (pending, not shipped, processing) is left
out and counted as waiting. Rows already brought in are skipped, so the same file can be brought in again
after you add rows. The log gets counts only, never names, items or amounts.
"""
import hashlib
import logging
import re
from datetime import date, timedelta

from . import bank, books, sales
from .booktrain import BadFile, _find, read_file  # noqa: F401  (BadFile is raised to callers)

logger = logging.getLogger(__name__)

SCHEMA = "CREATE TABLE IF NOT EXISTS book_imported (key TEXT PRIMARY KEY, kind TEXT, ref INTEGER);"
WAITING = re.compile(r"pending|not shipped|processing|awaiting|in transit|not paid", re.I)
SKIP_ITEM = re.compile(r"^\s*(total|totals|subtotal|sum)\b", re.I)
CHANNELS = {"ebay": "eBay", "vinted": "Vinted", "mercari": "Mercari", "tradepost": "Tradepost", "trade post": "Tradepost",
            "stockx": "StockX", "goat": "GOAT", "whatnot": "Whatnot", "facebook": "Facebook Marketplace"}


def ensure(con):
    from .orderstore import Store
    Store(con)
    books.setup(con)
    sales.ensure(con)
    con.executescript(SCHEMA)
    return con


def money(v):
    return bank.parse_amount(str(v or "").replace(",", ""))


def day(v):
    s = str(v or "").strip()
    if re.fullmatch(r"\d{5}(\.\d+)?", s):  # an Excel date number
        n = float(s)
        if 20000 < n < 80000:
            return (date(1899, 12, 30) + timedelta(days=int(n))).isoformat()
    return bank.parse_date(s)


def _col(header, *names):
    """Index of the first column whose name contains one of `names` (after lowercasing), else None."""
    keys = [re.sub(r"[^a-z]+", " ", (h or "").lower()).strip() for h in header]
    for n in names:
        for i, k in enumerate(keys):
            if k == n or f" {n} " in f" {k} ":
                return i
    return None


def _cell(row, i):
    return row[i].strip() if i is not None and i < len(row) and row[i] is not None else ""


def channel_of(tab):
    t = (tab or "").lower()
    return next((name for key, name in CHANNELS.items() if key in t), None)


def kind_of(tab, header):
    if _col(header, "item") is not None and _col(header, "quantity", "qty") is not None \
            and _col(header, "unit cost") is not None:
        return "lots"
    if _col(header, "buyer") is not None and _col(header, "total", "sale total") is not None:
        return "in_person"
    if channel_of(tab) and _col(header, "item") is not None and _col(header, "payout", "net amount", "net") is not None:
        return "channel"
    return None


def _first_words(text, limit=40):
    """A buyer as typed: the name before any note in brackets or after a full stop."""
    return re.split(r"[(.;]", text or "", maxsplit=1)[0].strip()[:limit] or None


def _paid_with(text):
    t = (text or "").lower()
    return next((p for p in books.PAID_WITH if p.lower() in t and p != "Cash"), "Cash")


def plan(tabs):
    """What a workbook holds: {"lots": [...], "in_person": [...], "channel": [...], "waiting": n, "tabs": {...}}."""
    out = {"lots": [], "in_person": [], "channel": [], "waiting": 0, "tabs": {}}
    for tab, rows in tabs.items():
        hi = next((i for i, r in enumerate(rows[:5]) if kind_of(tab, r)), None)
        if hi is None:
            continue
        header, kind = rows[hi], kind_of(tab, rows[hi])
        found = 0
        if kind == "lots":
            ii, qi, ci = _col(header, "item"), _col(header, "quantity", "qty"), _col(header, "unit cost")
            di, sti = _col(header, "date", "bought"), _col(header, "status")
            for r in rows[hi + 1:]:
                item, qty, cost = _cell(r, ii), money(_cell(r, qi)), money(_cell(r, ci))
                if not item or SKIP_ITEM.match(item) or not qty or cost is None or re.search(r"\bsold\b", _cell(r, sti), re.I):
                    continue
                out["lots"].append({"item": item, "qty": int(qty), "unit_cost": cost, "bought": day(_cell(r, di)), "tab": tab})
                found += 1
        elif kind == "in_person":
            di, bi, ii = _col(header, "date"), _col(header, "buyer"), _col(header, "items sold", "items", "item")
            ti, pi = _col(header, "sale total", "total"), _col(header, "paid")
            for r in rows[hi + 1:]:
                amount, when = money(_cell(r, ti)), day(_cell(r, di))
                if amount is None or not when:
                    continue
                out["in_person"].append({"date": when, "buyer": _first_words(_cell(r, bi)), "item": _cell(r, ii)[:200] or None,
                                         "amount": amount, "paid_with": _paid_with(_cell(r, pi)), "tab": tab})
                found += 1
        else:
            platform = channel_of(tab)
            ii, pi = _col(header, "item"), _col(header, "payout", "net payout", "net amount", "net")
            si, fi = _col(header, "sale price", "sale total", "gross"), _col(header, "fees")
            di, sti = _col(header, "sold date", "date"), _col(header, "status")
            ti, oi = _col(header, "type"), _col(header, "order number", "order id", "order")
            for r in rows[hi + 1:]:
                item, payout = _cell(r, ii), money(_cell(r, pi))
                if not item or SKIP_ITEM.match(item) or payout is None:
                    continue
                if ti is not None and _cell(r, ti) and _cell(r, ti).lower() not in ("order", "sale"):
                    continue  # eBay's other rows (payouts, refunds, fees) aren't sales
                if WAITING.search(_cell(r, sti)) or not day(_cell(r, di)):
                    out["waiting"] += 1
                    continue
                price, fees = money(_cell(r, si)), money(_cell(r, fi))
                out["channel"].append({"platform": platform, "item": item[:200], "date": day(_cell(r, di)), "payout": payout,
                                       "sale_price": price if price is not None else payout,
                                       "fees": abs(fees) if fees is not None else None,
                                       "order_number": _cell(r, oi) or None, "tab": tab})
                found += 1
        out["tabs"][tab] = (kind, found)
    return out


def _key(kind, row):
    raw = "|".join(str(row.get(k)) for k in sorted(row) if k != "tab")
    return hashlib.sha256(f"{kind}|{raw}".encode()).hexdigest()


def _order_exists(con, item):
    """An order of yours that already holds this item (read from email or added by hand)."""
    from . import others
    others.ensure(con)
    words = sales._words(item)
    if len(words) < 2:
        return False
    return any(sales._item_cost(o, words)[0] >= .6 for o in con.execute(
        f"SELECT items, total FROM tracked_orders WHERE {others.MINE} AND COALESCE(shipping_status, '')"
        " NOT IN ('cancelled', 'returned', 'refunded', 'not_an_order', 'expense', 'sale')"))


def _have(con, key):
    return con.execute("SELECT 1 FROM book_imported WHERE key = ?", (key,)).fetchone() is not None


def _sale_exists(con, platform, when, money_in, order_number):
    if order_number and con.execute("SELECT 1 FROM sales WHERE order_number = ?", (order_number,)).fetchone():
        return True
    for s in con.execute("SELECT * FROM sales WHERE date = ? AND LOWER(platform) = LOWER(?)", (when, platform)):
        if abs(sales.money_in(dict(s)) - money_in) < 0.01:
            return True
    return False


def _in_person_exists(con, when, amount):
    return any(abs(sales.money_in(dict(s)) - amount) < 0.01
               for s in con.execute("SELECT * FROM sales WHERE date = ? AND source = 'in_person'", (when,)))


def bring_in(con, p, save=False):
    """Count (and with save=True add) what's new in a plan. Returns {"lots": n, "in_person": n, "channel": n, "already": n}."""
    ensure(con)
    got = {"lots": 0, "in_person": 0, "channel": 0, "already": 0}
    for kind in ("lots", "in_person", "channel"):
        for row in p[kind]:
            key = _key(kind, row)
            if _have(con, key) or (kind == "channel" and _sale_exists(con, row["platform"], row["date"], row["payout"], row["order_number"])) \
                    or (kind == "in_person" and _in_person_exists(con, row["date"], row["amount"])) \
                    or (kind == "lots" and _order_exists(con, row["item"])):
                got["already"] += 1
                continue
            got[kind] += 1
            if not save:
                continue
            if kind == "lots":
                ref = books.add_lot(con, row["item"], row["qty"], row["unit_cost"], row["bought"])
            elif kind == "in_person":
                ref = sales.add(con, {"platform": row["paid_with"], "item": row["item"], "sale_price": row["amount"], "fees": 0,
                                      "payout": row["amount"], "date": row["date"]}, "in_person")
                books.note_sale(con, ref, row["buyer"], row["paid_with"])
            else:
                ref = sales.add(con, {k: row[k] for k in ("platform", "item", "date", "payout", "sale_price", "fees", "order_number")},
                                "manual")
            con.execute("INSERT INTO book_imported (key, kind, ref) VALUES (?,?,?)", (key, kind, ref))
    con.commit()
    logger.info("workbook %s: %d lot(s), %d in-person sale(s), %d channel sale(s), %d already in, %d waiting for payout",
                "brought in" if save else "checked", got["lots"], got["in_person"], got["channel"], got["already"], p["waiting"])
    return got
