"""Target drawing (raffle) wins: find every "You were selected in the drawing!" email in your inboxes, and list
each win by the account it was sent to and the kind of product, with a Bought box so the ones still to buy stand
out before their deadline.

Target sends these from an iCloud Hide My Email relay ("Target" <orders_at_oe1_target_com_<id>@icloud.com>) to the
hidden address of the account that won, so the To address says which account it was.

Read-only over IMAP (All Mail, which holds the Raffle Wins label, and Spam) of the inboxes set up in BotTrack,
signed in with their app passwords. Page: /raffles (Bot tools > Raffle wins).
"""
import csv
import hashlib
import email
import imaplib
import io
import logging
import re
import threading
import time
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin

from . import db, tracknum
from .mail import ADDRESS, _close, _parts, _quote, connect, folders, generic_search, html_to_text, is_gmail, original_recipients

logger = logging.getLogger("jigstream.rafflewins")

SENDER_MARK = "orders_at_oe1_target_com"  # the relay address has a random id after this
SUBJECT = re.compile(r"selected in the drawing", re.I)
# Gmail search: the subject anywhere, plus anything you filed under the Raffle Wins label.
QUERY = '{subject:"selected in the drawing" label:raffle-wins}'


# ---------------------------------------------------------------------------------------------------------------
# Reading one email

class _Html(HTMLParser):
    """Image alt texts and links (href + text) of an email."""

    def __init__(self):
        super().__init__()
        self.alts, self.links, self._a = [], [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "img" and (a.get("alt") or a.get("title")):
            self.alts.append(_clean(a.get("alt") or a.get("title")))
            if self._a is not None:
                self._a[1].append(_clean(a.get("alt") or a.get("title")))
        elif tag == "a":
            self._a = [a.get("href") or "", []]

    def handle_data(self, data):
        if self._a is not None:
            self._a[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._a is not None:
            self.links.append((self._a[0], _clean(" ".join(self._a[1]))))
            self._a = None


def _clean(text):
    return re.sub(r"\s+", " ", unescape(text or "").replace("\xa0", " ")).strip()


ELLIPSIS = re.compile(r"\s*(\.\.\.|…)\s*$")
GREETING = re.compile(r"\bHi,?\s+([^\s,!.<>|]{1,40})", re.I)
DEADLINE = re.compile(r"You have until\s+(.+?)\s+to complete your purchase", re.I | re.S)
TCIN = re.compile(r"/A-(\d{6,10})\b")
SLUG = re.compile(r"target\.com/p/([a-z0-9-]{8,})/-/A-\d+", re.I)
NOT_TITLE = re.compile(r"^(target|shop now|view|logo|bullseye|.*\b(logo|icon|app store|google play)\b.*)$", re.I)


def _hrefs(links):
    """Every link, decoded once and twice (Target's click-tracking links carry the real one URL-encoded)."""
    for href, text in links:
        once = unquote(href)
        yield once, text
        yield unquote(once), text


def _slug_title(slug):
    words = re.sub(r"\bpok-mon\b", "pokémon", slug.lower()).split("-")
    return " ".join(w if w in ("and", "of", "the", "&") else (w.upper() if w in ("etb", "tcg", "uno") else w.capitalize())
                    for w in words if w)


def _same_start(short, full):
    """Does full start with the truncated title short (ignoring case, accents and punctuation)?"""
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower().replace("é", "e"))
    a, b = norm(ELLIPSIS.sub("", short)), norm(full)
    return bool(a) and len(b) > len(a) and b.startswith(a)


def product_of(html, text):
    """(title, is it the full title, TCIN or "") from an email's HTML and text. The visible title is cut short
    ("Pokémon Trading Card Game: 30t..."); the full one is often in the picture's alt text or the Shop now link."""
    p = _Html()
    try:
        p.feed(html or "")
    except Exception:
        pass
    lines = [_clean(l) for l in (text or "").splitlines()]
    short = next((l for l in lines if ELLIPSIS.search(l) and re.search(r"[A-Za-z]{2}", l) and len(l) < 200), "")
    tcin, slug = "", ""
    for href, _ in _hrefs(p.links):
        tcin = tcin or (TCIN.search(href).group(1) if TCIN.search(href) else "")
        slug = slug or (SLUG.search(href).group(1) if SLUG.search(href) else "")
    texts = [t for t in p.alts + [t for _, t in p.links] if t and not NOT_TITLE.match(t) and len(t) < 300]
    return _title(short, texts, slug) + (tcin, shop_link(p.links, short))


def _title(short, texts, slug):
    if short:
        for t in texts:
            if _same_start(short, t) and not ELLIPSIS.search(t):
                return t, True
        if slug and _same_start(short, _slug_title(slug)):
            return _slug_title(slug), True
        return ELLIPSIS.sub("…", short), False
    full = [t for t in texts if not ELLIPSIS.search(t) and len(t.split()) >= 3]
    if full:
        return max(full, key=len), True
    if slug:
        return _slug_title(slug), True
    return "", False


SHOP = re.compile(r"\b(shop now|buy now|complete (your )?purchase|check ?out now|view item|view product)\b", re.I)
NEVER_FOLLOW = re.compile(r"unsubscribe|optout|opt-out|preferences|privacy|manage|account|help|terms", re.I)


def shop_link(links, short=""):
    """The link to the product (Shop now, or the one on its picture or title); never unsubscribe or account links."""
    picks = [h for h, t in links if SHOP.search(t)] + [h for h, t in links if short and t and _same_start(short, t + "x")]
    picks += [h for h, t in links if short and t and ELLIPSIS.sub("", short).lower() in t.lower()]
    for h in picks:
        if h.startswith("https://") and not NEVER_FOLLOW.search(unquote(h)):
            return h[:2000]
    return ""


def _central_offset(day):
    """US Central time's offset on a date: -5 h from the second Sunday of March to the first Sunday of November."""
    def nth_sunday(month, n):
        d = datetime(day.year, month, 1)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    return -5 if nth_sunday(3, 2) <= day < nth_sunday(11, 1) else -6


TIME_ZONES = {"ct": None, "cst": -6, "cdt": -5, "et": -5, "est": -5, "edt": -4, "pt": -8, "pst": -8, "pdt": -7,
              "mt": -7, "mst": -7, "mdt": -6}


def parse_deadline(text, received=None):
    """"Dec 5 at 10am CT" -> an aware datetime, or None. The year comes from when the email arrived."""
    m = re.search(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})?\s*(?:at\s+)?"
                  r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\s*([A-Za-z]{2,3})?", text or "", re.I)
    if not m:
        return None
    mon, day, year, hour, minute, ap, tz = m.groups()
    try:
        month = datetime.strptime(mon[:3].title(), "%b").month
    except ValueError:
        return None
    base = received or datetime.now(timezone.utc)
    hour = int(hour) % 12 + (12 if ap.lower() == "p" else 0)
    try:
        naive = datetime(int(year or base.year), month, int(day), hour, int(minute or 0))
    except ValueError:
        return None
    if not year and naive < base.replace(tzinfo=None) - timedelta(days=60):
        naive = naive.replace(year=naive.year + 1)  # a December win with a January deadline
    zone = (tz or "ct").lower()
    offset = TIME_ZONES.get(zone, None) if zone in TIME_ZONES else None
    if offset is None:
        offset = _central_offset(naive)
    return naive.replace(tzinfo=timezone(timedelta(hours=offset)))


def is_win(sender, subject):
    """A Target drawing win: the subject, from Target's relay (or any sender named Target)."""
    s = (sender or "").lower()
    return bool(SUBJECT.search(subject or "")) and (SENDER_MARK in s or "target" in s)


def account_of(msg):
    """The address the win was sent to: To first (Hide My Email keeps the hidden address there)."""
    for a in ADDRESS.findall(str(msg["To"] or "")):
        return a.lower()
    found = original_recipients(msg)
    return found.split(", ")[0] if found else ""


def parse_win(raw, inbox=""):
    """A win dict from a raw email, or None when it isn't a Target drawing win."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    sender, subject = str(msg["From"] or ""), str(msg["Subject"] or "")
    if not is_win(sender, subject):
        return None
    received = None
    if msg["Date"]:
        try:
            received = parsedate_to_datetime(str(msg["Date"]))
        except (TypeError, ValueError):
            pass
    html, plain = _parts(msg)
    text = html_to_text(html) if html else (plain or "")
    product, full, tcin, link = product_of(html, text)
    name = GREETING.search(text)
    dl = DEADLINE.search(text)
    deadline_text = _clean(dl.group(1)) if dl else ""
    deadline = parse_deadline(deadline_text, received)
    line, kind = product_type(product)
    return {
        "message_id": str(msg["Message-ID"] or "").strip() or f"<{inbox}:{subject}:{msg['Date']}>",
        "account": account_of(msg), "inbox": inbox, "first_name": name.group(1).strip() if name else "",
        "product": product, "product_full": int(full), "tcin": tcin, "shop_link": link,
        "line": line, "kind": kind, "type": " ".join(x for x in (line, kind) if x) or "Unknown",
        "deadline_text": deadline_text, "deadline": deadline.isoformat() if deadline else "",
        "received": received.isoformat() if received else "",
    }


# ---------------------------------------------------------------------------------------------------------------
# Product type

KINDS = [  # first match wins, so the longer names come first
    (r"elite trainer box|\betb\b", "ETB"),
    (r"booster bundle", "Booster Bundle"),
    (r"booster (box|display)", "Booster Box"),
    (r"ultra[- ]premium collection|\bupc\b", "Ultra-Premium Collection"),
    (r"super[- ]premium collection", "Super-Premium Collection"),
    (r"premium collection", "Premium Collection"),
    (r"build (&|and) battle", "Build & Battle"),
    (r"poster collection", "Poster Collection"),
    (r"binder collection", "Binder Collection"),
    (r"mini[- ]tin", "Mini Tin"),
    (r"\btin\b", "Tin"),
    (r"blister|checklane", "Blister"),
    (r"sleeved booster|booster pack", "Booster Pack"),
    (r"collection|\bbox\b", "Collection"),
    (r"\buno\b", "UNO"),
]
_PREFIX = re.compile(r"^\s*(pok[eé]mon\s*)?(trading card game|tcg)\s*[:\-–—]?\s*", re.I)
_ERA = re.compile(r"^\s*(scarlet\s*(&|and)?\s*violet|sword\s*(&|and)?\s*shield|sun\s*(&|and)?\s*moon|mega evolution)"
                  r"(\s*(series|base set))?\s*([:\-–—]|\s(?=\S))\s*", re.I)


def product_type(title):
    """(product line, kind) from a title: "Pokémon TCG: Scarlet & Violet—Destined Rivals Elite Trainer Box" ->
    ("Destined Rivals", "ETB"). Either can be "" when the (cut short) title doesn't say."""
    t = ELLIPSIS.sub("", title or "")
    kind, at = "", len(t)
    for pattern, label in KINDS:
        m = re.search(pattern, t, re.I)
        if m:
            kind, at = label, m.start()
            break
    line = _ERA.sub("", _PREFIX.sub("", t[:at]))
    line = re.sub(r"\b(pok[eé]mon|tcg|trading card game|the)\b", " ", line, flags=re.I) if kind == "UNO" else line
    line = re.sub(r"\s+", " ", line).strip(" -–—:,&")
    return line, kind


# ---------------------------------------------------------------------------------------------------------------
# Saving wins (keeps your Bought marks across scans)

def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS raffle_wins (
            id INTEGER PRIMARY KEY,
            message_id TEXT UNIQUE NOT NULL,
            account TEXT NOT NULL DEFAULT '', inbox TEXT NOT NULL DEFAULT '', first_name TEXT NOT NULL DEFAULT '',
            product TEXT NOT NULL DEFAULT '', product_full INTEGER NOT NULL DEFAULT 0, tcin TEXT NOT NULL DEFAULT '',
            line TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT '',
            deadline_text TEXT NOT NULL DEFAULT '', deadline TEXT NOT NULL DEFAULT '', received TEXT NOT NULL DEFAULT '',
            bought INTEGER NOT NULL DEFAULT 0, bought_at TEXT NOT NULL DEFAULT '', type_by_hand INTEGER NOT NULL DEFAULT 0
        );
    """)
    have = {r[1] for r in con.execute("PRAGMA table_info(raffle_wins)")}
    for col, decl in NEW_COLUMNS:
        if col not in have:
            con.execute(f"ALTER TABLE raffle_wins ADD COLUMN {col} {decl}")


NEW_COLUMNS = [("shop_link", "TEXT NOT NULL DEFAULT ''"), ("product_by_hand", "INTEGER NOT NULL DEFAULT 0"),
               ("order_id", "INTEGER"), ("order_number", "TEXT NOT NULL DEFAULT ''"),
               ("order_status", "TEXT NOT NULL DEFAULT ''"), ("order_by_hand", "INTEGER NOT NULL DEFAULT 0"),
               ("link_checked", "INTEGER NOT NULL DEFAULT 0"),
               # the bot's own "Successful Checkout" webhook for this win (Drops), when the order email isn't in yet
               ("checkout_id", "INTEGER"), ("checkout_bot", "TEXT NOT NULL DEFAULT ''")]


def ensure(con):
    db.setup_once(con, "raffle_wins2", setup)
    return con


def save(con, wins):
    """Add new wins and refresh found ones, never touching Bought or a type you set by hand. Returns how many were new."""
    ensure(con)
    new = 0
    for w in wins:
        cur = con.execute("INSERT OR IGNORE INTO raffle_wins (message_id, account, inbox, first_name, product, product_full,"
                          " tcin, line, kind, type, deadline_text, deadline, received, shop_link)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (w["message_id"], w["account"], w["inbox"], w["first_name"], w["product"], w["product_full"],
                           w["tcin"], w["line"], w["kind"], w["type"], w["deadline_text"], w["deadline"], w["received"],
                           w.get("shop_link", "")))
        if cur.rowcount:
            new += 1
            continue
        con.execute("UPDATE raffle_wins SET account=?, first_name=?, deadline_text=?, deadline=?, received=?,"
                    " shop_link=?, tcin=CASE WHEN ?<>'' THEN ? ELSE tcin END WHERE message_id=?",
                    (w["account"], w["first_name"], w["deadline_text"], w["deadline"], w["received"],
                     w.get("shop_link", ""), w["tcin"], w["tcin"], w["message_id"]))
        # a full title (found here, from the order or by hand) is never swapped back for a cut-off one
        con.execute("UPDATE raffle_wins SET product=?, product_full=? WHERE message_id=? AND product_by_hand=0"
                    " AND (? = 1 OR product_full = 0)", (w["product"], w["product_full"], w["message_id"], w["product_full"]))
        _retype(con, w["message_id"])
    return new


def _retype(con, message_id=None):
    """Product line/kind/type from the current title, except types you set by hand."""
    q = "SELECT id, product FROM raffle_wins WHERE type_by_hand = 0" + (" AND message_id = ?" if message_id else "")
    for r in con.execute(q, (message_id,) if message_id else ()).fetchall():
        line, kind = product_type(r["product"])
        con.execute("UPDATE raffle_wins SET line=?, kind=?, type=? WHERE id=?",
                    (line, kind, " ".join(x for x in (line, kind) if x) or "Unknown", r["id"]))


def set_title(con, win_id, title):
    ensure(con)
    title = _clean(title)[:300]
    if title:
        con.execute("UPDATE raffle_wins SET product=?, product_full=1, product_by_hand=1 WHERE id=?", (title, win_id))
        _retype(con)


CANCELLED = ("cancelled", "refunded", "returned")


def status(row, now=None):
    """bought / due (deadline still ahead) / missed (deadline passed) / open (no deadline read)."""
    if row["bought"] or (row.get("order_id") and row.get("order_status") not in CANCELLED) \
            or (row.get("checkout_id") and not row.get("order_id")):
        return "bought"
    if not row["deadline"]:
        return "open"
    now = now or datetime.now(timezone.utc)
    return "due" if datetime.fromisoformat(row["deadline"]) > now else "missed"


# How far a bought win's order has got, in the words its Bought badge shows.
STAGES = {"ordered": "Ordered", "processing": "Ordered", "unknown": "Ordered", "shipped": "In transit",
          "in_transit": "In transit", "out_for_delivery": "Out for delivery", "delivered": "Delivered",
          "exception": "Delivery problem"}


def stage(win):
    """"Ordered" / "In transit" / "Out for delivery" / "Delivered" for a bought win with an order, else ""."""
    if not win.get("order_id"):
        return ""
    return STAGES.get(win.get("order_status") or "unknown", "")


def _shipping(con, ids):
    """{order id: its status and tracking} for the orders wins are linked to, in one read."""
    if not ids:
        return {}
    ids = list(ids)
    out = {}
    try:
        con.execute("SELECT tracking_number FROM tracked_orders LIMIT 0")
    except Exception:
        return out
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for o in con.execute("SELECT id, shipping_status, tracking_number, tracking_url, carrier, estimated_delivery"
                             f" FROM tracked_orders WHERE id IN ({','.join('?' * len(part))})", part).fetchall():
            out[o["id"]] = dict(o)
    return out


def rows(con, show="all", now=None):
    """Saved wins sorted by account, then product type, then deadline, each with its status."""
    ensure(con)
    from . import others
    index = others._index(con)
    not_mine = others.marks(con, "win")  # wins you marked someone else's (others.py) carry a "Not mine" tag
    out = []
    found = con.execute("SELECT * FROM raffle_wins ORDER BY account COLLATE NOCASE, type COLLATE NOCASE,"
                        " deadline, received").fetchall()
    shipping = _shipping(con, {r["order_id"] for r in found if r["order_id"]})
    for r in found:
        d = dict(r)
        o = shipping.get(d["order_id"])
        if o:  # the order as it is now, not as it was when the win was matched to it
            d["order_status"] = o["shipping_status"] or d["order_status"]
        d["status"] = status(d, now)
        d["stage"] = stage(d) if d["status"] == "bought" else ""
        d["tracking_number"] = (o or {}).get("tracking_number") or ""
        d["carrier"] = (o or {}).get("carrier") or ""
        d["eta"] = (o or {}).get("estimated_delivery") or ""
        d["track"] = tracknum.link(o) if o else None
        d["for_other"] = not_mine.get(d["id"]) or (others.who_by_rule(index, email=d["account"]) if index else None)
        if show == "all" or d["status"] == show or (show == "tobuy" and d["status"] in ("due", "open")) \
                or (show == "others" and d["for_other"]):
            out.append(d)
    return out


def checkout_day(w):
    """(sort key, label) of the day a win must be bought by, in the deadline's own time zone (Target's is CT)."""
    if not w["deadline"]:
        return ("9999", "No deadline read")
    d = datetime.fromisoformat(w["deadline"])
    year = "" if d.year == datetime.now().year else f", {d.year}"
    return (d.date().isoformat(), f"Purchase deadline {d:%a %b} {d.day}{year}")


def product_key(title):
    """A title's words for telling products apart, without the "Pokémon Trading Card Game:" most of them start with."""
    return " ".join(_words(ELLIPSIS.sub("", _PREFIX.sub("", title or "")))) or " ".join(_words(ELLIPSIS.sub("", title or "")))


def products(wins):
    """{win id: product heading}: wins of the same product together, a cut-off title joining the full one it starts."""
    titles = sorted({w["product"] for w in wins if w["product"]}, key=lambda t: -len(product_key(t)))
    heads = {}
    for t in titles:
        k = product_key(t)
        heads[t] = next((h for h in heads.values() if product_key(h).startswith(k)), t)
    return {w["id"]: heads.get(w["product"], "Unknown product") for w in wins}


def _soonest(ws):
    return min((w["deadline"] or "9999" for w in ws), default="9999")


def grouped(wins, by="product"):
    """[(heading, note, [(subheading, [win, ...])])], wins inside sorted by deadline then account.
    product: one section per product (soonest deadline first). date: per deadline day, then product.
    account: per account, then product."""
    heads = products(wins)
    rank = {"due": 0, "open": 0, "bought": 1, "missed": 2}
    order = lambda ws: sorted(ws, key=lambda w: (rank.get(w.get("status"), 0), w["deadline"] or "9999", w["account"]))
    if by == "product":
        sec = {}
        for w in wins:
            sec.setdefault(heads[w["id"]], []).append(w)
        first = lambda ws: (min((rank.get(w.get("status"), 0) for w in ws), default=0),
                            _soonest([w for w in ws if w.get("status") in ("due", "open")] or ws))
        return [(h, ws[0]["type"], [("", order(ws))]) for h, ws in sorted(sec.items(), key=lambda kv: (first(kv[1]), kv[0]))]
    sec = {}
    for w in wins:
        key = checkout_day(w) if by == "date" else (w["account"].lower(), w["account"] or "(no address)")
        sec.setdefault(key, {}).setdefault(heads[w["id"]], []).append(w)
    out = []
    for (_, label), prods in sorted(sec.items(), key=lambda kv: kv[0][0]):
        subs = sorted(prods.items(), key=lambda kv: (_soonest(kv[1]), kv[0]))
        out.append((label, f"{sum(len(ws) for _, ws in subs)} win(s)", [(h, order(ws)) for h, ws in subs]))
    return out


def win_bases(con, wins):
    """{win id: base id or None}: the base address (bases.py) each win's package goes to. Where its order shipped;
    else the home of the bot profile that checked it out; else the profile with the win's account email; else where
    that account's latest Target order shipped (Target ships to the account's first address)."""
    from . import bases
    res = bases.Resolver(con)
    if not res.bases:
        return {w["id"]: None for w in wins}
    ship = {}
    ids = [w["order_id"] for w in wins if w.get("order_id")]
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for o in con.execute("SELECT id, shipping_address FROM tracked_orders"
                             f" WHERE id IN ({','.join('?' * len(part))})", part):
            ship[o["id"]] = o["shipping_address"]
    profile_of = {}
    cids = [w["checkout_id"] for w in wins if w.get("checkout_id")]
    for i in range(0, len(cids), 500):
        part = cids[i:i + 500]
        for c in con.execute(f"SELECT id, profile FROM checkouts WHERE id IN ({','.join('?' * len(part))})", part):
            profile_of[c["id"]] = c["profile"]
    by_email = {}
    for p in con.execute("SELECT name, email FROM profiles WHERE COALESCE(email, '') <> ''"):
        by_email.setdefault(p["email"].strip().lower(), p["name"])
    last = {}
    for o in con.execute("SELECT lower(recipient_email) AS e, shipping_address FROM tracked_orders"
                         " WHERE COALESCE(recipient_email, '') <> '' AND COALESCE(shipping_address, '') <> ''"
                         " AND lower(COALESCE(retailer, '')) LIKE '%target%' ORDER BY order_date"):
        last[o["e"]] = o["shipping_address"]  # newest wins
    out = {}
    for w in wins:
        acct = (w.get("account") or "").strip().lower()
        b = res(ship.get(w.get("order_id")))
        if b is None and w.get("checkout_id"):
            b = res.of_profile(profile_of.get(w["checkout_id"]))
        if b is None and acct in by_email:
            b = res.of_profile(by_email[acct])
        if b is None and acct in last:
            b = res(last[acct])
        out[w["id"]] = b
    return out


def stray_orders(con, wins):
    """Target orders of these wins' products that no win is linked to: bought on an account whose win email was
    never read, or one the matcher missed. Each comes back shaped like a win (status "orderonly", id "o<order id>")
    so it can stand beside the wins in its product and base, and the counts add up to what was really bought."""
    heads = products(wins)
    windows = {}
    for w in wins:
        if w.get("status") == "orderonly":
            continue
        start = _day(w["received"], -1) if w.get("received") else ""
        end = _day(w["deadline"], 1) if w.get("deadline") else (_day(w["received"], 8) if w.get("received") else "")
        if not start or not end:
            continue
        a, b = windows.get(heads[w["id"]], (start, end))
        windows[heads[w["id"]]] = (min(a, start), max(b, end))
    if not windows:
        return []
    try:
        found = con.execute("SELECT id, order_number, order_date, last_email_date, items, shipping_status,"
                            " recipient_email, tracking_number, tracking_url, carrier FROM tracked_orders"
                            " WHERE lower(COALESCE(retailer, '')) LIKE '%target%'").fetchall()
    except Exception:
        return []
    linked = {r[0] for r in con.execute("SELECT order_id FROM raffle_wins WHERE order_id IS NOT NULL")}
    out = []
    for o in found:
        if o["id"] in linked or (o["shipping_status"] or "") in CANCELLED:
            continue
        placed = (o["order_date"] or o["last_email_date"] or "")[:10]
        if not placed:
            continue
        try:
            items = json.loads(o["items"] or "[]")
        except ValueError:
            items = []
        names = [(it.get("name") or "") if isinstance(it, dict) else str(it) for it in items]
        head = next((h for h, (a, b) in windows.items() if a <= placed <= b
                     and any(name_score(h, n) > 0.6 for n in names)), None)
        if head is None:
            continue
        out.append({"id": f"o{o['id']}", "order_id": o["id"], "checkout_id": None, "account": o["recipient_email"] or "",
                    "product": head, "type": "", "status": "orderonly", "received": placed, "deadline": "",
                    "order_number": o["order_number"] or "", "order_status": o["shipping_status"] or "",
                    "stage": "", "track": None,
                    "for_other": None})
    return out


def by_base(con, wins, extra=()):
    """[(base name, base address, [(product heading, [win, ...])])], one section per base address (most wins first),
    the wins nobody could tie to a base last. extra: stray_orders rows, placed by their order's ship-to."""
    from . import bases
    names = {b["id"]: b for b in bases.listing(con)}
    wins = list(wins) + list(extra)
    where = win_bases(con, wins)
    heads = products(wins)
    sec = {}
    for w in wins:
        b = where.get(w["id"])
        sec.setdefault(b if b in names else None, {}).setdefault(heads[w["id"]], []).append(w)
    order = lambda ws: sorted(ws, key=lambda w: (w["deadline"] or "9999", w["account"]))
    out = []
    for b, prods in sorted(sec.items(), key=lambda kv: (kv[0] is None, -sum(len(v) for v in kv[1].values()),
                                                        names[kv[0]]["name"].lower() if kv[0] in names else "")):
        subs = sorted(prods.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        name, full = (names[b]["name"], names[b]["full"]) if b in names else ("Not matched to a base", "")
        out.append((name, full, [(h, order(ws)) for h, ws in subs]))
    return out


# What a win's card opens to (everything that isn't product, date and status).
SHEET_FIELDS = ("id", "product", "product_full", "type", "account", "first_name", "received", "deadline", "deadline_text",
                "status", "bought", "order_id", "order_number", "order_status", "checkout_id", "checkout_bot", "tcin",
                "inbox", "for_other", "stage", "tracking_number", "carrier", "eta", "track")


def short_title(title):
    """A title without the "Pokémon Trading Card Game:" every one of them starts with, for compact cards."""
    return _PREFIX.sub("", title or "").strip() or (title or "")


def summary(wins):
    """(status, soonest deadline, words) for a product card: to buy wins first, then all bought, then missed."""
    stray = sum(1 for w in wins if w["status"] == "orderonly")  # orders with no win (stray_orders)
    if stray:
        wins = [w for w in wins if w["status"] != "orderonly"]
        if not wins:
            return "orderonly", "", f"{stray} order{'s' if stray != 1 else ''}, no win"
        st, soon, words = summary(wins)
        return st, soon, f"{words} · {stray} with no win"
    tobuy = [w for w in wins if w["status"] in ("due", "open")]
    bought = sum(1 for w in wins if w["status"] == "bought")
    if tobuy:
        # an earlier drawing of the same product can be bought already: say so, or those wins look lost
        due = sorted(w["deadline"] for w in tobuy if w["deadline"])
        return "tobuy", (due[0] if due else ""), f"{len(tobuy)} to buy" + (f" · {bought} bought" if bought else "")
    if all(w["status"] == "bought" for w in wins):
        stages = {w.get("stage") or "" for w in wins}
        if len(stages) == 1 and "" not in stages:  # every order at the same step: say it ("All 3 delivered")
            st = stages.pop()
            return "bought", "", st if len(wins) == 1 else f"All {len(wins)} {st.lower()}"
        arrived = sum(1 for w in wins if w.get("stage") == "Delivered")
        words = "Bought" if len(wins) == 1 else f"All {len(wins)} bought"
        return "bought", "", words + (f" · {arrived} delivered" if arrived else "")
    return "missed", "", f"{bought} bought · {len(wins) - bought} missed" if bought else "Missed"


def set_bought(con, win_id, bought=True):
    ensure(con)
    con.execute("UPDATE raffle_wins SET bought=?, bought_at=? WHERE id=?",
                (int(bool(bought)), datetime.now(timezone.utc).isoformat(timespec="seconds") if bought else "", win_id))


def set_type(con, win_id, type_):
    ensure(con)
    con.execute("UPDATE raffle_wins SET type=?, type_by_hand=1 WHERE id=?", (type_.strip()[:80] or "Unknown", win_id))


COLUMNS = ["Account email", "First name", "Product type", "Product", "Deadline", "Received", "Bought", "Status",
           "Order #", "Target link"]


def _when(iso):
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


def table(wins):
    """Rows of the export (COLUMNS order)."""
    return [[w["account"], w["first_name"], w["type"], w["product"], w["deadline_text"] or _when(w["deadline"]),
             _when(w["received"]), "Yes" if w["status"] == "bought" else "No", w["status"], w.get("order_number") or "",
             f"https://www.target.com/p/-/A-{w['tcin']}" if w["tcin"] else ""] for w in wins]


def export(wins, sep=","):
    """CSV (or tab-separated for pasting into Google Sheets) of the wins."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=sep, lineterminator="\n")
    writer.writerow(COLUMNS)
    writer.writerows(table(wins))
    return buf.getvalue()


# ---------------------------------------------------------------------------------------------------------------
# Wins a bot reported (Polar "Win Check" webhooks with Draw "Won")

BOT_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def bot_product(raw, size=""):
    """(title, link) from a bot's Product field, which can be a markdown list line:
    "- 1x [Pokémon Trading Card Game: … Premium Collection](https://www.target.com/p/…/-/A-123) - Default"."""
    raw = unescape(raw or "")
    m = BOT_LINK.search(raw)
    text = BOT_LINK.sub(lambda m: m.group(1), raw)
    line = next((x for x in text.splitlines() if x.strip()), "")
    line = re.sub(r"^\s*\d+\s*x\s+", "", _clean(re.sub(r"^[\s\-•*·]+", "", line)), flags=re.I)
    for tail in {_clean(size), "Default", "Default Title"} - {""}:  # "... Premium Collection - Default"
        line = re.sub(r"\s+[-·]\s+" + re.escape(tail) + r"\s*$", "", line, flags=re.I)
    return line.strip(), (m.group(2) if m else "")


def _target_link(link):
    """(tcin, link) when the bot linked the Target product page."""
    t = TCIN.search(link or "") if "target.com" in (link or "") else None
    return (t.group(1), link) if t else ("", "")


def win_from_webhook(rec):
    """A raffle win from a parsed bot win-check webhook (parsers.parse_embed), or None."""
    account = (rec.get("email") or "").strip().lower()
    product, link = bot_product(rec.get("product"), rec.get("size"))
    if not account and not product:
        return None
    full = not ELLIPSIS.search(product)
    product = ELLIPSIS.sub("…", product)
    tcin, shop = _target_link(link)
    line, kind = product_type(product)
    when = rec.get("ts") or ""
    key = "|".join([rec.get("bot") or "", account, product_key(product), when])
    return {"message_id": "<win-check:" + hashlib.sha1(key.encode()).hexdigest()[:24] + ">",
            "account": account, "inbox": f"{rec.get('bot') or 'Bot'} win check", "first_name": "",
            "product": product, "product_full": int(full), "tcin": tcin, "shop_link": shop,
            "line": line, "kind": kind, "type": " ".join(x for x in (line, kind) if x) or "Unknown",
            "deadline_text": "", "deadline": "", "received": when}


def save_webhook_win(con, rec):
    """Add a bot-reported win, unless the same account already has this product as a win (Target's own email
    usually says it too, with the deadline). Returns 1 when added."""
    w = win_from_webhook(rec)
    if not w:
        return 0
    ensure(con)
    if con.execute("SELECT 1 FROM raffle_wins WHERE message_id = ?", (w["message_id"],)).fetchone():
        return 0
    key = product_key(w["product"])
    for r in con.execute("SELECT product, received FROM raffle_wins WHERE lower(account) = ?", (w["account"],)).fetchall():
        if _same_product(key, product_key(r["product"])) and _near(w["received"], r["received"]):
            return 0
    new = save(con, [w])
    fold_win_checks(con)
    return new


def _same_product(a, b):
    return bool(a and b and (a == b or a.startswith(b) or b.startswith(a)))


def _when(iso):
    try:
        t = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _near(a, b, days=3):
    """Two wins from the same drawing: told within a few days of each other (or a date is missing)."""
    ta, tb = _when(a), _when(b)
    return not (ta and tb) or abs((ta - tb).total_seconds()) <= days * 86400


def fold_win_checks(con):
    """Keep bot win checks in step with Target's emails: a win check for a win Target also emailed that account about
    is dropped (its Bought tick moves to the email's win), and one Target hasn't emailed about takes the purchase
    deadline Target gave the other winners of the same drawing (same product, won within a few days)."""
    ensure(con)
    checks = [dict(r) for r in con.execute("SELECT * FROM raffle_wins WHERE inbox LIKE '% win check'").fetchall()]
    if not checks:
        return 0
    mails = [dict(r) for r in con.execute("SELECT * FROM raffle_wins WHERE inbox NOT LIKE '% win check'").fetchall()]
    for m in mails:
        m["key"] = product_key(m["product"])
    dropped = 0
    for w in checks:
        key = product_key(w["product"])
        twin = next((m for m in mails if m["account"].lower() == w["account"].lower() and _same_product(key, m["key"])
                     and _near(w["received"], m["received"])), None)
        if twin:
            if w["bought"] and not twin["bought"]:
                con.execute("UPDATE raffle_wins SET bought=1, bought_at=? WHERE id=?", (w["bought_at"], twin["id"]))
            con.execute("DELETE FROM raffle_wins WHERE id=?", (w["id"],))
            dropped += 1
            continue
        won = _when(w["received"])
        if w["deadline"] or not won:
            continue
        near = [(abs((_when(m["received"]) - won).total_seconds()), m) for m in mails
                if m["deadline"] and _when(m["received"]) and _same_product(key, m["key"])
                and _near(w["received"], m["received"]) and (_when(m["deadline"]) or won) >= won]
        if near:
            m = min(near, key=lambda x: x[0])[1]
            con.execute("UPDATE raffle_wins SET deadline=?, deadline_text=? WHERE id=?", (m["deadline"], m["deadline_text"], w["id"]))
    return dropped


def repair_win_check_titles(con):
    """Win checks saved before the bot's markdown product line was read ("- 1x [Title](link) - Default")."""
    ensure(con)
    for r in con.execute("SELECT id, product, tcin, shop_link FROM raffle_wins WHERE inbox LIKE '% win check'"
                         " AND product_by_hand = 0").fetchall():
        if not re.search(r"^\s*[-•*·]|\]\(|^\s*\d+\s*x\s", r["product"]):
            continue
        title, link = bot_product(r["product"])
        tcin, shop = _target_link(link)
        con.execute("UPDATE raffle_wins SET product=?, product_full=?, tcin=?, shop_link=? WHERE id=?",
                    (ELLIPSIS.sub("…", title), int(not ELLIPSIS.search(title)), tcin or r["tcin"], shop or r["shop_link"], r["id"]))
    _retype(con)
    return fold_win_checks(con)


def take_win_checks(con):
    """Win-check webhooks stored as checkouts before they were told apart: take them off Drops, keeping the Won ones
    as raffle wins. Returns (wins added, checkouts removed)."""
    from . import parsers
    try:
        stored = con.execute("SELECT id, raw FROM checkouts WHERE raw LIKE '%heck%' OR raw LIKE '%raw%'").fetchall()
    except Exception:
        return 0, 0
    added = removed = 0
    declines = 0
    for row in stored:
        try:
            raw = json.loads(row["raw"] or "{}")
        except ValueError:
            continue
        embed = raw.get("embed") if isinstance(raw, dict) else None
        if not isinstance(embed, dict):
            continue
        rec = parsers.parse_embed({"username": raw.get("payload_username")}, embed)
        if not rec["win_check"]:
            continue
        if rec["won"]:
            added += save_webhook_win(con, rec)
        declines += rec["status"] == "decline"
        for table in ("checkout_verdicts",):
            try:
                con.execute(f"DELETE FROM {table} WHERE checkout_id = ?", (row["id"],))
            except Exception:
                pass
        con.execute("DELETE FROM checkouts WHERE id = ?", (row["id"],))
        removed += 1
    reopened = _undo_cancels(con) if declines else 0
    if removed:
        logger.info("win checks: %d taken off Drops, %d kept as raffle wins, %d order(s) no longer cancelled by them",
                    removed, added, reopened)  # counts only
    return added, removed


def _undo_cancels(con):
    """Orders cancelled only because of a bot decline that is gone now (a win check read as one): open again."""
    from . import cancels
    try:
        gone = []
        for o in con.execute("SELECT * FROM tracked_orders WHERE shipping_status = 'cancelled'"
                             " AND COALESCE(status_manual, 0) = 0 AND COALESCE(cancel_why, '') <> ''").fetchall():
            why = json.loads(o["cancel_why"] or "[]")
            if why and all(str(w).endswith(" decline") for w in why):
                gone.append(dict(o))
        if not gone:
            return 0
        still = set()
        for signals in (cancels._email_signals(con, gone), cancels._bot_signals(con, gone),
                        cancels._card_signals(con, gone)):
            still |= set(signals)
    except Exception:
        logger.exception("could not re-check cancels after taking win checks off Drops")
        return 0
    n = 0
    for o in gone:
        if o["id"] not in still:
            con.execute("UPDATE tracked_orders SET shipping_status = 'ordered', cancel_why = NULL WHERE id = ?", (o["id"],))
            n += 1
    return n


def tidy_win_checks(con):
    """take_win_checks and the title repair once per database per run (pages call this on load)."""
    db.setup_once(con, "raffle_win_titles", repair_win_check_titles)
    return db.setup_once(con, "raffle_win_checks", take_win_checks)


# ---------------------------------------------------------------------------------------------------------------
# Matching wins to the order confirmation of the checkout

def _words(text):
    t = (text or "").lower().replace("é", "e")
    t = re.sub(r"trading card game", "tcg", t)
    return [w for w in re.split(r"[^a-z0-9]+", t) if w]


def name_score(win_title, item_name):
    """How well an order item's name fits a win's (maybe cut-off) title, 0..1."""
    if not win_title or not item_name:
        return 0.0
    if _same_start(win_title, item_name) or _words(win_title) == _words(item_name):
        return 1.0
    short = _words(ELLIPSIS.sub("", win_title))
    if ELLIPSIS.search(win_title) and short:
        short = short[:-1]  # the last word is cut off ("Uno..." of "Unova")
    if not short:
        return 0.0
    full = set(_words(item_name))
    return sum(1 for w in short if w in full) / len(short)


def _day(iso, days=0):
    try:
        return (datetime.fromisoformat(iso[:19]) + timedelta(days=days)).date().isoformat()
    except ValueError:
        return ""


def match_orders(con):
    """Link each win to the Target order you placed for it: an order sent to the same account, placed between the
    win and a day after its deadline, holding the product. A matched win counts as bought (unless the order was
    cancelled), and a cut-off title takes the order's full item name. Links you set or removed by hand stay."""
    ensure(con)
    try:
        con.execute("SELECT recipient_email, items, retailer, shipping_status FROM tracked_orders LIMIT 0")
    except Exception:
        return 0
    wins = con.execute("SELECT * FROM raffle_wins ORDER BY deadline, received").fetchall()
    used = set()
    for w in wins:
        if w["order_by_hand"] and w["order_id"]:
            used.add(w["order_id"])
    matched = 0
    for w in wins:
        if w["order_by_hand"]:
            if w["order_id"]:
                o = con.execute("SELECT shipping_status, order_number FROM tracked_orders WHERE id = ?", (w["order_id"],)).fetchone()
                if o:
                    con.execute("UPDATE raffle_wins SET order_status=?, order_number=? WHERE id=?",
                                (o["shipping_status"] or "", o["order_number"] or "", w["id"]))
            continue
        start = _day(w["received"], -1) if w["received"] else ""
        end = _day(w["deadline"], 1) if w["deadline"] else (_day(w["received"], 8) if w["received"] else "")
        best, best_score, best_name = None, 0.6, ""
        for o in con.execute("SELECT id, order_number, order_date, last_email_date, items, shipping_status FROM tracked_orders"
                             " WHERE lower(COALESCE(recipient_email, '')) = ? AND lower(COALESCE(retailer, '')) LIKE '%target%'",
                             (w["account"].lower(),)).fetchall():
            if o["id"] in used:
                continue
            placed = (o["order_date"] or o["last_email_date"] or "")[:10]
            if placed and ((start and placed < start) or (end and placed > end)):
                continue
            try:
                items = json.loads(o["items"] or "[]")
            except ValueError:
                items = []
            for it in items:
                name = (it.get("name") or "") if isinstance(it, dict) else str(it)
                score = name_score(w["product"], name)
                if score > best_score:
                    best, best_score, best_name = o, score, name
        if best is None:
            if w["order_id"]:
                con.execute("UPDATE raffle_wins SET order_id=NULL, order_number='', order_status='' WHERE id=?", (w["id"],))
            continue
        used.add(best["id"])
        matched += 1
        con.execute("UPDATE raffle_wins SET order_id=?, order_number=?, order_status=? WHERE id=?",
                    (best["id"], best["order_number"] or "", best["shipping_status"] or "", w["id"]))
        if not w["product_full"] and not w["product_by_hand"] and len(best_name) > len(ELLIPSIS.sub("", w["product"])):
            con.execute("UPDATE raffle_wins SET product=?, product_full=1 WHERE id=?", (_clean(best_name)[:300], w["id"]))
    _retype(con)
    return matched


def match_checkouts(con):
    """Link wins to the bot's own successful checkout of them (same account email, product fits, after the win), so
    a win counts as bought as soon as the bot checks it out, before Target's order email comes in."""
    ensure(con)
    try:
        found = con.execute("SELECT id, bot, product, email, ts FROM checkouts WHERE status = 'success'"
                            " AND COALESCE(email, '') <> ''").fetchall()
    except Exception:
        return 0
    by_email = {}
    for c in found:
        by_email.setdefault(c["email"].strip().lower(), []).append(c)
    used, n = set(), 0
    for w in con.execute("SELECT * FROM raffle_wins ORDER BY deadline, received").fetchall():
        start = _day(w["received"], -1) if w["received"] else ""
        end = _day(w["deadline"], 1) if w["deadline"] else (_day(w["received"], 8) if w["received"] else "")
        best, best_score = None, 0.6
        for c in by_email.get(w["account"].lower(), []):
            when = (c["ts"] or "")[:10]
            if c["id"] in used or (when and ((start and when < start) or (end and when > end))):
                continue
            name = re.sub(r"^\s*\d+\s*x\s+", "", _clean(c["product"] or ""), flags=re.I)
            score = name_score(w["product"], name) or name_score(name, w["product"])
            if score > best_score:
                best, best_score = c, score
        if best is None:
            if w["checkout_id"]:
                con.execute("UPDATE raffle_wins SET checkout_id = NULL, checkout_bot = '' WHERE id = ?", (w["id"],))
            continue
        used.add(best["id"])
        n += 1
        con.execute("UPDATE raffle_wins SET checkout_id = ?, checkout_bot = ? WHERE id = ?",
                    (best["id"], best["bot"] or "", w["id"]))
    return n


def link_order(con, win_id, order_id):
    """Set (order_id) or remove (None) a win's order by hand."""
    ensure(con)
    o = con.execute("SELECT order_number, shipping_status FROM tracked_orders WHERE id = ?", (order_id,)).fetchone() \
        if order_id else None
    con.execute("UPDATE raffle_wins SET order_id=?, order_number=?, order_status=?, order_by_hand=1 WHERE id=?",
                (order_id if o else None, (o["order_number"] or "") if o else "", (o["shipping_status"] or "") if o else "",
                 win_id))


def order_choices(con, win_id):
    """Target orders sent to a win's account, newest first, for picking its order by hand."""
    w = con.execute("SELECT account FROM raffle_wins WHERE id = ?", (win_id,)).fetchone()
    if not w:
        return []
    try:
        rows_ = con.execute("SELECT id, order_number, order_date, items, shipping_status FROM tracked_orders"
                            " WHERE lower(COALESCE(recipient_email, '')) = ? ORDER BY order_date DESC LIMIT 30",
                            (w["account"].lower(),)).fetchall()
    except Exception:
        return []
    out = []
    for r in rows_:
        try:
            names = [(i.get("name") if isinstance(i, dict) else str(i)) for i in json.loads(r["items"] or "[]")]
        except ValueError:
            names = []
        out.append({"id": r["id"], "order_number": r["order_number"] or "", "date": (r["order_date"] or "")[:10],
                    "items": ", ".join(n for n in names if n)[:160], "status": r["shipping_status"] or ""})
    return out


# ---------------------------------------------------------------------------------------------------------------
# Full titles from the Shop now link

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
PRODUCT_URL = re.compile(r"https?://(?:www\.)?target\.com/p/([a-z0-9-]*)/?-/A-(\d{6,10})", re.I)
PAGE_TITLE = re.compile(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"|<title[^>]*>([^<]+)</title>', re.I)


def _get(url, timeout=10):
    """(status, Location header, first 300 KB of the body) without following redirects."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
    try:
        with _opener.open(req, timeout=timeout) as r:
            return r.status, "", r.read(300_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location") or "", ""


def resolve_title(link, hops=8):
    """(full title, TCIN) behind a Shop now link: follow its redirects (one at a time, no cookies) to the Target
    product page; the title comes from that page, or from the words in its address."""
    url = link
    for _ in range(hops):
        for u in (url, unquote(url), unquote(unquote(url))):
            m = PRODUCT_URL.search(u)
            if m:
                slug, tcin = m.groups()
                title = ""
                try:
                    code, _, body = _get(f"https://www.target.com/p/{slug or '-'}/-/A-{tcin}")
                    t = PAGE_TITLE.search(body) if code == 200 else None
                    title = _clean((t.group(1) or t.group(2)) if t else "")
                    title = re.sub(r"\s*:\s*Target\s*$", "", title)
                except (OSError, ValueError):
                    pass
                if not title or title.lower() in ("target", "target : expect more. pay less."):
                    title = _slug_title(slug) if slug else ""
                return title, tcin
        try:
            code, location, body = _get(url)
        except (OSError, ValueError):
            return "", ""
        if 300 <= code < 400 and location:
            url = urljoin(url, location)
            continue
        m = PRODUCT_URL.search(body or "") or re.search(r'url=([^"\'>\s]+)', body or "", re.I)
        if not m:
            return "", ""
        url = m.group(0) if m.re is PRODUCT_URL else unescape(m.group(1))
    return "", ""


def fill_titles(con, pause=1.0):
    """Look up the full title of wins still showing a cut-off one, once each. Returns how many were filled."""
    ensure(con)
    filled = 0
    todo = con.execute("SELECT id, product, shop_link FROM raffle_wins WHERE product_full = 0 AND product_by_hand = 0"
                       " AND link_checked = 0 AND shop_link <> ''").fetchall()
    for n, w in enumerate(todo):
        if n:
            time.sleep(pause)
        title, tcin = resolve_title(w["shop_link"])
        con.execute("UPDATE raffle_wins SET link_checked = 1, tcin = CASE WHEN ? <> '' THEN ? ELSE tcin END WHERE id = ?",
                    (tcin, tcin, w["id"]))
        if title and (not w["product"] or name_score(w["product"], title) >= 0.6):
            con.execute("UPDATE raffle_wins SET product = ?, product_full = 1 WHERE id = ?", (title[:300], w["id"]))
            filled += 1
    if filled:
        _retype(con)
    logger.info("raffle titles: %d of %d cut-off title(s) filled from Shop now links", filled, len(todo))
    return filled


# ---------------------------------------------------------------------------------------------------------------
# Scanning inboxes

def scan_inbox(config, address, password, days=None):
    """Every Target drawing win in one inbox (every folder read, Spam last), read-only."""
    query = QUERY + (f" newer_than:{int(days)}d" if days else "")
    found, seen = [], set()
    imap = connect(config, address, password, timeout=30)
    try:
        for folder, _ in folders(imap, config):
            if imap.select(folder, readonly=True)[0] != "OK":
                continue
            if is_gmail(imap):
                status_, data = imap.uid("SEARCH", "X-GM-RAW", _quote(query))
                uids = (data[0] or b"").split() if status_ == "OK" and data else []
            else:  # no Gmail labels elsewhere: the subject alone
                uids = generic_search(imap, 'subject:"selected in the drawing"', days) or []
            for i in range(0, len(uids), 25):
                status_, data = imap.uid("FETCH", b",".join(uids[i:i + 25]), "(BODY.PEEK[])")
                for part in data or []:
                    if not isinstance(part, tuple):
                        continue
                    try:
                        win = parse_win(part[1], address)
                    except Exception:
                        logger.exception("could not read a raffle email in %s", address)
                        continue
                    if win and win["message_id"] not in seen:
                        seen.add(win["message_id"])
                        found.append(win)
    finally:
        _close(imap)
    return found


def scan(config, days=None, on_inbox=None):
    """Wins from every inbox BotTrack reads. Returns (wins, problems)."""
    wins, problems, seen = [], [], set()
    for address, password in config.accounts:
        if on_inbox:
            on_inbox(address)
        try:
            for w in scan_inbox(config, address, password, days):
                if w["message_id"] not in seen:
                    seen.add(w["message_id"])
                    wins.append(w)
        except (imaplib.IMAP4.error, OSError, RuntimeError) as e:
            logger.warning("raffle scan of %s failed: %s", address, e)
            problems.append(f"{address}: {e}")
    logger.info("raffle scan: %d win(s) in %d inbox(es)", len(wins), len(config.accounts))  # counts only
    return wins, problems


# ---------------------------------------------------------------------------------------------------------------
# The page

state = {"running": False, "inbox": "", "done": "", "problems": [], "lock": threading.Lock()}


def _run(db_path, config, days):
    try:
        wins, problems = scan(config, days, on_inbox=lambda a: state.update(inbox=a))
        con = db.connect(db_path)
        new = save(con, wins)
        fold_win_checks(con)
        state.update(done=f"Found {len(wins)} win(s), {new} new. Matching orders…", problems=problems)
        state.update(inbox="who each order was sent to")
        from .orderstore import Store, repair_recipients
        Store(con)
        repair_recipients(con, config)
        match_orders(con)
        state.update(inbox="the full product titles")
        fill_titles(con)
        matched = match_orders(con)
        match_checkouts(con)
        state.update(done=f"Found {len(wins)} win(s), {new} new; {matched} matched to an order.")
    except Exception as e:
        logger.exception("raffle scan failed")
        state.update(done="", problems=[str(e)])
    finally:
        state.update(running=False, inbox="", finished=time.time())


def _blueprint():
    from flask import Blueprint, Response, current_app, jsonify, redirect, render_template, request

    from . import download_type
    from .config import Config

    bp = Blueprint("rafflewins", __name__)

    def con():
        return ensure(db.connect(current_app.config["DB_PATH"]))

    @bp.get("/raffles")
    def page():
        show = request.args.get("show", "all")
        show = show if show in ("all", "tobuy", "due", "bought", "missed", "open", "others") else "all"
        c = con()
        tidy_win_checks(c)
        fold_win_checks(c)  # win checks Target has since emailed about, deadlines for the ones it hasn't
        match_orders(c)  # orders the sync found since the last visit
        match_checkouts(c)
        everything = rows(c)
        wins = [w for w in everything if show == "all" or w["status"] == show
                or (show == "tobuy" and w["status"] in ("due", "open")) or (show == "others" and w["for_other"])]
        by = request.args.get("by") if request.args.get("by") in ("date", "account", "base") else "product"
        groups = by_base(c, wins, stray_orders(c, wins)) if by == "base" else grouped(wins, by)
        counts = {k: sum(1 for w in everything if w["status"] == k) for k in ("due", "open", "bought", "missed")}
        counts["tobuy"] = counts["due"] + counts["open"]
        counts["others"] = sum(1 for w in everything if w["for_other"])
        soonest = min((w["deadline"] for w in everything if w["status"] == "due"), default="")
        return render_template("raffles.html", groups=groups, by=by, show=show, counts=counts, total=len(everything),
                               accounts=len({w["account"] for w in everything}), soonest=soonest, state=state,
                               has_bases=by != "base" or any(full for _, full, _ in groups),
                               inboxes=len(Config.from_env().accounts),
                               summary=summary, short=short_title, now=datetime.now(timezone.utc))

    @bp.post("/raffles/scan")
    def start_scan():
        config = Config.from_env()
        days = request.form.get("days", type=int)
        with state["lock"]:
            if not state["running"] and config.accounts:
                state.update(running=True, done="", problems=[])
                threading.Thread(target=_run, args=(current_app.config["DB_PATH"], config, days), daemon=True).start()
        return redirect("/raffles")

    @bp.get("/raffles/state")
    def scan_state():
        return jsonify(running=state["running"], inbox=state["inbox"], done=state["done"])

    @bp.post("/raffles/<int:win_id>/bought")
    def bought(win_id):
        set_bought(con(), win_id, request.form.get("bought") == "1")
        return jsonify(ok=True) if request.headers.get("X-Requested-With") else redirect(request.referrer or "/raffles")

    @bp.post("/raffles/<int:win_id>/type")
    def retype(win_id):
        set_type(con(), win_id, request.form.get("type", ""))
        return jsonify(ok=True) if request.headers.get("X-Requested-With") else redirect(request.referrer or "/raffles")

    @bp.post("/raffles/<int:win_id>/title")
    def retitle(win_id):
        set_title(con(), win_id, request.form.get("title", ""))
        return jsonify(ok=True) if request.headers.get("X-Requested-With") else redirect(request.referrer or "/raffles")

    @bp.post("/raffles/<int:win_id>/mine")
    def mine(win_id):
        """Not my win (someone else's) or mine again; its order follows, so it leaves or rejoins your numbers."""
        from . import others
        c = con()
        theirs = request.form.get("mine") == "0"
        others.mark(c, "win", win_id, others.SOMEONE if theirs else None)
        w = c.execute("SELECT order_id FROM raffle_wins WHERE id = ?", (win_id,)).fetchone()
        if w and w["order_id"]:
            others.set_order(c, w["order_id"], others.SOMEONE if theirs else "")
        others.apply(c)
        return jsonify(ok=True) if request.headers.get("X-Requested-With") else redirect(request.referrer or "/raffles")

    @bp.get("/raffles/<int:win_id>/orders")
    def orders_for(win_id):
        return jsonify(orders=order_choices(con(), win_id))

    @bp.post("/raffles/<int:win_id>/order")
    def set_order(win_id):
        link_order(con(), win_id, request.form.get("order_id", type=int))
        return jsonify(ok=True) if request.headers.get("X-Requested-With") else redirect(request.referrer or "/raffles")

    @bp.get("/raffles/<int:win_id>/info")
    def win_info(win_id):
        w = next((w for w in rows(con()) if w["id"] == win_id), None)
        return (jsonify({k: w.get(k) for k in SHEET_FIELDS}), 200) if w else (jsonify(error="not found"), 404)

    @bp.get("/raffles/export.tsv")
    def export_tsv():
        return Response(export(rows(con(), request.args.get("show", "all")), "\t"), mimetype="text/plain",
                        headers={"Cache-Control": "no-store"})

    @bp.get("/raffles/export.csv")
    def export_csv():
        show = request.args.get("show", "all")
        text = export(rows(con(), show))
        return Response("﻿" + text, mimetype=download_type("text/csv"), headers={
            "Content-Disposition": f'attachment; filename="target-raffle-wins-{datetime.now():%Y-%m-%d}.csv"'})

    return bp


bp = _blueprint()
