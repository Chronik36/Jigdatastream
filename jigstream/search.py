"""Search everywhere: the box in the top bar (or ⌘K / Ctrl+K) finds pages and settings, plus your own data
(orders, raffle wins, expenses, store accounts, bot profiles), and opens what you tap.

Everything is read on this computer from BotTrack's own database. Results show only what a row is (store, product,
date, status), never the address or email it matched on, so the list is safe to have on screen.
"""
import json
import re

from flask import Blueprint, current_app, jsonify, request

from . import db

bp = Blueprint("search", __name__)

LIMIT = 6  # rows per kind of data

# (label, path, where it lives, extra words people may type). Keep in step with the sidebar in base.html.
PAGES = [
    ("Dashboard", "/", "Overview", "home overview summary"),
    ("Orders", "/orders", "Tracking", "purchases checkouts order numbers"),
    ("Every order", "/orders?day=all", "Orders", "all orders list"),
    ("Orders for someone else", "/others", "Orders", "friends others for other people"),
    ("Market value", "/market", "Tracking", "worth resale price value pricecharting tcgplayer ebay sold"),
    ("Shipping", "/tracking", "Tracking", "packages tracking delivery carrier ups usps fedex arrives"),
    ("Base addresses", "/bases", "Tracking", "bases houses jig addresses"),
    ("Wrong address check", "/address", "Tracking", "address problems shipped wrong"),
    ("Inbox", "/inbox", "Tracking", "emails mail gmail labels"),
    ("Inbox cleanup", "/cleanup", "Tracking", "unsubscribe newsletters mailing lists ads promotions clean up trash delete gmail declutter"),
    ("Financials", "/financials", "Tracking", "money expenses bank books charges spend costs receipts botting"),
    ("Charges", "/bank", "Financials", "bank card charges statements plaid refunds export csv match split not business remove"),
    ("Expenses", "/expenses/ledger", "Financials", "receipts charges list ledger remove delete"),
    ("Expenses: Check one by one", "/expenses/review", "Financials", "review go through check"),
    ("Expenses: Recurring", "/expenses/recurring", "Financials", "subscriptions renewals monthly repeats"),
    ("Expenses: Budget", "/expenses/budget", "Financials", "budget month limit"),
    ("Profit goal", "/expenses/profit", "Financials", "profit sales sold ebay stockx payouts"),
    ("In person", "/expenses/in-person", "Financials", "in store cash buys sales"),
    ("Spend", "/spend", "Financials", "spending money totals"),
    ("Removed for good", "/bank#removed", "Financials", "removed deleted bring back restore"),
    ("Books: Bring in a workbook", "/books#b-import", "Financials", "import bookkeeping sheet spreadsheet xlsx csv inventory sales"),
    ("Books: Quick add", "/books/quick", "Financials", "cash sale venmo buyer charge phone add fast"),
    ("Books", "/books", "Financials", "bookkeeping owner money contribution draw capital inventory lots deposits excel export preparer taxes"),
    ("Imports", "/imports", "Tracking", "import files csv"),
    ("Training", "/training", "Tracking", "teach ai model learn"),
    ("Things to train", "/train", "Training", "teach webhooks"),
    ("Resale words", "/training/resale", "Training", "pokemon one piece needoh products"),
    ("Shared learning", "/training/share", "Training", "lessons share"),
    ("Go through review", "/review", "Training", "review check"),
    ("Drops", "/drop", "Bot tools", "checkouts webhooks discord valor stellar hayha polar declines"),
    ("Card check", "/drop/cards", "Drops", "cards charges refunds"),
    ("Profiles", "/profiles", "Bot tools", "bot profiles jig billing shipping"),
    ("Cards", "/cards", "Bot tools", "credit cards vcc wallet"),
    ("Card locks", "/cards/locks", "Cards", "lock unlock vcc"),
    ("Accounts", "/accounts", "Bot tools", "store accounts logins target walmart"),
    ("Browsers", "/browsers", "Bot tools", "browser sessions"),
    ("Emails", "/emails", "Bot tools", "email list catchall"),
    ("Proxies", "/proxies", "Bot tools", "proxy speed test residential isp providers"),
    ("Keywords", "/keywords", "Bot tools", "keyword finder skus"),
    ("Products", "/products", "Bot tools", "research resale profit"),
    ("In-store stock", "/stock", "Bot tools", "stock target best buy in store"),
    ("Raffle wins", "/raffles", "Bot tools", "raffle draw won wins target"),
    ("Other raffle wins", "/raffle-wins", "Bot tools", "raffle lottery drawing chance to buy won wins bandai any store"),
    ("Valor → Polar", "/convert", "Bot tools", "convert sessions valor polar converter"),
    ("Manual", "/manual", "BotTrack", "help how to guide"),
    ("Logs", "/logs", "BotTrack", "log errors"),
    ("Send logs to developer", "/logs/send", "BotTrack", "report bug send logs"),
    ("Setup", "/setup", "BotTrack", "settings preferences"),
    ("Updates", "/setup#updates", "Setup", "update new version install"),
    ("Email inboxes", "/setup#inboxes", "Setup", "add inbox gmail outlook yahoo icloud app password"),
    ("Live package tracking", "/setup#tracking", "Setup", "carrier keys tracking"),
    ("Discord bot checkouts", "/setup#discord", "Setup", "discord token channels webhooks"),
    ("Backups", "/setup#backups", "Setup", "backup restore"),
    ("Move to a new computer", "/setup#move", "Setup", "export import transfer new mac"),
    ("Account keys", "/keys", "Setup", "license keys access"),
    ("Key requests", "/keys/requests", "Setup", "allow ignore access requests license"),
    ("Storage", "/setup#storage", "Setup", "disk space free up"),
    ("Start fresh", "/fresh", "Setup", "clear reset resync wipe read again start over accuracy"),
    ("Your other computers", "/setup#computers", "Setup", "windows pc sync link"),
    ("Phone access", "/setup#phone", "Setup", "phone qr code pair connect iphone android"),
    ("Training mode", "/setup#training", "Setup", "training mode"),
    ("AI model", "/setup#model", "Setup", "local ai model ollama mlx qwen"),
    ("Compare models", "/setup#compare", "Setup", "ai model qwen 8b 14b switch"),
    ("FileVault", "/filevault", "Setup", "security disk encryption"),
    ("Phone app", "/m/app", "BotTrack", "phone android iphone qr pair updates"),
]

WORD = re.compile(r"\S+")
TOKEN = re.compile(r"[^\W_]+")


def _words(q):
    return [w.lower() for w in WORD.findall(q or "")][:6]


def _visible(path, on_phone):
    if not on_phone:
        return path != "/m/app"
    from .mobile import PHONE_ALLOWED_PAGES, PHONE_BLOCKED
    path = path.split("#")[0]
    return path in PHONE_ALLOWED_PAGES or not path.startswith(PHONE_BLOCKED)


def pages(q, on_phone=False, limit=8):
    """Pages and settings whose name (or the words people use for them) has every word typed."""
    words = TOKEN.findall((q or "").lower())[:6]
    if not words:
        return []
    found = []
    for label, path, where, extra in PAGES:
        if not _visible(path, on_phone):
            continue
        name, hay = label.lower(), TOKEN.findall(f"{label} {where} {extra}".lower())
        # each word typed starts a word of the page's (so "sto" finds Storage and In-store stock, not StockX)
        if not all(any(h.startswith(w) for h in hay) for w in words):
            continue
        # The page's own name first: starts with what you typed, then has it, then only the extra words do.
        own = TOKEN.findall(name)
        score = 0 if name.startswith(words[0]) else 1 if all(any(h.startswith(w) for h in own) for w in words) else 2
        found.append((score, len(label), {"kind": "page", "title": label, "sub": where, "url": path}))
    found.sort(key=lambda f: (f[0], f[1]))
    return [f[2] for f in found[:limit]]


def _has_table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()


def _columns(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _match(con, table, fields, words, order, limit=LIMIT, where=""):
    """Rows of table where every word is in one of fields (any case)."""
    have = _columns(con, table)
    fields = [f for f in fields if f in have]
    if not fields or not words:
        return []
    blob = "lower(" + " || ' ' || ".join(f"COALESCE({f}, '')" for f in fields) + ")"
    cond = " AND ".join(f"{blob} LIKE ? ESCAPE '\\'" for _ in words)
    args = ["%" + re.sub(r"([%_\\])", r"\\\1", w) + "%" for w in words]
    sql = f"SELECT * FROM {table} WHERE {cond}{' AND ' + where if where else ''} ORDER BY {order} LIMIT {int(limit)}"
    return con.execute(sql, args).fetchall()


def _hit(row, fields, words):
    """Which field (by its plain name) a word was found in, for the 'matched' hint."""
    for col, name in fields:
        v = str(row[col] or "").lower() if col in row.keys() else ""
        if v and any(w in v for w in words):
            return name
    return ""


def _status(s):
    s = s or "unknown"
    from .app import STATUS_LABELS
    return STATUS_LABELS.get(s, s.replace("_", " ").capitalize())


def _item_names(text):
    try:
        items = json.loads(text or "[]")
    except ValueError:
        return []
    return [(i.get("name") or "").strip() for i in items if isinstance(i, dict) and (i.get("name") or "").strip()]


ORDER_FIELDS = ["retailer", "order_number", "items", "tracking_number", "carrier", "shipping_name", "recipient_email",
                "shipping_address", "for_other"]
# Fields not shown in the result: say which one matched, without showing the value.
ORDER_HIDDEN = [("tracking_number", "tracking"), ("shipping_name", "ship-to name"), ("shipping_address", "ship-to address"),
                ("recipient_email", "email"), ("for_other", "for someone else")]


def orders(con, words):
    if not _has_table(con, "tracked_orders"):
        return []
    out = []
    rows = _match(con, "tracked_orders", ORDER_FIELDS, words, "COALESCE(order_date, last_email_date) DESC", LIMIT + 1)
    for r in rows[:LIMIT]:
        names = _item_names(r["items"])
        title = names[0] if names else (r["retailer"] or "Order")
        if len(names) > 1:
            title += f" +{len(names) - 1} more"
        bits = [r["retailer"] if names else "", ("#" + r["order_number"]) if r["order_number"] else "",
                (r["order_date"] or r["last_email_date"] or "")[:10]]
        hit = _hit(r, ORDER_HIDDEN, words)
        out.append({"kind": "order", "id": r["id"], "title": title, "sub": " · ".join(b for b in bits if b),
                    "status": _status(r["shipping_status"]), "hit": hit, "url": f"/orders#sheet-{r['id']}"})
    if len(rows) > LIMIT:  # the Orders page, filtered to the same words, shows the rest
        out.append({"kind": "more", "title": "See every match on Orders", "sub": "", "status": "", "hit": "",
                    "url": "/orders?q=" + _quote(" ".join(words))})
    return out


def raffle_wins(con, words):
    if not _has_table(con, "raffle_wins"):
        return []
    out = []
    for r in _match(con, "raffle_wins", ["product", "account", "inbox", "first_name", "order_number", "tcin", "type"],
                    words, "received DESC"):
        status = "Bought" if r["bought"] else "To buy"
        hit = _hit(r, [("account", "account"), ("inbox", "inbox"), ("first_name", "name"), ("order_number", "order #")], words)
        out.append({"kind": "win", "id": r["id"], "title": r["product"] or "Raffle win",
                    "sub": " · ".join(b for b in ("Won " + (r["received"] or "")[:10] if r["received"] else "", r["type"]) if b),
                    "status": status, "hit": hit, "url": f"/raffles?win={r['id']}"})
    return out


def other_wins(con, words):
    if not _has_table(con, "other_wins"):
        return []
    out = []
    for r in _match(con, "other_wins", ["product", "store", "account", "subject", "order_number"], words, "received DESC",
                    where="verdict <> 'no'"):
        status = "To check" if r["verdict"] == "check" else "Bought" if (r["bought"] or r["order_id"]) else "Won"
        hit = _hit(r, [("account", "account"), ("subject", "subject"), ("order_number", "order #")], words)
        out.append({"kind": "win", "id": r["id"], "title": r["product"] or "Raffle win",
                    "sub": " · ".join(b for b in (r["store"], "Won " + (r["received"] or "")[:10] if r["received"] else "") if b),
                    "status": status, "hit": hit, "url": f"/raffle-wins?win={r['id']}"})
    return out


def expenses(con, words):
    if not _has_table(con, "expenses"):
        return []
    out = []
    for r in _match(con, "expenses", ["vendor", "category", "description", "order_number", "billing_period"],
                    words, "date DESC"):
        amount = f"${r['amount']:,.2f}" if r["amount"] is not None else ""
        cat = (r["category"] or "").replace("_", " ").capitalize()
        out.append({"kind": "expense", "id": r["id"], "title": r["vendor"] or r["description"] or "Expense",
                    "sub": " · ".join(b for b in (cat, (r["date"] or "")[:10]) if b), "status": amount,
                    "hit": _hit(r, [("order_number", "order #"), ("description", "description")], words),
                    "url": f"/expenses/ledger?open={r['id']}"})
    return out


def accounts(con, words):
    if not _has_table(con, "store_accounts"):
        return []
    out = []
    for r in _match(con, "store_accounts", ["site", "email", "username", "notes", "status"], words, "site, email"):
        out.append({"kind": "account", "id": r["id"], "title": r["site"] or "Account",
                    "sub": (r["status"] or "active").capitalize(), "status": "",
                    "hit": _hit(r, [("email", "email"), ("username", "username"), ("notes", "notes")], words),
                    "url": "/accounts?q=" + _quote(r["email"] or r["username"] or r["site"] or "")})
    return out


def profiles(con, words):
    if not _has_table(con, "profiles"):
        return []
    out = []
    for r in _match(con, "profiles", ["name", "bot", "group_name", "first_name", "last_name", "email", "ship_address1",
                                      "ship_city", "ship_state", "ship_zip", "card_last4"], words, "lower(name)"):
        hit = _hit(r, [("first_name", "name"), ("last_name", "name"), ("email", "email"), ("ship_address1", "address"),
                       ("ship_city", "city"), ("ship_zip", "zip"), ("card_last4", "card")], words)
        out.append({"kind": "profile", "id": r["name"], "title": r["name"],
                    "sub": " · ".join(b for b in (r["bot"], r["group_name"]) if b) or "Profile", "status": "",
                    "hit": hit, "url": "/profiles?edit=" + _quote(r["name"])})
    return out


def _quote(s):
    from urllib.parse import quote
    return quote(s or "", safe="")


GROUPS = [("Orders", orders), ("Raffle wins", raffle_wins), ("Other raffle wins", other_wins), ("Expenses", expenses), ("Accounts", accounts),
          ("Profiles", profiles)]


def find(con, q, on_phone=False):
    """Everything that matches q, as [(group name, [result, ...]), ...] with empty groups left out."""
    words = _words(q)
    if not words:
        return []
    out = []
    found = pages(q, on_phone)
    if found:
        out.append(("Pages & settings", found))
    for name, fn in GROUPS:
        try:
            rows = fn(con, words)
        except Exception:  # one kind of data failing (an old database, a missing column) never stops the rest
            current_app.logger.exception("search: %s failed", name)
            rows = []
        if rows:
            out.append((name, rows))
    return out


@bp.get("/search/find")
def find_route():
    from .mobile import from_this_mac
    q = (request.args.get("q") or "")[:120]
    groups = find(db.connect(current_app.config["DB_PATH"]), q, on_phone=not from_this_mac())
    return jsonify({"q": q, "groups": [{"name": n, "items": rows} for n, rows in groups]})
