"""Financials: splitting one card charge into parts, and removing money rows for good.

A $100 charge can be $40 of one product, $30 of a botting expense and $30 that wasn't business at all. Each part is
saved in bank_splits and becomes what it is: a business part is a botting expense (a receipt you pick, or a new one
made from the charge), a product part is an order (one you pick, or a new one), and a not-business part is only a
note. The charge itself is marked split (match_kind 'split'), so the automatic matching leaves it alone, and the
orders and receipts its parts point at count as paid by it.

What you decide about a charge is learned per store (charge_lessons): not business, a botting expense of some
category, or split into the same parts. The next charge from that store gets it as a suggestion you apply with one
tap. Bank data stays on this computer: lessons are never shared.

"Remove entirely" deletes an expense or a bank charge and remembers it (money_removed), so a fresh start, a
re-import of the same statement or the next bank sync doesn't bring it back.
"""
import json
import logging
import sqlite3
from datetime import date

logger = logging.getLogger("jigstream.financials")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bank_splits (
    id INTEGER PRIMARY KEY,
    tx_id INTEGER, position INTEGER,
    amount REAL, kind TEXT, category TEXT, note TEXT,
    order_id INTEGER, expense_id INTEGER, created INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bank_splits_tx ON bank_splits (tx_id);
CREATE TABLE IF NOT EXISTS charge_lessons (
    store TEXT PRIMARY KEY, decision TEXT, detail TEXT, amount REAL, times INTEGER, example TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS money_removed (
    kind TEXT, key TEXT, label TEXT, removed_at TEXT,
    PRIMARY KEY (kind, key)
);
"""

KINDS = {"expense": "Business expense", "product": "Product for resale", "personal": "Not business"}


def ensure(con):
    from . import db
    return db.setup_once(con, __name__, lambda c: c.executescript(SCHEMA))


# ---------- removed for good ----------

def is_removed(con, kind, key):
    """True when you removed this email's expense ('expense', message_id) or this charge ('charge', uid) for good.
    Safe before the table exists (a database from before this feature)."""
    if not key:
        return False
    try:
        return con.execute("SELECT 1 FROM money_removed WHERE kind = ? AND key = ?", (kind, key)).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _remember(con, kind, key, label):
    con.execute("INSERT OR REPLACE INTO money_removed VALUES (?,?,?,?)", (kind, key, (label or "")[:120],
                                                                         date.today().isoformat()))


def remove_expense(con, expense_id):
    """Delete an expense for good: the charge that paid it goes back to unmatched, a split part that pointed at it
    becomes a plain part again, and its email never makes it again."""
    ensure(con)
    e = con.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not e:
        return None
    con.execute("UPDATE bank_transactions SET match_kind = NULL, match_id = NULL, match_how = NULL"
                " WHERE match_kind IN ('expense', 'expense_refund') AND match_id = ?", (expense_id,))
    con.execute("UPDATE bank_splits SET expense_id = NULL, created = 0 WHERE expense_id = ?", (expense_id,))
    mid = e["message_id"] or ""
    if mid and not mid.startswith(("manual:", "split:", "bank:")):
        _remember(con, "expense", mid, e["vendor"])
    con.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
    con.commit()
    logger.info("expense %s removed for good", expense_id)
    return dict(e)


def remove_charge(con, tx_id):
    """Delete a bank or card charge for good, with anything made from it (its expense, its split parts' new
    expenses and orders). Importing the same statement again or the next bank sync skips it."""
    ensure(con)
    t = con.execute("SELECT * FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    if not t:
        return None
    unsplit(con, tx_id, commit=False)
    con.execute("DELETE FROM expenses WHERE message_id = ?", (f"bank:{t['uid']}",))
    _remember(con, "charge", t["uid"], t["description"])
    con.execute("DELETE FROM bank_transactions WHERE id = ?", (tx_id,))
    con.commit()
    logger.info("bank charge %s removed for good", tx_id)
    return dict(t)


def removed(con):
    ensure(con)
    return [dict(r) for r in con.execute("SELECT * FROM money_removed ORDER BY removed_at DESC, label")]


def bring_back(con, kind, key):
    """Forget a removal: the next sync, import or fresh start may bring it in again."""
    ensure(con)
    con.execute("DELETE FROM money_removed WHERE kind = ? AND key = ?", (kind, key))
    con.commit()


# ---------- splitting a charge ----------

def claims(con):
    """{('order', id), ('expense', id)} that split charges pay for: no other charge should be matched to them."""
    try:
        out = set()
        for r in con.execute("SELECT order_id, expense_id FROM bank_splits"):
            if r[0]:
                out.add(("order", r[0]))
            if r[1]:
                out.add(("expense", r[1]))
        return out
    except sqlite3.OperationalError:
        return set()


def paid_by(con):
    """{('expense' or 'order', id): charge row} for receipts and orders a split part points at."""
    try:
        return {(k, r["target"]): dict(r) for k in ("expense", "order") for r in con.execute(
            f"SELECT s.{k}_id AS target, s.amount AS part, t.*, a.name AS account_name FROM bank_splits s"
            " JOIN bank_transactions t ON t.id = s.tx_id LEFT JOIN bank_accounts a ON a.id = t.account_id"
            f" WHERE s.{k}_id IS NOT NULL")}
    except sqlite3.OperationalError:
        return {}


def parts(con, tx_id):
    ensure(con)
    return [dict(r) for r in con.execute(
        "SELECT s.*, o.retailer AS order_retailer, o.order_number, e.vendor AS expense_vendor"
        " FROM bank_splits s LEFT JOIN tracked_orders o ON o.id = s.order_id LEFT JOIN expenses e ON e.id = s.expense_id"
        " WHERE s.tx_id = ? ORDER BY s.position", (tx_id,))]


def parts_for(con, tx_ids):
    """{tx_id: [parts]} for many charges at once (the Charges table)."""
    ensure(con)
    ids = [int(i) for i in tx_ids]
    out = {}
    if not ids:
        return out
    for r in con.execute(
            "SELECT s.*, o.retailer AS order_retailer, o.order_number, e.vendor AS expense_vendor"
            " FROM bank_splits s LEFT JOIN tracked_orders o ON o.id = s.order_id LEFT JOIN expenses e ON e.id = s.expense_id"
            f" WHERE s.tx_id IN ({','.join('?' * len(ids))}) ORDER BY s.position", ids):
        out.setdefault(r["tx_id"], []).append(dict(r))
    return out


def unsplit(con, tx_id, commit=True):
    """Put a split charge back to one piece: expenses and orders the split made are deleted (ones you picked
    stay), and the charge goes back to automatic matching."""
    ensure(con)
    for p in con.execute("SELECT * FROM bank_splits WHERE tx_id = ? AND created = 1", (tx_id,)).fetchall():
        if p["expense_id"]:
            con.execute("DELETE FROM expenses WHERE id = ? AND message_id LIKE 'split:%'", (p["expense_id"],))
        if p["order_id"]:
            con.execute("DELETE FROM tracked_orders WHERE id = ? AND merge_key LIKE 'manual:%'", (p["order_id"],))
    had = con.execute("DELETE FROM bank_splits WHERE tx_id = ?", (tx_id,)).rowcount
    if had:
        con.execute("UPDATE bank_transactions SET match_kind = NULL, match_id = NULL, match_how = NULL"
                    " WHERE id = ? AND match_kind = 'split'", (tx_id,))
    if commit:
        con.commit()
    return had


class SplitProblem(ValueError):
    pass


def _cents(v):
    return int(round(float(v) * 100))


def split(con, tx_id, wanted):
    """Split a charge into parts. wanted: [{amount, kind, category, note, order_id, expense_id}], in order.
    The parts must add up to the charge to the cent. Returns the saved parts."""
    from .extract import EXPENSE_CATEGORIES
    from .orderstore import Store
    ensure(con)
    t = con.execute("SELECT * FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    if not t:
        raise SplitProblem("That charge is gone.")
    if (t["amount"] or 0) <= 0:
        raise SplitProblem("Only charges can be split, not refunds or payments.")
    clean = []
    for p in wanted:
        try:
            amount = round(float(str(p.get("amount") or "").replace("$", "").replace(",", "")), 2)
        except ValueError:
            raise SplitProblem("Every part needs an amount.")
        if amount <= 0:
            continue
        kind = p.get("kind") if p.get("kind") in KINDS else "expense"
        category = p.get("category") if p.get("category") in EXPENSE_CATEGORIES else "other"
        clean.append({"amount": amount, "kind": kind, "category": category if kind == "expense" else None,
                      "note": (p.get("note") or "").strip()[:120] or None,
                      "order_id": int(p["order_id"]) if kind == "product" and str(p.get("order_id") or "").isdigit() else None,
                      "expense_id": int(p["expense_id"]) if kind == "expense" and str(p.get("expense_id") or "").isdigit() else None})
    if len(clean) < 2:
        raise SplitProblem("A split needs at least two parts.")
    total = sum(_cents(p["amount"]) for p in clean)
    if total != _cents(t["amount"]):
        raise SplitProblem(f"The parts add up to ${total / 100:,.2f} but the charge is ${t['amount']:,.2f}.")
    unsplit(con, tx_id, commit=False)
    store = Store(con)
    day = t["date"] or date.today().isoformat()
    for i, p in enumerate(clean):
        created = 0
        if p["kind"] == "expense" and not p["expense_id"]:
            cur = con.execute(
                "INSERT INTO expenses (message_id, vendor, category, description, amount, currency, date, account)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (f"split:{t['uid']}:{i}", _store_name(t["description"]), p["category"], p["note"] or t["description"],
                 p["amount"], t["currency"] or "USD", day, "split charge"))
            p["expense_id"], created = cur.lastrowid, 1
        elif p["kind"] == "product" and not p["order_id"]:
            p["order_id"] = store.add_order({
                "retailer": _store_name(t["description"]), "order_date": day, "total": p["amount"],
                "currency": t["currency"] or "USD", "shipping_status": "delivered", "account": "split charge",
                "items": [{"name": p["note"] or "Product", "quantity": 1, "price": p["amount"]}]})
            created = 1
        con.execute("INSERT INTO bank_splits (tx_id, position, amount, kind, category, note, order_id, expense_id,"
                    " created) VALUES (?,?,?,?,?,?,?,?,?)",
                    (tx_id, i, p["amount"], p["kind"], p["category"], p["note"], p["order_id"], p["expense_id"], created))
        # a receipt or order you picked was maybe matched to another charge: one charge pays for it now
        for k in ("order", "expense"):
            if p[f"{k}_id"] and not created:
                con.execute("UPDATE bank_transactions SET match_kind = NULL, match_id = NULL, match_how = 'manual'"
                            " WHERE match_kind = ? AND match_id = ?", (k, p[f"{k}_id"]))
    con.execute("UPDATE bank_transactions SET match_kind = 'split', match_id = NULL, match_how = 'manual' WHERE id = ?",
                (tx_id,))
    con.commit()
    logger.info("bank charge %s split into %s parts", tx_id, len(clean))
    return parts(con, tx_id)


def _store_name(description):
    """'AMAZON.COM*2K4 AMZN.COM/BILL WA' -> 'AMAZON.COM': the store part of a statement line."""
    import re
    text = re.split(r"[*#]| {2,}", (description or "").strip())[0].strip()
    return (text or description or "Card charge")[:60]


def nearby(con, tx_id):
    """Receipts and orders a part of this charge could be: same store or any amount up to the charge, near its date."""
    from . import bank
    t = con.execute("SELECT * FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    when = bank._day(t["date"]) if t else None
    if not when:
        return []
    from datetime import timedelta
    lo = (when - timedelta(days=bank.DAYS_AFTER)).isoformat()
    hi = (when + timedelta(days=bank.DAYS_BEFORE)).isoformat()
    top = round(t["amount"], 2) + 0.01
    out = []
    for kind, sql in (
            ("order", "SELECT id, retailer AS name, order_number AS ref, COALESCE(order_date, substr(last_email_date, 1, 10))"
                      " AS day, total AS amount FROM tracked_orders WHERE total > 0 AND total <= ? AND"
                      " COALESCE(order_date, substr(last_email_date, 1, 10)) BETWEEN ? AND ?"
                      " AND COALESCE(shipping_status, '') != 'not_an_order'"),
            ("expense", "SELECT id, vendor AS name, description AS ref, date AS day, amount FROM expenses"
                        " WHERE amount > 0 AND amount <= ? AND date BETWEEN ? AND ?")):
        for r in con.execute(sql, (top, lo, hi)):
            out.append({"kind": kind, **dict(r), "named": bank.names_agree(t["description"], r["name"])})
    out.sort(key=lambda o: (not o["named"], o["day"] or ""))
    return out[:40]


# ---------- learning from what you decide ----------

NOISE_WORDS = {"the", "and", "com", "www", "inc", "llc", "ltd", "store", "shop", "online", "order", "orders", "payment",
               "purchase", "pos", "debit", "credit", "card", "usa", "sq", "tst", "pp", "paypal", "net", "bill", "recurring"}
LESSON_LABELS = {"ignored": "Not business", "expense": "Botting expense", "split": "Split"}


def store_key(description):
    """The store in a statement line, the same for every charge from it: 'TARGET 00012345' and 'TARGET.COM' -> 'target',
    'SQ *CAPSOLVER' -> 'capsolver', 'WHOP*NOTIFY' -> 'whop notify'."""
    import re
    words = [w for w in re.findall(r"[a-z]+", (description or "").lower()) if len(w) >= 3 and w not in NOISE_WORDS]
    return " ".join(words[:2])


def learn(con, tx_id, decision, detail=None):
    """Remember what you decided for this charge's store. decision: 'ignored', 'expense' ({vendor, category}),
    'split' ({parts}), or 'match' (matched to an order or receipt: nothing to suggest next time)."""
    ensure(con)
    t = con.execute("SELECT description, amount FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    key = store_key(t["description"]) if t else ""
    if not key:
        return None
    text = json.dumps(detail or {}, sort_keys=True)
    was = con.execute("SELECT decision, detail, times FROM charge_lessons WHERE store = ?", (key,)).fetchone()
    times = (was["times"] or 0) + 1 if was and was["decision"] == decision and was["detail"] == text else 1
    con.execute("INSERT OR REPLACE INTO charge_lessons VALUES (?,?,?,?,?,?,?)",
                (key, decision, text, t["amount"], times, (t["description"] or "")[:80], date.today().isoformat()))
    con.commit()
    return key


def _split_detail(saved):
    return {"parts": [{"kind": p["kind"], "category": p["category"], "note": p["note"], "amount": p["amount"]}
                      for p in saved]}


def lessons(con):
    ensure(con)
    out = []
    for r in con.execute("SELECT * FROM charge_lessons WHERE decision != 'match' ORDER BY updated_at DESC, store"):
        r = dict(r)
        r["detail"] = json.loads(r["detail"] or "{}")
        r["label"] = describe(r)
        out.append(r)
    return out


def describe(lesson):
    d = lesson["detail"]
    if lesson["decision"] == "expense":
        return f"{(d.get('category') or 'other').replace('_', ' ').capitalize()} expense"
    if lesson["decision"] == "split":
        return "Split: " + ", ".join(
            {"product": "product", "personal": "not business"}.get(p["kind"], (p.get("category") or "other").replace("_", " "))
            + (f" ({p['note']})" if p.get("note") else "") for p in d.get("parts", []))
    return LESSON_LABELS.get(lesson["decision"], lesson["decision"])


def forget(con, store):
    ensure(con)
    con.execute("DELETE FROM charge_lessons WHERE store = ?", (store,))
    con.commit()


def suggestions(con, rows):
    """{tx_id: lesson} for charges nobody decided on yet whose store you sorted before."""
    ensure(con)
    known = {r["store"]: r for r in lessons(con)}
    out = {}
    if not known:
        return out
    for t in rows:
        if t.get("match_kind") or t.get("match_how") == "ignored" or (t.get("amount") or 0) <= 0:
            continue
        lesson = known.get(store_key(t.get("description")))
        if lesson:
            out[t["id"]] = lesson
    return out


def _scaled(parts, amount, was):
    """The split you made before, for a charge of this amount: the same amounts when the charge is the same,
    otherwise the same shares of it (the last part takes the cents left over)."""
    total = _cents(amount)
    if was and _cents(was) == total:
        return [dict(p) for p in parts]
    whole = sum(_cents(p["amount"]) for p in parts) or 1
    out, used = [], 0
    for i, p in enumerate(parts):
        c = total - used if i == len(parts) - 1 else round(total * _cents(p["amount"]) / whole)
        used += c
        out.append(dict(p, amount=c / 100))
    return out


def apply_lesson(con, tx_id):
    """Do for this charge what you did last time for its store. Returns the lesson used, or None."""
    from . import bank
    t = con.execute("SELECT * FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    if not t or t["match_kind"] or t["match_how"] == "ignored":
        return None
    lesson = suggestions(con, [dict(t)]).get(tx_id)
    if not lesson:
        return None
    d = lesson["detail"]
    if lesson["decision"] == "ignored":
        bank.set_match(con, tx_id, None, how="ignored")
    elif lesson["decision"] == "expense":
        bank.add_as_expense(con, tx_id, d.get("vendor") or _store_name(t["description"]), d.get("category") or "other")
    elif lesson["decision"] == "split":
        split(con, tx_id, _scaled(d.get("parts") or [], t["amount"], lesson["amount"]))
    else:
        return None
    con.execute("UPDATE charge_lessons SET times = times + 1, updated_at = ? WHERE store = ?",
                (date.today().isoformat(), lesson["store"]))
    con.commit()
    logger.info("bank charge %s sorted like before (%s)", tx_id, lesson["decision"])
    return lesson
