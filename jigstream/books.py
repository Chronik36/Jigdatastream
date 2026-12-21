"""Books: the bookkeeping rules a reseller needs on top of the bank, orders and sales pages.

Lessons from a real year of statements, kept here as plain rules so they stay checkable:

- A deposit is not a sale. Check deposits ("MOBILE DEPOSIT") are usually the owner's own money (work pay,
  gas checks), so they are owner contributions, never income. Cash deposits may be in-person sales: they
  are matched to the sales you typed in, and what is left over is listed for you to explain.
- Money moved between your own accounts, card payments and store-card payments are transfers, not
  income or expense.
- Zelle or Venmo to family for household bills is an owner draw, not a business expense.
- Money funded from a credit card on Venmo costs 3%; an instant cash-out costs 1.75%. Both are card fees.
- A same-day payment from someone covering a charge you paid (a shared bot instance) is a reimbursement:
  it reduces that expense instead of counting as income.
- Vehicle costs are apportioned by a business-use share you set (a mileage log supports it).
- Cost of goods sold = what the units you sold cost (first bought, first sold), not what you bought.
  A purchase lot is an order, so every sale takes its cost from orders: one cost basis.

These are bookkeeping classifications, not tax advice; a preparer makes the final call.
"""
import json
import re
from datetime import date, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS book_equity (
    id INTEGER PRIMARY KEY, date TEXT, kind TEXT, amount REAL, who TEXT, note TEXT, tx_id INTEGER
);
CREATE TABLE IF NOT EXISTS book_lots (
    id INTEGER PRIMARY KEY, item TEXT, qty INTEGER, unit_cost REAL, bought TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS book_lot_sales (
    id INTEGER PRIMARY KEY, lot_id INTEGER, sale_id INTEGER, qty INTEGER
);
CREATE TABLE IF NOT EXISTS book_sale_info (
    sale_id INTEGER PRIMARY KEY, buyer TEXT, paid_with TEXT
);
"""

KINDS = ("contribution", "draw", "loan_in", "loan_repaid")

CHECK = re.compile(r"mobile\s+deposit|check\s+deposit|remote\s+deposit", re.I)
CASH = re.compile(r"atm\s+cash\s+deposit|cash\s+deposit|^deposit\b", re.I)
CARD_PAYMENT = re.compile(r"(payment.*(thank|card|amex|capital one|discover|chase|citi))|autopay|"
                          r"(target|sam'?s|kohl'?s|walmart).*(card|payment)", re.I)
VENMO_CASHOUT = re.compile(r"venmo\s+(cashout|cash out)|transfer to .*venmo", re.I)
ZELLE = re.compile(r"zelle", re.I)


def ensure(con):
    con.executescript(SCHEMA)
    return con


def setup(con):
    """Tables, plus moving lots saved before lots became orders (runs on page loads; cheap when there are none)."""
    ensure(con)
    if con.execute("SELECT 1 FROM book_lots LIMIT 1").fetchone():
        from .orderstore import Store
        Store(con)
        move_lots_to_orders(con)
    return con


def classify_deposit(description, amount):
    """What a deposit (amount > 0) most likely is: 'owner_contribution', 'cash_sale_candidate',
    'transfer' or 'review'."""
    d = description or ""
    if amount <= 0:
        return "review"
    if CHECK.search(d):
        return "owner_contribution"
    if CASH.search(d):
        return "cash_sale_candidate"
    if CARD_PAYMENT.search(d) or VENMO_CASHOUT.search(d):
        return "transfer"
    return "review"


GUESS_LABELS = {"owner_contribution": "Looks like your own money", "cash_sale_candidate": "Maybe an in-person sale",
                "transfer": "Looks like a transfer"}


def suggest_deposits(con):
    """Label every new deposit (money in) with what it most likely is. Suggestions only: nothing is matched,
    booked or hidden until you decide on the Books page. Returns how many were labelled."""
    rows = con.execute("SELECT id, description, amount FROM bank_transactions"
                       " WHERE amount < 0 AND book_guess IS NULL").fetchall()
    for r in rows:
        con.execute("UPDATE bank_transactions SET book_guess = ? WHERE id = ?",
                    (classify_deposit(r["description"], -r["amount"]), r["id"]))
    con.commit()
    return len(rows)


def classify_outflow(description, amount, family_names=(), own_names=()):
    """'owner_draw' for money sent to family, 'transfer' for your own accounts or card payments, else 'review'."""
    d = (description or "").lower()
    if any(n.lower() in d for n in own_names) or CARD_PAYMENT.search(description or ""):
        return "transfer"
    if ZELLE.search(d) and any(n.lower() in d for n in family_names):
        return "owner_draw"
    return "review"


def venmo_fee(amount, funded_by="card"):
    """Venmo's fee on a payment you send: 3% funded by a credit card, 0 from balance or bank.
    Instant cash-out is 1.75% (pass funded_by='cashout')."""
    rate = {"card": 0.03, "cashout": 0.0175}.get(funded_by, 0.0)
    return round(amount * rate, 2)


def venmo_total(base, funded_by="card"):
    """What you are charged to send `base`: base plus the fee."""
    return round(base + venmo_fee(base, funded_by), 2)


def venmo_base(total, funded_by="card"):
    """Reverse it: a $103 card charge was $100 sent plus a $3 fee."""
    rate = {"card": 0.03, "cashout": 0.0175}.get(funded_by, 0.0)
    return round(total / (1 + rate), 2)


def business_share(amount, share):
    """The business part of a shared cost (vehicle repairs and so on); share is 0..1."""
    if not 0 <= share <= 1:
        raise ValueError("share must be between 0 and 1")
    return round(amount * share, 2)


def add_equity(con, day, kind, amount, who="owner", note="", tx_id=None):
    ensure(con)
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    cur = con.execute("INSERT INTO book_equity (date, kind, amount, who, note, tx_id) VALUES (?,?,?,?,?,?)",
                      (day, kind, round(float(amount), 2), who, note, tx_id))
    con.commit()
    return cur.lastrowid


def equity_totals(con):
    ensure(con)
    out = {k: 0.0 for k in KINDS}
    for r in con.execute("SELECT kind, SUM(amount) s FROM book_equity GROUP BY kind"):
        out[r["kind"] if hasattr(r, "keys") else r[0]] = round((r["s"] if hasattr(r, "keys") else r[1]) or 0, 2)
    out["capital"] = round(out["contribution"] - out["draw"], 2)
    return out


PAID_WITH = ("Cash", "Venmo", "Zelle", "PayPal", "Cash App")


def note_sale(con, sale_id, buyer=None, paid_with=None):
    """Who bought it and how they paid, for an in-person sale (repeat buyers become one-tap choices)."""
    ensure(con)
    con.execute("INSERT OR REPLACE INTO book_sale_info (sale_id, buyer, paid_with) VALUES (?,?,?)",
                (sale_id, (buyer or "").strip()[:60] or None, paid_with))
    con.commit()


def recent_buyers(con, limit=8):
    """Your most frequent in-person buyers, most frequent first."""
    ensure(con)
    return [r[0] for r in con.execute("SELECT buyer FROM book_sale_info WHERE buyer IS NOT NULL"
                                      " GROUP BY buyer ORDER BY COUNT(*) DESC, MAX(sale_id) DESC LIMIT ?", (limit,))]


IN_PERSON = "in person"  # the account in-person buys are kept under (same as the In person page)
LEFT_OUT = ("cancelled", "returned", "refunded", "not_an_order", "expense", "sale")


def add_lot(con, item, qty, unit_cost, bought=None, note="", store="Inventory"):
    """A lot is an order: what you bought, how many and what each cost. It shows on Orders and In person, and a
    sale takes its cost from it (first bought, first sold), so there is one cost basis. Returns the order id."""
    from .orderstore import Store
    qty, unit = int(qty), round(float(unit_cost), 2)
    return Store(con).add_order({"retailer": store or "Inventory", "order_date": bought or date.today().isoformat(),
                                 "items": [{"name": item, "quantity": qty, "price": unit}], "total": round(qty * unit, 2),
                                 "shipping_status": "delivered", "account": IN_PERSON})


def move_lots_to_orders(con):
    """Lots saved before lots became orders: turn each into an order once. Returns how many moved."""
    rows = con.execute("SELECT * FROM book_lots").fetchall()
    for r in rows:
        add_lot(con, r["item"], r["qty"], r["unit_cost"], r["bought"], r["note"] or "")
    if rows:
        con.execute("DELETE FROM book_lots")
        con.execute("DELETE FROM book_lot_sales")
        con.commit()
    return len(rows)


def units(order):
    """How many units an order holds (its items' quantities, 1 each when not given)."""
    items = json.loads(order["items"] or "[]") if isinstance(order["items"], str) else (order["items"] or [])
    return max(1, sum(int(i.get("quantity") or 1) for i in items)) if items else 1


def inventory(con):
    """What you still hold: every order of yours, less the units your sales took from it (each sale takes one).
    Value is at cost. Oldest first."""
    from . import others
    others.ensure(con)
    sold = dict(con.execute("SELECT order_id, COUNT(*) FROM sales WHERE order_id IS NOT NULL GROUP BY order_id").fetchall())
    rows = []
    q = ("SELECT id, retailer, items, total, COALESCE(order_date, substr(last_email_date, 1, 10)) AS day FROM tracked_orders"
         f" WHERE COALESCE(shipping_status, '') NOT IN ({','.join('?' * len(LEFT_OUT))}) AND {others.MINE} ORDER BY day, id")
    for o in con.execute(q, LEFT_OUT):
        n = units(o)
        left = n - sold.get(o["id"], 0)
        if left <= 0:
            continue
        items = json.loads(o["items"] or "[]")
        unit = round((o["total"] or 0) / n, 2)
        rows.append({"id": o["id"], "item": ", ".join(i.get("name") or "" for i in items)[:120] or o["retailer"],
                     "store": o["retailer"], "day": o["day"], "bought": n, "left": left, "unit_cost": unit,
                     "value": round(left * unit, 2)})
    return rows


def unexplained_cash(deposits, sales, window_days=10, tolerance=1.0):
    """Cash deposits that no cash sale explains. deposits and sales are lists of (date 'YYYY-MM-DD', amount);
    a deposit is explained by one sale, or a group of sales of the same day or the previous days, that adds
    up to it (within tolerance). Returns the deposits left over."""
    left = []
    pool = sorted(sales)
    for dday, amt in sorted(deposits):
        dd = date.fromisoformat(dday)
        near = [s for s in pool if timedelta(0) <= dd - date.fromisoformat(s[0]) <= timedelta(days=window_days)]
        hit = _subset(near, amt, tolerance)
        if hit is None:
            left.append((dday, amt))
        else:
            for s in hit:
                pool.remove(s)
    return left


def _subset(items, target, tol):
    from itertools import combinations
    for n in range(1, min(len(items), 5) + 1):
        for combo in combinations(items, n):
            if abs(sum(c[1] for c in combo) - target) <= tol:
                return list(combo)
    return None
