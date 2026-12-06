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

def save(con, rules, cancelled):
    """Keep the rules and the cancelled order numbers on this Mac, then cancel the orders they explain."""
    ensure(con)
    for r in rules:
        con.execute("INSERT INTO book_rules (sender_domain, shape, label, seen) VALUES (?,?,?,?)"
                    " ON CONFLICT (sender_domain, shape) DO UPDATE SET label = excluded.label, seen = excluded.seen",
                    (r["sender_domain"], r["shape"], r["label"], r["seen"]))
    con.executemany("INSERT OR IGNORE INTO book_cancels (order_number) VALUES (?)", [(n,) for n in cancelled])
    con.commit()
    from . import cancels
    marked = cancels.reconcile(con)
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
    con.commit()


# ---- page ----

def _con():
    from . import db
    con = db.connect(current_app.config.get("DB_PATH"))
    ensure(con)
    return con


def _counts(con):
    return {"rules": con.execute("SELECT COUNT(*) FROM book_rules").fetchone()[0],
            "cancels": con.execute("SELECT COUNT(*) FROM book_cancels").fetchone()[0]}


@bp.get("/training/sheet")
def page():
    con = _con()
    return render_template("training_sheet.html", have=_counts(con), report=None, min_seen=MIN_SEEN)


@bp.post("/training/sheet")
def upload():
    f = request.files.get("sheet")
    if not f or not f.filename:
        flash("Pick your bookkeeping sheet first (.xlsx or .csv).")
        return redirect("/training/sheet")
    try:
        emails, cancelled = emails_and_cancels(read_file(f.read(), f.filename))
    except BadFile as e:
        flash(str(e))
        return redirect("/training/sheet")
    if not emails and not cancelled:
        flash("No tab in that file has a Subject column with a Type or Kind column, or an Order number column "
              "with a Type column. See the note on this page for what the sheet needs.")
        return redirect("/training/sheet")
    rows, totals = check(emails)
    rules = learn(emails)
    con, marked = _con(), None
    if request.form.get("save"):
        marked = save(con, rules, cancelled)
    logger.info("bookkeeping sheet read: %d email row(s), %d cancelled order number(s)", len(emails), len(cancelled))
    return render_template("training_sheet.html", have=_counts(con), min_seen=MIN_SEEN,
                           report={"rows": rows[:300], "totals": totals, "rules": rules,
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
    a = p.parse_args(argv)
    with open(a.sheet, "rb") as fh:
        emails, cancelled = emails_and_cancels(read_file(fh.read(), a.sheet))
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
    if a.save:
        from . import db
        print(f"{save(db.connect(a.db), rules, cancelled)} order(s) newly cancelled.")


if __name__ == "__main__":
    main()
