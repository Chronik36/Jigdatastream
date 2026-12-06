"""Target drawing (raffle) wins: find every "You were selected in the drawing!" email in your inboxes, and list
each win by the account it was sent to and the kind of product, with a Bought box so the ones still to buy stand
out before their deadline.

Target sends these from an iCloud Hide My Email relay ("Target" <orders_at_oe1_target_com_<id>@icloud.com>) to the
hidden address of the account that won, so the To address says which account it was.

Read-only over IMAP (All Mail, which holds the Raffle Wins label, and Spam) of the inboxes set up in BotTrack,
signed in with their app passwords. Page: /raffles (Bot tools > Raffle wins).
"""
import csv
import email
import imaplib
import io
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote

from . import db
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
    if short:
        for t in texts:
            if _same_start(short, t) and not ELLIPSIS.search(t):
                return t, True, tcin
        if slug and _same_start(short, _slug_title(slug)):
            return _slug_title(slug), True, tcin
        return ELLIPSIS.sub("…", short), False, tcin
    full = [t for t in texts if not ELLIPSIS.search(t) and len(t.split()) >= 3]
    if full:
        return max(full, key=len), True, tcin
    if slug:
        return _slug_title(slug), True, tcin
    return "", False, tcin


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
    product, full, tcin = product_of(html, text)
    name = GREETING.search(text)
    dl = DEADLINE.search(text)
    deadline_text = _clean(dl.group(1)) if dl else ""
    deadline = parse_deadline(deadline_text, received)
    line, kind = product_type(product)
    return {
        "message_id": str(msg["Message-ID"] or "").strip() or f"<{inbox}:{subject}:{msg['Date']}>",
        "account": account_of(msg), "inbox": inbox, "first_name": name.group(1).strip() if name else "",
        "product": product, "product_full": int(full), "tcin": tcin,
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


def ensure(con):
    db.setup_once(con, "raffle_wins", setup)
    return con


def save(con, wins):
    """Add new wins and refresh found ones, never touching Bought or a type you set by hand. Returns how many were new."""
    ensure(con)
    new = 0
    for w in wins:
        cur = con.execute("INSERT OR IGNORE INTO raffle_wins (message_id, account, inbox, first_name, product, product_full,"
                          " tcin, line, kind, type, deadline_text, deadline, received) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (w["message_id"], w["account"], w["inbox"], w["first_name"], w["product"], w["product_full"],
                           w["tcin"], w["line"], w["kind"], w["type"], w["deadline_text"], w["deadline"], w["received"]))
        if cur.rowcount:
            new += 1
            continue
        con.execute("UPDATE raffle_wins SET account=?, first_name=?, product=?, product_full=?, tcin=?, deadline_text=?,"
                    " deadline=?, received=? WHERE message_id=?",
                    (w["account"], w["first_name"], w["product"], w["product_full"], w["tcin"], w["deadline_text"],
                     w["deadline"], w["received"], w["message_id"]))
        con.execute("UPDATE raffle_wins SET line=?, kind=?, type=? WHERE message_id=? AND type_by_hand=0",
                    (w["line"], w["kind"], w["type"], w["message_id"]))
    return new


def status(row, now=None):
    """bought / due (deadline still ahead) / missed (deadline passed) / open (no deadline read)."""
    if row["bought"]:
        return "bought"
    if not row["deadline"]:
        return "open"
    now = now or datetime.now(timezone.utc)
    return "due" if datetime.fromisoformat(row["deadline"]) > now else "missed"


def rows(con, show="all", now=None):
    """Saved wins sorted by account, then product type, then deadline, each with its status."""
    ensure(con)
    out = []
    for r in con.execute("SELECT * FROM raffle_wins ORDER BY account COLLATE NOCASE, type COLLATE NOCASE,"
                         " deadline, received").fetchall():
        d = dict(r)
        d["status"] = status(d, now)
        if show == "all" or d["status"] == show or (show == "tobuy" and d["status"] in ("due", "open")):
            out.append(d)
    return out


def checkout_day(w):
    """(sort key, label) of the day a win must be bought by, in the deadline's own time zone (Target's is CT)."""
    if not w["deadline"]:
        return ("9999", "No deadline read")
    d = datetime.fromisoformat(w["deadline"])
    return (d.date().isoformat(), f"Purchase deadline {d:%a %b} {d.day}")


def grouped(wins, by="date"):
    """Sections of wins: by checkout day (soonest first), then account, then product type; or by account, then
    type. Returns [(heading, [(subheading, {type: [win, ...]})])]."""
    if by == "account":
        sections = {"": {}}
        for w in wins:
            sections[""].setdefault(w["account"] or "(no address)", {}).setdefault(w["type"], []).append(w)
        return [("", list(sections[""].items()))]
    days = {}
    for w in sorted(wins, key=lambda w: checkout_day(w)[0]):
        days.setdefault(checkout_day(w), {}).setdefault(w["account"] or "(no address)", {}).setdefault(w["type"], []).append(w)
    return [(label, list(accounts.items())) for (_, label), accounts in days.items()]


def set_bought(con, win_id, bought=True):
    ensure(con)
    con.execute("UPDATE raffle_wins SET bought=?, bought_at=? WHERE id=?",
                (int(bool(bought)), datetime.now(timezone.utc).isoformat(timespec="seconds") if bought else "", win_id))


def set_type(con, win_id, type_):
    ensure(con)
    con.execute("UPDATE raffle_wins SET type=?, type_by_hand=1 WHERE id=?", (type_.strip()[:80] or "Unknown", win_id))


COLUMNS = ["Account email", "First name", "Product type", "Product", "Deadline", "Received", "Bought", "Status",
           "Target link"]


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
             _when(w["received"]), "Yes" if w["bought"] else "No", w["status"],
             f"https://www.target.com/p/-/A-{w['tcin']}" if w["tcin"] else ""] for w in wins]


def export(wins, sep=","):
    """CSV (or tab-separated for pasting into Google Sheets) of the wins."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=sep, lineterminator="\n")
    writer.writerow(COLUMNS)
    writer.writerows(table(wins))
    return buf.getvalue()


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
        state.update(done=f"Found {len(wins)} win(s), {new} new.", problems=problems)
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
        show = show if show in ("all", "tobuy", "due", "bought", "missed", "open") else "all"
        everything = rows(con())
        wins = [w for w in everything if show == "all" or w["status"] == show
                or (show == "tobuy" and w["status"] in ("due", "open"))]
        by = "account" if request.args.get("by") == "account" else "date"
        groups = grouped(wins, by)
        counts = {k: sum(1 for w in everything if w["status"] == k) for k in ("due", "open", "bought", "missed")}
        counts["tobuy"] = counts["due"] + counts["open"]
        soonest = min((w["deadline"] for w in everything if w["status"] == "due"), default="")
        return render_template("raffles.html", groups=groups, by=by, show=show, counts=counts, total=len(everything),
                               accounts=len({w["account"] for w in everything}), soonest=soonest, state=state,
                               tsv=export(wins, "\t"), inboxes=len(Config.from_env().accounts), now=datetime.now(timezone.utc))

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

    @bp.get("/raffles/export.csv")
    def export_csv():
        show = request.args.get("show", "all")
        text = export(rows(con(), show))
        return Response("﻿" + text, mimetype=download_type("text/csv"), headers={
            "Content-Disposition": f'attachment; filename="target-raffle-wins-{datetime.now():%Y-%m-%d}.csv"'})

    return bp


bp = _blueprint()
