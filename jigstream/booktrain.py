"""Learn from your own bookkeeping spreadsheet: a sheet where you (or a helper) already sorted order emails into
placed / cancelled / partly cancelled, and listed the orders that were cancelled.

Download the sheet as .xlsx (Google Sheets: File > Download > Microsoft Excel) or one tab as .csv and open it on
Training > Learn from a sheet. Everything happens on this Mac: the file is read in memory and never saved, and the
log only says how many rows were read.

What it reads (tabs are recognised by their header row, whatever they're called):
- email tabs: a Subject column plus a Type or Kind column (Placed, Cancel, Partial cancel, Refund, Shipped...),
  with From, Order number and Body when there are;
- cancel lists: an Order number column plus a Type column saying Full cancel or Partial cancel.

What it does with them:
1. Check: runs BotTrack's own cancel reader (extract.cancel_signal) on every email row and shows, per subject
   shape (numbers taken out), where BotTrack and the sheet agree and where they don't.
2. Learn: a subject shape that the sheet gives one label every time (at least MIN_SEEN emails from the same store)
   becomes a rule for that store. A linked email whose subject has a learned cancel shape cancels its order
   (cancels.reconcile, reason "your bookkeeping sheet").
3. Your cancels: every order number the sheet says was fully cancelled is kept, and the matching order in BotTrack
   is cancelled (unless it shipped or you set its status by hand). Partial cancels never cancel an order.

Rules and order numbers stay in this Mac's database (book_rules, book_cancels). Nothing here is shared; shared
learning only ever sends lessons made from your corrections (packs.py).

Also runs on its own: python -m jigstream.booktrain bookkeeping.xlsx [--save] [--db PATH]
"""
import argparse
import csv
import io
import json
import logging
import re
import zipfile
from collections import Counter, defaultdict
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from flask import Blueprint, current_app, flash, redirect, render_template, request

logger = logging.getLogger("jigstream.booktrain")
bp = Blueprint("booktrain", __name__)


def offered(con=None):
    """Learn from a sheet is for the owner's own copy (it reads one person's bookkeeping): shown where this copy
    holds the owner's signing key, or already has something a sheet taught. Everyone else gets the built-in store
    templates (mailrules) instead, with nothing to load."""
    from . import accountkeys
    if accountkeys.is_owner():
        return True
    try:
        if con is None:
            from . import db
            con = db.connect(current_app.config.get("DB_PATH"))
        ensure(con)
        return any(con.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()
                   for t in ("book_rules", "book_cancels", "book_orders", "book_senders"))
    except Exception:
        return False


@bp.before_request
def _owner_only():
    if not offered():
        return redirect("/training")

MIN_SEEN = 3  # emails with the same subject shape from one store before it becomes a rule
MAX_BYTES = 60 * 1024 * 1024
SOURCE = "your bookkeeping sheet"
LABELS = ("order", "cancelled", "partial", "refunded", "shipped", "other")

SCHEMA = """
CREATE TABLE IF NOT EXISTS book_rules (
    id INTEGER PRIMARY KEY, sender_domain TEXT NOT NULL, shape TEXT NOT NULL, label TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0, created TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE (sender_domain, shape)
);
CREATE TABLE IF NOT EXISTS book_cancels (
    order_number TEXT PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS book_senders (
    sender_domain TEXT PRIMARY KEY, category TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS book_orders (
    order_number TEXT PRIMARY KEY, retailer TEXT, total REAL, items TEXT, status TEXT, card TEXT,
    created TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


class BadFile(ValueError):
    pass


def ensure(con):
    from . import db
    db.setup_once(con, "booktrain", lambda c: c.executescript(SCHEMA))


# ---- reading the file: .xlsx with the standard library only, or .csv ----

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _col(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data):
    """{tab name: [[cell text, ...], ...]} from an .xlsx file's bytes."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        tabs = {}
        for sheet in ET.fromstring(z.read("xl/workbook.xml")).find("m:sheets", _NS):
            target = rels.get(sheet.get(_REL), "")
            path = target.lstrip("/") if target.startswith("/") else "xl/" + target
            if path not in names:
                continue
            rows = []
            for row in ET.fromstring(z.read(path)).iter(f"{{{_NS['m']}}}row"):
                cells = {}
                for c in row.findall("m:c", _NS):
                    kind, v = c.get("t"), c.find("m:v", _NS)
                    if kind == "inlineStr":
                        text = "".join(t.text or "" for t in c.iter(f"{{{_NS['m']}}}t"))
                    elif v is None:
                        continue
                    elif kind == "s":
                        text = shared[int(v.text)]
                    else:
                        text = v.text or ""
                    cells[_col(c.get("r"))] = text
                if cells:
                    rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            tabs[sheet.get("name")] = rows
        return tabs
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError, AttributeError) as e:
        raise BadFile("That isn't a spreadsheet BotTrack can read. Download it as .xlsx or .csv.") from e


def read_file(data, filename=""):
    if len(data) > MAX_BYTES:
        raise BadFile("That file is too big (60 MB at most).")
    if data[:2] == b"PK":
        return read_xlsx(data)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    csv.field_size_limit(MAX_BYTES)
    return {filename or "sheet": list(csv.reader(io.StringIO(text)))}


# ---- understanding the tabs ----

def _key(h):
    return re.sub(r"[^a-z]+", " ", (h or "").lower()).strip()


def _find(header, *names, starts=False):
    keys = [_key(h) for h in header]
    for n in names:
        for i, k in enumerate(keys):
            if k == n or (starts and k.startswith(n)):
                return i
    return None


def label_of(text):
    """The sheet's own word for an email or order as one of LABELS, or None when it doesn't say."""
    t = _key(text)
    if not t:
        return None
    if re.search(r"\bpartial|\bitem cancel|\bpart cancel", t):
        return "partial"
    if re.search(r"\bcancel", t):
        return "cancelled"
    if re.search(r"\brefund", t):
        return "refunded"
    if re.search(r"\b(ship|deliver|tracking|transit)", t):
        return "shipped"
    if re.search(r"\b(placed|order|purchase|receipt|confirm)", t):
        return "order"
    if re.search(r"\b(other|ignore|not an order|promo|ad|newsletter|marketing)\b", t):
        return "other"
    return None


def emails_and_cancels(tabs):
    """(email rows, fully cancelled order numbers) from every tab whose header fits."""
    from .stuck import _number
    emails, cancelled = [], set()
    for name, rows in tabs.items():
        if not rows:
            continue
        header, body = rows[0], rows[1:]
        subject = _find(header, "subject")
        kind = _find(header, "type", "kind", "status", "label")
        number = _find(header, "order number", "order number or last", "order", starts=True)
        if subject is not None and kind is not None:
            sender = _find(header, "from", "sender")
            text = _find(header, "body", starts=True)
            for r in body:
                cell = lambda i: (r[i] if i is not None and i < len(r) else "") or ""
                label = label_of(cell(kind))
                if not cell(subject).strip() or label is None:
                    continue
                emails.append({"subject": cell(subject), "sender": cell(sender), "body": cell(text),
                               "label": label, "order_number": cell(number)})
                if label == "cancelled" and len(_number(cell(number))) >= 5:
                    cancelled.add(_number(cell(number)))
        elif number is not None and kind is not None:
            for r in body:
                n = _number(r[number] if number < len(r) else "")
                if len(n) >= 5 and label_of(r[kind] if kind < len(r) else "") == "cancelled":
                    cancelled.add(n)
    return emails, cancelled


def _money(text):
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", (text or "").replace("$", ""))
    try:
        return round(abs(float(m.group(0).replace(",", ""))), 2) if m else None
    except ValueError:
        return None


# Tabs that hold sales, payouts, card or bank lines, not orders you placed.
NOT_PURCHASES = re.compile(r"sale|payout|transaction|charge|bank|card|expense|inventory|p&l|schedule|summary|receipt",
                           re.I)


def orders_of(tabs):
    """{order number: {"retailer", "total", "items", "status", "card"}} from every tab with an Order number column
    and a Total column: the orders the sheet keeps, with what each really cost. A row's Type or Status (and the
    owner's revision, which wins) says whether it was a purchase, a cancel or a refund; purchase rows give the
    total, and an order is "cancelled" when any of its rows says so, "refunded" when its refunds cover the total."""
    from .stuck import _number
    found = {}
    for name, rows in tabs.items():
        if NOT_PURCHASES.search(name or ""):
            continue
        hi = next((i for i, r in enumerate(rows[:5]) if _find(r, "order number", "order id", starts=True) is not None
                   and _find(r, "total", "order total", "amount") is not None), None)
        if hi is None or _find(rows[hi], "body", starts=True) is not None:  # a tab of emails, not of orders
            continue
        header = rows[hi]
        num = _find(header, "order number", "order id", starts=True)
        tot = _find(header, "order total", "total", "amount")
        shop = _find(header, "retailer", "store", "merchant")
        items = _find(header, "items", "item", "product", "what it is from the email", "what it is", starts=True)
        kinds = [i for i in (_find(header, "type"), _find(header, "status"), _find(header, "kind")) if i is not None]
        rev = _find(header, "owner revision", starts=True)
        card = _find(header, "card last", "card", starts=True)
        for r in rows[hi + 1:]:
            cell = lambda i: ((r[i] if i is not None and i < len(r) else "") or "").strip()  # noqa: E731
            n = _number(cell(num))
            if len(n) < 5 or not re.search(r"\d", n):
                continue
            labels = [label_of(cell(i)) for i in kinds] + [label_of(cell(rev))]
            words = " ".join(cell(i) for i in kinds + [rev]).lower()
            if re.search(r"\b(duplicate|other|ignore|not mine|personal)\b", words) and "cancelled" not in labels:
                continue  # a copy of a row already counted, or not a purchase
            o = found.setdefault(n, {"retailer": None, "total": None, "items": None, "status": None, "card": None,
                                     "refunded": 0.0})
            o["retailer"] = o["retailer"] or cell(shop) or None
            o["card"] = o["card"] or (re.sub(r"\D", "", cell(card))[-4:] or None)
            amount = _money(cell(tot))
            if label_of(cell(rev)) == "cancelled" or "cancelled" in labels:
                o["status"] = "cancelled"
            elif "refunded" in labels:
                o["refunded"] += amount or 0
            elif amount is not None and o["total"] is None:
                o["total"] = amount
                o["items"] = o["items"] or cell(items) or None
    for o in found.values():
        if o["status"] is None and o["total"] and o["refunded"] >= o["total"] - 0.01:
            o["status"] = "refunded"
        o.pop("refunded")
    return found


def senders_of(tabs):
    """{store domain: category} from a tab with a Sender domain column and a category column (the sheet's Sender
    Summary): "Product purchase", "Business expense (proxies)", "Personal (food)", "Ignore (...)". The owner's
    revision wins over the proposed category; "REVIEW", "Not counted" and empty rows say nothing, and a domain
    given two different categories (iCloud relays) is left out."""
    found, clash = {}, set()
    for rows in tabs.values():
        hi = next((i for i, r in enumerate(rows[:5]) if _find(r, "sender domain", "domain", starts=True) is not None
                   and _find(r, "category", "my proposed category", starts=True) is not None), None)
        if hi is None:
            continue
        header = rows[hi]
        dom = _find(header, "sender domain", "domain", starts=True)
        cat = _find(header, "my proposed category", "category", starts=True)
        rev = _find(header, "owner revision", starts=True)
        for r in rows[hi + 1:]:
            cell = lambda i: ((r[i] if i is not None and i < len(r) else "") or "").strip()  # noqa: E731
            d = re.sub(r"[^a-z0-9.-]", "", cell(dom).lower())
            c = cell(rev) or cell(cat)
            if not d or not c or re.match(r"(review|not counted|unknown)\b", c, re.I):
                continue
            if d in found and found[d] != c:
                clash.add(d)
            found[d] = c
    return {d: c for d, c in found.items() if d not in clash}


def sender_says(category):
    """What a Sender Summary category means while reading: "skip" (personal or ignored mail), "order" (product
    purchases), "expense" (a business expense) or None."""
    c = (category or "").lower()
    if c.startswith(("personal", "ignore")):
        return "skip"
    if c.startswith("product purchase"):
        return "order"
    if c.startswith("business expense"):
        return "expense"
    return None


def items_of(text):
    """[{"name", "quantity", "price": None}] from the sheet's items cell ("Plush Toy x3; Booster Box x1")."""
    out = []
    for part in re.split(r";\s*", text or ""):
        part = re.sub(r"\s*[(\[][^)\]]*[)\]]\s*$", "", part.strip())  # "(qty inferred from total)", "[REVIEW...]"
        part = re.sub(r"<https?://[^>]*>", "", part).strip()
        if not part:
            continue
        m = re.match(r"(.+?)\s+x(\d+(?:\.\d+)?)(?:\s*@\s*[\d.]+)?$", part)
        name, qty = (m.group(1), float(m.group(2))) if m else (part, 1)
        out.append({"name": name.strip(), "quantity": int(qty) if qty == int(qty) else qty, "price": None})
    return out


def book_orders(con):
    """{order number: row} the sheet keeps on this Mac."""
    ensure(con)
    return {r["order_number"]: dict(r) for r in con.execute("SELECT * FROM book_orders")}


def use_truth(result, known):
    """An order read from email, with what your sheet says about the same order number: its real total (the
    model never guesses one again), its cancel or refund, and its items when the email gave none. known is
    book_orders(); returns result (changed in place) and whether the sheet had it."""
    from .stuck import _number
    if not known or result.get("kind") != "order":
        return result, False
    o = known.get(_number(result.get("order_number")))
    if not o:
        return result, False
    if o["total"] is not None:
        result["total"] = o["total"]
    if o["status"] in ("cancelled", "refunded"):
        result["shipping_status"] = o["status"]
    if not result.get("items") and o["items"]:
        result["items"] = items_of(o["items"])
    return result, True


def apply_orders(con):
    """Saved orders whose number the sheet has get the sheet's total (unless you typed a price yourself) and its
    cancel or refund (unless you set the status by hand). Returns how many orders changed."""
    from .stuck import _number
    known = book_orders(con)
    if not known:
        return 0
    changed = 0
    for r in con.execute("SELECT id, order_number, total, shipping_status, COALESCE(total_manual, 0) AS tm,"
                         " COALESCE(status_manual, 0) AS sm FROM tracked_orders WHERE order_number IS NOT NULL"
                         ).fetchall():
        o = known.get(_number(r["order_number"]))
        if not o:
            continue
        sets = {}
        if not r["tm"] and o["total"] is not None and (r["total"] is None or abs(r["total"] - o["total"]) > 0.005):
            sets["total"] = o["total"]
        if not r["sm"] and o["status"] in ("cancelled", "refunded") and r["shipping_status"] != o["status"]:
            sets["shipping_status"] = o["status"]
        if sets:
            con.execute(f"UPDATE tracked_orders SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
                        (*sets.values(), r["id"]))
            changed += 1
    con.commit()
    if changed:
        logger.info("bookkeeping sheet: %d saved order(s) set to the sheet's total or status", changed)
    return changed


def compare(con, known=None):
    """How BotTrack's orders stand against the sheet's: counts, and the order numbers BotTrack hasn't found
    (shown on this Mac only)."""
    from .stuck import _number
    known = known if known is not None else book_orders(con)
    mine = {}
    for r in con.execute("SELECT order_number, total, shipping_status FROM tracked_orders WHERE order_number IS NOT NULL"):
        mine.setdefault(_number(r["order_number"]), dict(r))
    out = {"sheet": len(known), "found": 0, "same_total": 0, "other_total": 0, "missing": []}
    for n, o in known.items():
        m = mine.get(n)
        if not m:
            out["missing"].append({"order_number": n, "retailer": o["retailer"], "total": o["total"]})
            continue
        out["found"] += 1
        if o["total"] is not None and m["total"] is not None:
            out["same_total" if abs(o["total"] - m["total"]) < 0.01 else "other_total"] += 1
    return out


def sheet_emails(tabs):
    """Email rows the sheet holds with their text (tabs with From, Subject and Body columns), as Email objects,
    each with the sheet's own label (row Type or Kind, when it has one) in .label."""
    from .mail import Email
    out, seen = [], set()
    for name, rows in tabs.items():
        hi = next((i for i, r in enumerate(rows[:5]) if _find(r, "subject") is not None
                   and _find(r, "body", starts=True) is not None), None)
        if hi is None:
            continue
        header = rows[hi]
        subj, body, frm = _find(header, "subject"), _find(header, "body", starts=True), _find(header, "from", "sender")
        kind, mid, when = _find(header, "type", "kind"), _find(header, "message id"), _find(header, "date")
        for r in rows[hi + 1:]:
            cell = lambda i: ((r[i] if i is not None and i < len(r) else "") or "").strip()  # noqa: E731
            key = cell(mid) or (cell(subj), cell(frm), cell(when))
            if not cell(subj) or key in seen or cell(body).startswith("#ERROR"):
                continue
            seen.add(key)
            e = Email(str(key), cell(frm), cell(subj), "", cell(body), account="sheet")
            e.label = label_of(cell(kind)) if "raw" in name.lower() and "gmail" not in name.lower() else None
            out.append(e)
    return out


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2}


def score(tabs, llm=None, limit=None, misses=60):
    """How BotTrack reads the sheet's own emails, scored against the answers on the sheet's order tabs: for each
    email that names an order the sheet keeps, is the order number right, is the total the order's total (a
    confirmation) or left empty (any other email), is a cancel a cancel, do the items match. llm None scores the
    rules alone (no AI). Returns {"fields": {name: [right, scored]}, "emails": n, "misses": [...]}. Runs on this
    Mac; nothing is kept."""
    from types import SimpleNamespace
    from .extract import MONEY_VALUE, _normalize, cancel_signal, extract, find_order_number, shipping_notice
    from .stuck import _number
    orders = orders_of(tabs)
    fields = {k: [0, 0] for k in ("order number", "total", "status") + (("items",) if llm else ())}
    out, n, cut = [], 0, 0

    def mark(field, ok, e, want, got):
        fields[field][1] += 1
        fields[field][0] += bool(ok)
        if not ok and len(out) < misses:
            out.append({"field": field, "subject": e.subject[:120], "store": domain(e.sender), "want": want, "got": got})

    for e in sheet_emails(tabs):
        number = _number(find_order_number(e))
        known = orders.get(number)
        if known is None:
            continue
        if limit and n >= limit:
            break
        n += 1
        try:
            r = extract(llm, e) if llm else _normalize({"kind": "order"}, e)
        except Exception as err:  # the AI failing counts as a miss on every field
            r = {"kind": "error", "what": str(err)[:80]}
        mark("order number", _number(r.get("order_number")) == number, e, number, r.get("order_number"))
        notice = shipping_notice(e, e.label)
        want_total = None if notice else known["total"]
        got = r.get("total")
        if want_total is not None and not MONEY_VALUE.search(e.body):
            cut += 1  # the sheet kept only the start of this email, and no amount is in it: nothing to read
        else:
            mark("total", (got is None and want_total is None) or (got is not None and want_total is not None
                                                               and abs(got - want_total) < 0.01),
                 e, want_total, got)
        cancel = e.label == "cancelled" or (e.label is None and cancel_signal(e) == "cancelled")
        mark("status", (r.get("shipping_status") == "cancelled") == cancel, e,
             "cancelled" if cancel else "not cancelled", r.get("shipping_status"))
        if llm and known["items"] and not notice:
            want_words = _words(" ".join(i["name"] for i in items_of(known["items"])))
            got_words = _words(" ".join((i.get("name") or "") for i in r.get("items") or []))
            mark("items", len(want_words & got_words) * 2 >= min(len(want_words), 6), e, known["items"][:80],
                 ", ".join((i.get("name") or "")[:40] for i in r.get("items") or [])[:80])
    return {"fields": fields, "emails": n, "misses": out, "cut_short": cut}


# ---- subject shapes and rules ----

def shape(subject):
    """The subject with every number taken out, so one store's emails of one kind share it:
    "Sorry, we had to cancel order #123456." -> "sorry, we had to cancel order #<n>." """
    from .rulefields import INVISIBLE
    s = INVISIBLE.sub("", subject or "").lower()
    s = re.sub(r"\d+(?:[,.\-]\d+)*", "<n>", s)
    s = s.replace("’", "'")
    return re.sub(r"\s+", " ", s).strip()[:200]


def domain(sender):
    """The store's mail domain: the last two labels of the From address (orders@oe1.target.com -> target.com).
    An iCloud Hide My Email relay (orders_at_oe_target_com_xxx@icloud.com) gives the store behind it."""
    m = re.search(r"([\w.+-]+)@([\w-]+(?:\.[\w-]+)+)", sender or "")
    if not m:
        return ""
    local, host = m.group(1).lower(), m.group(2).lower()
    relay = re.match(r".+?_at_(.+?)_[a-z0-9]{6,}_[a-z0-9]{6,}$", local)
    if host in ("icloud.com", "privaterelay.appleid.com") and relay:
        host = relay.group(1).replace("_", ".")
    parts = host.split(".")
    two_level = len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net") and len(parts[-1]) == 2
    return ".".join(parts[-3:] if two_level else parts[-2:])


def learn(emails):
    """Rules: (store domain, subject shape) -> label, for shapes seen MIN_SEEN times or more with one label."""
    seen = defaultdict(Counter)
    for e in emails:
        d = domain(e["sender"])
        if d:
            seen[(d, shape(e["subject"]))][e["label"]] += 1
    rules = []
    for (d, s), labels in seen.items():
        if len(labels) == 1:
            label, n = labels.most_common(1)[0]
            if n >= MIN_SEEN:
                rules.append({"sender_domain": d, "shape": s, "label": label, "seen": n})
    return sorted(rules, key=lambda r: (r["sender_domain"], -r["seen"]))


def _bottrack_says(e):
    from .extract import cancel_signal
    said = cancel_signal(SimpleNamespace(subject=e["subject"], body=e["body"]))
    return said or "not a cancel"


def check(emails):
    """Where BotTrack's cancel reader and the sheet agree, per store and subject shape.

    Each row: store, shape, the sheet's label, what BotTrack says, how many emails, and whether they agree
    (BotTrack only says cancelled / refunded / not a cancel, so "order", "shipped", "partial" and "other" agree
    with "not a cancel")."""
    groups = defaultdict(Counter)
    for e in emails:
        groups[(domain(e["sender"]), shape(e["subject"]), e["label"])][_bottrack_says(e)] += 1
    out = []
    for (d, s, label), says in groups.items():
        for said, n in says.items():
            want = label if label in ("cancelled", "refunded") else "not a cancel"
            out.append({"sender_domain": d, "shape": s, "sheet": label, "bottrack": said, "n": n,
                        "agree": said == want})
    out.sort(key=lambda r: (r["agree"], -r["n"]))
    totals = {"emails": len(emails),
              "cancels": sum(1 for e in emails if e["label"] == "cancelled"),
              "cancels_caught": sum(r["n"] for r in out if r["sheet"] == "cancelled" and r["bottrack"] == "cancelled"),
              "false_cancels": sum(r["n"] for r in out if r["sheet"] not in ("cancelled", "refunded")
                                   and r["bottrack"] == "cancelled"),
              "disagree": sum(r["n"] for r in out if not r["agree"])}
    return out, totals


# ---- saving and using what was learned ----

def save(con, rules, cancelled, orders=None, senders=None):
    """Keep the rules, the cancelled order numbers and the sheet's orders on this Mac, then cancel the orders they
    explain and give saved orders the sheet's totals."""
    ensure(con)
    for d, c in (senders or {}).items():
        con.execute("INSERT INTO book_senders (sender_domain, category) VALUES (?,?)"
                    " ON CONFLICT (sender_domain) DO UPDATE SET category = excluded.category", (d, c))
    for n, o in (orders or {}).items():
        con.execute("INSERT INTO book_orders (order_number, retailer, total, items, status, card) VALUES (?,?,?,?,?,?)"
                    " ON CONFLICT (order_number) DO UPDATE SET retailer = excluded.retailer, total = excluded.total,"
                    " items = excluded.items, status = excluded.status, card = excluded.card",
                    (n, o["retailer"], o["total"], o["items"], o["status"], o["card"]))
        if o["status"] == "cancelled":
            cancelled = set(cancelled) | {n}
    for r in rules:
        con.execute("INSERT INTO book_rules (sender_domain, shape, label, seen) VALUES (?,?,?,?)"
                    " ON CONFLICT (sender_domain, shape) DO UPDATE SET label = excluded.label, seen = excluded.seen",
                    (r["sender_domain"], r["shape"], r["label"], r["seen"]))
    con.executemany("INSERT OR IGNORE INTO book_cancels (order_number) VALUES (?)", [(n,) for n in cancelled])
    con.commit()
    from . import cancels
    marked = cancels.reconcile(con) + apply_orders(con)
    logger.info("bookkeeping sheet: %d rule(s), %d cancelled order number(s) kept, %d order(s) newly cancelled",
                len(rules), len(cancelled), marked)
    return marked


def cancel_shapes(con):
    """{store domain: {subject shapes the sheet taught are cancels}}."""
    ensure(con)
    out = defaultdict(set)
    for r in con.execute("SELECT sender_domain, shape FROM book_rules WHERE label = 'cancelled'"):
        out[r["sender_domain"]].add(r["shape"])
    return out


def cancelled_numbers(con):
    ensure(con)
    return {r[0] for r in con.execute("SELECT order_number FROM book_cancels")}


def signals(con, orders):
    """{order id: SOURCE} for open orders the sheet says were cancelled: its order number is on the sheet's cancel
    list, or one of its emails has a subject shape the sheet taught is a cancel for that store."""
    from .stuck import _number
    numbers, shapes = cancelled_numbers(con), cancel_shapes(con)
    if not numbers and not shapes:
        return {}
    out, by_mid = {}, defaultdict(list)
    for o in orders:
        if numbers and len(_number(o["order_number"])) >= 5 and _number(o["order_number"]) in numbers:
            out[o["id"]] = SOURCE
        elif shapes:
            for mid in json.loads(o["message_ids"] or "[]"):
                by_mid[mid].append(o["id"])
    if by_mid:
        for mid, sender, subject in con.execute("SELECT message_id, sender, subject FROM emails"):
            if mid in by_mid and shape(subject) in shapes.get(domain(sender), ()):
                for oid in by_mid[mid]:
                    out.setdefault(oid, SOURCE)
    return out


def forget(con):
    ensure(con)
    con.execute("DELETE FROM book_rules")
    con.execute("DELETE FROM book_cancels")
    con.execute("DELETE FROM book_orders")
    con.execute("DELETE FROM book_senders")
    con.commit()


# ---- page ----

def _con():
    from . import db
    con = db.connect(current_app.config.get("DB_PATH"))
    ensure(con)
    return con


def _counts(con):
    return {"rules": con.execute("SELECT COUNT(*) FROM book_rules").fetchone()[0],
            "cancels": con.execute("SELECT COUNT(*) FROM book_cancels").fetchone()[0],
            "orders": con.execute("SELECT COUNT(*) FROM book_orders").fetchone()[0],
            "senders": con.execute("SELECT COUNT(*) FROM book_senders").fetchone()[0]}


@bp.get("/training/sheet")
def page():
    con = _con()
    have = _counts(con)
    return render_template("training_sheet.html", have=have, report=None, min_seen=MIN_SEEN,
                           compared=compare(con) if have["orders"] else None)


@bp.post("/training/sheet")
def upload():
    f = request.files.get("sheet")
    if not f or not f.filename:
        flash("Pick your bookkeeping sheet first (.xlsx or .csv).")
        return redirect("/training/sheet")
    try:
        tabs = read_file(f.read(), f.filename)
        emails, cancelled = emails_and_cancels(tabs)
        orders = orders_of(tabs)
        senders = senders_of(tabs)
        scored = score(tabs) if orders else None
    except BadFile as e:
        flash(str(e))
        return redirect("/training/sheet")
    if not emails and not cancelled and not orders and not senders:
        flash("No tab in that file has a Subject column with a Type or Kind column, or an Order number column "
              "with a Type column. See the note on this page for what the sheet needs.")
        return redirect("/training/sheet")
    rows, totals = check(emails)
    rules = learn(emails)
    con, marked = _con(), None
    if request.form.get("save"):
        marked = save(con, rules, cancelled, orders, senders)
    logger.info("bookkeeping sheet read: %d email row(s), %d cancelled order number(s), %d order(s)", len(emails),
                len(cancelled), len(orders))
    return render_template("training_sheet.html", have=_counts(con), min_seen=MIN_SEEN,
                           compared=compare(con, orders) if orders else None, scored=scored,
                           report={"rows": rows[:300], "totals": totals, "rules": rules, "orders": len(orders),
                                   "cancelled": len(cancelled), "saved": request.form.get("save"), "marked": marked})


@bp.post("/training/sheet/forget")
def forget_route():
    forget(_con())
    flash("Forgot everything learned from your bookkeeping sheet. Orders it cancelled stay cancelled until "
          "you change them.")
    return redirect("/training/sheet")


def main(argv=None):
    p = argparse.ArgumentParser(description="Check BotTrack's cancel reader against your bookkeeping sheet and "
                                            "learn from it.")
    p.add_argument("sheet", help=".xlsx or .csv download of the sheet")
    p.add_argument("--save", action="store_true", help="keep the rules and cancels in BotTrack's database")
    p.add_argument("--db", default=None, help="database file (default: BotTrack's)")
    p.add_argument("--score", action="store_true", help="score BotTrack's reader on the sheet's own emails")
    p.add_argument("--ai", type=int, default=0, help="with --score: also read this many emails with the AI")
    a = p.parse_args(argv)
    with open(a.sheet, "rb") as fh:
        tabs = read_file(fh.read(), a.sheet)
    emails, cancelled = emails_and_cancels(tabs)
    orders, senders = orders_of(tabs), senders_of(tabs)
    rows, t = check(emails)
    print(f"{t['emails']} email rows; the sheet calls {t['cancels']} of them cancels.")
    print(f"BotTrack's cancel reader catches {t['cancels_caught']} of those, and calls {t['false_cancels']} "
          f"non-cancels a cancel.")
    for r in rows:
        if not r["agree"]:
            print(f"  DISAGREE x{r['n']}: {r['sender_domain'] or '?'} \"{r['shape']}\" sheet={r['sheet']} "
                  f"bottrack={r['bottrack']}")
    rules = learn(emails)
    print(f"{len(rules)} subject rule(s) learned (seen {MIN_SEEN}+ times with one label); "
          f"{len(cancelled)} cancelled order number(s).")
    if a.score:
        _print_score("rules only", score(tabs))
        if a.ai:
            from .config import Config
            from .llm import from_config
            _print_score(f"with the AI ({a.ai} emails)", score(tabs, from_config(Config.from_env()), limit=a.ai))
        return
    from . import db
    con = db.connect(a.db)
    ensure(con)
    c = compare(con, orders)
    print(f"{c['sheet']} orders on the sheet: BotTrack has {c['found']}, {c['same_total']} with the same total, "
          f"{c['other_total']} with another total, {len(c['missing'])} not found yet.")
    if a.save:
        print(f"{save(con, rules, cancelled, orders, senders)} order(s) changed to match the sheet.")


def _print_score(title, s):
    print(f"{title}: {s['emails']} emails that name an order on the sheet")
    for k, (right, n) in s["fields"].items():
        print(f"  {k:<13} {right}/{n}" + (f"  ({100 * right // n}%)" if n else ""))
    for m in s["misses"]:
        print(f"  MISS {m['field']}: {m['store']} \"{m['subject']}\" want={m['want']} got={m['got']}")


if __name__ == "__main__":
    main()
