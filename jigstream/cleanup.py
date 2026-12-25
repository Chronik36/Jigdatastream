"""Inbox cleanup: unsubscribe from mailing lists and move their old mail to Trash, in every connected inbox.

Scan reads only headers. Any email with a List-Unsubscribe header (what Gmail's own Unsubscribe link uses) is a
mailing-list email, and they're grouped by sender, most emails first. You pick senders, then:

- Unsubscribe uses the list's own way: a one-click request (RFC 8058) when the sender offers it, else an
  "unsubscribe" email sent from the inbox the list writes to, else a link to the sender's page to finish there.
- Clean up moves that sender's mailing-list emails to Trash (Gmail keeps Trash 30 days, and Bring back moves
  them out again). It never touches an email BotTrack saved as an order, expense, sale or raffle win, a starred
  email, or one whose subject is about an order, shipping, a cancel, a refund, a payment, a win or an account.

Nothing changes in your mail until you press a button. Spam is left alone (unsubscribing from spam tells the
spammer the address is real). This is the only part of BotTrack, besides Link through Gmail, that writes to mail.
"""
import email
import email.header
import email.utils
import imaplib
import ipaddress
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr

from . import db, mail, mailserver

logger = logging.getLogger("jigstream.cleanup")

DAYS = 180  # the first scan's reach; ⋯ scans the whole mailbox
MAX_PER_FOLDER = 20000  # newest mailing-list emails read per folder in one scan
HEADERS = "(UID FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST)])"

# Subjects that are about money, a package, a win or an account: kept even from a mailing list, because stores send
# order and shipping mail from the same address as their ads, and BotTrack reads those.
KEEP_SUBJECT = re.compile(
    r"\b(your order|order\s*(#|no\.?|number|confirm\w*|status|update|placed|received|details|\d)|thanks? for (your )?(order|purchase)|"
    r"receipt|invoice|purchase (confirm\w*|receipt)|confirm(ed|ation)|"
    r"(has |have |been |was )?shipped|shipment|shipping (confirm\w*|update|notice|notification|label)|tracking|"
    r"delivered|delivery (update|attempt|scheduled|exception)|out for delivery|arriving|arrives (today|tomorrow)|has arrived|"
    r"package|ready for pick ?up|cancel\w*|refund\w*|your return|return (label|request|received|started)|"
    r"payment|paid|payout|charged?|billing|your bill|subscription|renew\w*|sold|offer accepted|"
    r"you won|you('ve| have)? won|winner|you('ve| have| were)? (been )?selected|raffle|drawing|chance to buy|your entry|"
    r"verify|verification|password|security|sign[- ]?in|log[- ]?in|your account|statement|tax|1099)\b", re.I)
SAVED_KINDS = ("order", "botting_expense", "sale")


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS cleanup_mail (
            account TEXT, folder TEXT, uidvalidity TEXT, uid INTEGER, message_id TEXT, sender TEXT,
            subject TEXT, date TEXT, starred INTEGER DEFAULT 0, trashed_at REAL,
            PRIMARY KEY (account, folder, uid));
        CREATE INDEX IF NOT EXISTS cleanup_mail_sender ON cleanup_mail(sender);
        CREATE TABLE IF NOT EXISTS cleanup_senders (
            sender TEXT PRIMARY KEY, name TEXT, http TEXT, mailto TEXT, one_click INTEGER DEFAULT 0,
            status TEXT DEFAULT '', note TEXT DEFAULT '', unsub_at REAL, kept INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS cleanup_scans (account TEXT PRIMARY KEY, at REAL, days INTEGER);
    """)


def ensure(con):
    db.setup_once(con, "cleanup", setup)
    return con


# ---------------------------------------------------------------------------------------------------------------
# Reading headers

def unsubscribe_ways(header, post=""):
    """(https link, mailto link, one_click) from a List-Unsubscribe header (and List-Unsubscribe-Post)."""
    links = re.findall(r"<\s*([^>\s]+)\s*>", str(header or "")) or [p.strip() for p in str(header or "").split(",")]
    http = next((u for u in links if u.lower().startswith("https://")), "")
    mailto = next((u for u in links if u.lower().startswith("mailto:")), "")
    one_click = bool(http) and "list-unsubscribe=one-click" in re.sub(r"\s", "", str(post or "")).lower()
    return http, mailto, one_click


def sender_of(value):
    name, addr = parseaddr(str(value or ""))
    return addr.strip().lower(), name.strip().strip('"')


def domain(addr):
    """The sender's main domain: em.target.com and target.com both give target.com."""
    host = (addr or "").rsplit("@", 1)[-1].lower()
    parts = host.split(".")
    two_part = len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac") and len(parts[-1]) == 2
    return ".".join(parts[-3:] if two_part else parts[-2:])


def _uidvalidity(imap):
    try:
        got = imap.response("UIDVALIDITY")[1]
        return (got[0].decode() if isinstance(got[0], bytes) else str(got[0])) if got and got[0] else ""
    except Exception:
        return ""


def _list_uids(imap, gmail, days):
    if gmail:
        q = "unsubscribe -in:spam -in:trash -in:sent -in:drafts" + (f" newer_than:{days}d" if days else "")
        status, data = imap.uid("SEARCH", "X-GM-RAW", mail._quote(q))
        return data[0].split() if status == "OK" and data and data[0] else []
    since = f" SINCE {mail._since(days)}" if days else ""
    try:
        status, data = imap.uid("SEARCH", None, f'HEADER List-Unsubscribe ""{since}')
        if status == "OK":
            return data[0].split() if data and data[0] else []
    except imaplib.IMAP4.error:
        pass
    return mail.generic_search(imap, "unsubscribe", days) or []


def _read_headers(imap, uids):
    """[{uid, message_id, from, subject, date, starred, http, mailto, one_click}] for the emails that are on a list."""
    out = []
    for batch in mail._batches(uids, 200):
        status, data = imap.uid("FETCH", b",".join(batch), HEADERS)
        if status != "OK":
            continue
        for i, part in enumerate(data or []):
            if not isinstance(part, tuple):
                continue
            after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
            meta = part[0] + b" " + after
            uid = re.search(rb"UID (\d+)", meta)
            if not uid:
                continue
            msg = email.message_from_bytes(part[1], policy=policy.compat32)
            if not msg["List-Unsubscribe"]:
                continue
            http, mailto, one_click = unsubscribe_ways(msg["List-Unsubscribe"], msg["List-Unsubscribe-Post"])
            date = ""
            try:
                date = email.utils.parsedate_to_datetime(str(msg["Date"])).isoformat() if msg["Date"] else ""
            except (TypeError, ValueError):
                pass
            subject = str(email.header.make_header(email.header.decode_header(str(msg["Subject"] or ""))))
            sender = str(email.header.make_header(email.header.decode_header(str(msg["From"] or ""))))
            out.append({"uid": int(uid.group(1)), "message_id": str(msg["Message-ID"] or "").strip(), "from": sender,
                        "subject": subject, "date": date, "starred": b"\\Flagged" in meta,
                        "http": http, "mailto": mailto, "one_click": one_click})
    return out


def scan_inbox(con, config, address, password, days=DAYS):
    """Read one inbox's mailing-list headers into cleanup_mail (replacing that inbox's earlier scan). Returns how
    many list emails it found."""
    ensure(con)
    imap = mail.connect(config, address, password, timeout=60)
    found = []
    try:
        gmail = mail.is_gmail(imap)
        boxes = [config.mailbox] if gmail else [f for f, spam in mail.mail_folders(imap) if not spam]
        for folder in boxes:
            if imap.select(folder, readonly=True)[0] != "OK":
                continue
            validity = _uidvalidity(imap)
            uids = sorted(_list_uids(imap, gmail, days), key=int, reverse=True)[:MAX_PER_FOLDER]
            for row in _read_headers(imap, uids):
                found.append((folder, validity, row))
    finally:
        mail._close(imap)
    con.execute("DELETE FROM cleanup_mail WHERE account = ? AND trashed_at IS NULL", (address,))
    newest = {}
    for folder, validity, r in found:
        addr, name = sender_of(r["from"])
        if not addr or mail.bottrack_own(r["subject"]):
            continue
        con.execute("INSERT OR REPLACE INTO cleanup_mail (account, folder, uidvalidity, uid, message_id, sender, subject,"
                    " date, starred) VALUES (?,?,?,?,?,?,?,?,?)",
                    (address, folder, validity, r["uid"], r["message_id"], addr, r["subject"][:300], r["date"],
                     int(r["starred"])))
        if addr not in newest or r["date"] > newest[addr]["date"]:
            newest[addr] = dict(r, name=name)
    for addr, r in newest.items():
        con.execute("INSERT INTO cleanup_senders (sender, name, http, mailto, one_click) VALUES (?,?,?,?,?)"
                    " ON CONFLICT(sender) DO UPDATE SET name = excluded.name,"
                    " http = COALESCE(NULLIF(excluded.http, ''), http), mailto = COALESCE(NULLIF(excluded.mailto, ''), mailto),"
                    " one_click = MAX(one_click, excluded.one_click)",
                    (addr, r["name"][:120], r["http"][:2000], r["mailto"][:500], int(r["one_click"])))
    con.execute("INSERT OR REPLACE INTO cleanup_scans (account, at, days) VALUES (?,?,?)", (address, time.time(), days or 0))
    con.commit()
    logger.info("cleanup scan of %s: %d mailing-list emails from %d senders", address, len(found), len(newest))
    return len(found)


# ---------------------------------------------------------------------------------------------------------------
# What may be cleaned

def protected(con):
    """(Message-IDs BotTrack saved as orders, expenses, sales or raffle wins, their senders' main domains)."""
    ids, domains = set(), set()
    marks = ",".join("?" * len(SAVED_KINDS))
    for r in con.execute(f"SELECT message_id, sender FROM emails WHERE kind IN ({marks})", SAVED_KINDS):
        ids.add((r[0] or "").strip())
        domains.add(domain(sender_of(r[1])[0]))
    for table in ("raffle_wins", "other_wins"):
        try:
            for r in con.execute(f"SELECT message_id FROM {table}"):
                ids.add((r[0] or "").rsplit("|", 1)[0].strip())
        except Exception:
            pass  # that page was never opened on this computer
    ids.discard("")
    domains.discard("")
    return ids, domains


def safe_to_clean(row, saved_ids):
    """True when this list email may go to Trash. Why not otherwise (for the page) via why_kept."""
    return not why_kept(row, saved_ids)


def why_kept(row, saved_ids):
    if row["message_id"] and row["message_id"] in saved_ids:
        return "BotTrack saved it"
    if row["starred"]:
        return "starred"
    if KEEP_SUBJECT.search(row["subject"] or ""):
        return "about an order, account or win"
    return ""


def senders(con, show="todo"):
    """One row per sender, most emails first: {sender, name, count, cleanable, kept_safe, inboxes, newest, subject,
    status, note, kept, way, http, sends_orders}."""
    ensure(con)
    saved_ids, saved_domains = protected(con)
    groups = {}
    for r in con.execute("SELECT * FROM cleanup_mail WHERE trashed_at IS NULL ORDER BY date DESC"):
        g = groups.setdefault(r["sender"], {"count": 0, "cleanable": 0, "inboxes": set(), "newest": r["date"],
                                            "subject": r["subject"], "reasons": {}})
        g["count"] += 1
        g["inboxes"].add(r["account"])
        why = why_kept(r, saved_ids)
        if why:
            g["reasons"][why] = g["reasons"].get(why, 0) + 1
        else:
            g["cleanable"] += 1
    trashed = {r[0]: r[1] for r in con.execute("SELECT sender, COUNT(*) FROM cleanup_mail WHERE trashed_at IS NOT NULL"
                                               " GROUP BY sender")}
    out = []
    for s in con.execute("SELECT * FROM cleanup_senders"):
        g = groups.get(s["sender"])
        if not g and not trashed.get(s["sender"]):
            continue
        g = g or {"count": 0, "cleanable": 0, "inboxes": set(), "newest": "", "subject": "", "reasons": {}}
        status = "kept" if s["kept"] else (s["status"] or "")
        if show == "todo" and (status or not g["count"]):
            continue
        if show == "done" and status not in ("unsubscribed", "open", "failed") and not trashed.get(s["sender"]):
            continue
        if show == "kept" and status != "kept":
            continue
        way = "one click" if s["one_click"] else "email" if s["mailto"] else "their page" if s["http"] else ""
        out.append(dict(sender=s["sender"], name=s["name"] or s["sender"], count=g["count"], cleanable=g["cleanable"],
                        reasons=g["reasons"], inboxes=sorted(g["inboxes"]), newest=g["newest"], subject=g["subject"],
                        status=status, note=s["note"], way=way, http=s["http"], trashed=trashed.get(s["sender"], 0),
                        sends_orders=domain(s["sender"]) in saved_domains))
    out.sort(key=lambda r: (-r["count"], r["name"].lower()))
    return out


def counts(con):
    every = senders(con, "all")
    return {"all": len(every), "todo": sum(1 for r in every if not r["status"] and r["count"]),
            "done": sum(1 for r in every if r["status"] in ("unsubscribed", "open", "failed") or r["trashed"]),
            "kept": sum(1 for r in every if r["status"] == "kept"),
            "emails": sum(r["count"] for r in every if r["status"] != "kept"),
            "cleanable": sum(r["cleanable"] for r in every if r["status"] != "kept")}


def keep(con, sender, on=True):
    ensure(con).execute("UPDATE cleanup_senders SET kept = ? WHERE sender = ?", (int(on), sender))
    con.commit()


def mark_done(con, sender):
    """You finished on the sender's own page."""
    ensure(con).execute("UPDATE cleanup_senders SET status = 'unsubscribed', note = 'on their page', unsub_at = ?"
                        " WHERE sender = ?", (time.time(), sender))
    con.commit()


# ---------------------------------------------------------------------------------------------------------------
# Unsubscribing

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx answer is taken as done; following it could lead anywhere


def public_https(url):
    """True for an https link to a public address (never this Mac, the home network or a link-local address)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            return False
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except (ValueError, OSError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


def one_click(url, timeout=20):
    """POST List-Unsubscribe=One-Click (RFC 8058). Returns "" when the list took it, else why not."""
    if not public_https(url):
        return "the unsubscribe link isn't a public https address"
    req = urllib.request.Request(url, data=b"List-Unsubscribe=One-Click", method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "BotTrack"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
            return "" if resp.status < 400 else f"the list answered {resp.status}"
    except urllib.error.HTTPError as e:
        return "" if 300 <= e.code < 400 else f"the list answered {e.code}"
    except (urllib.error.URLError, OSError) as e:
        return f"couldn't reach the list ({getattr(e, 'reason', e)})"


def mailto_message(link, sender):
    """The unsubscribe email a mailto: link asks for, sent from `sender`."""
    parts = urllib.parse.urlsplit(link)
    to = urllib.parse.unquote(parts.path)
    q = {k.lower(): v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
    msg = EmailMessage()
    msg["From"], msg["To"] = sender, to
    msg["Subject"] = (q.get("subject") or "Unsubscribe")[:200]
    msg.set_content(q.get("body") or "Unsubscribe")
    return msg


def send_mailto(config, link, account):
    password = dict(config.accounts).get(account)
    if not password:
        return f"{account} isn't connected any more"
    msg = mailto_message(link, account)
    if "@" not in msg["To"]:
        return "the unsubscribe address is broken"
    try:
        s = mailserver.open_smtp(config, account)
        try:
            mailserver.smtp_login(s, account, password)
            s.send_message(msg)
        finally:
            try:
                s.quit()
            except Exception:
                pass
    except Exception as e:
        return f"couldn't send the unsubscribe email ({e})"
    return ""


def unsubscribe(con, config, sender):
    """Unsubscribe from one sender's list. Returns its new status: unsubscribed, open (finish on their page) or
    failed."""
    s = ensure(con).execute("SELECT * FROM cleanup_senders WHERE sender = ?", (sender,)).fetchone()
    if not s:
        return "failed"
    account = (con.execute("SELECT account FROM cleanup_mail WHERE sender = ? ORDER BY date DESC LIMIT 1",
                           (sender,)).fetchone() or [""])[0]
    status, note = "failed", "this list gives no way to unsubscribe"
    if s["one_click"] and s["http"]:
        why = one_click(s["http"])
        status, note = ("unsubscribed", "one click") if not why else ("failed", why)
    if status != "unsubscribed" and s["mailto"] and account:
        why = send_mailto(config, s["mailto"], account)
        status, note = ("unsubscribed", f"emailed from {account}") if not why else ("failed", why)
    if status != "unsubscribed" and s["http"]:
        status, note = "open", "finish on their page"
    con.execute("UPDATE cleanup_senders SET status = ?, note = ?, unsub_at = ? WHERE sender = ?",
                (status, note[:200], time.time(), sender))
    con.commit()
    logger.info("unsubscribe %s: %s (%s)", domain(sender), status, note)
    return status


# ---------------------------------------------------------------------------------------------------------------
# Moving mail to Trash and back

def trash_folder(imap):
    """The Trash folder's name (found by its \\Trash flag, since Gmail and others localize it), or None."""
    named = None
    for flags, name, last in mail._listed(imap):
        if b"\\trash" in flags:
            return name
        if last in ("trash", "deleted items", "deleted messages", "bin") and not named:
            named = name
    return named


def _caps(imap):
    return {c.upper() if isinstance(c, str) else str(c).upper() for c in (getattr(imap, "capabilities", None) or ())}


def _move(imap, uids, to):
    """Move UIDs out of the selected folder (opened for writing) into folder `to`."""
    if not uids:
        return True
    ok = True
    for batch in mail._batches([str(u).encode() for u in uids], 200):
        ids = b",".join(batch)
        if "MOVE" in _caps(imap):
            ok &= imap.uid("MOVE", ids, to)[0] == "OK"
        else:
            if imap.uid("COPY", ids, to)[0] != "OK":
                ok = False
                continue
            imap.uid("STORE", ids, "+FLAGS.SILENT", "(\\Deleted)")
            if "UIDPLUS" in _caps(imap):
                imap.uid("EXPUNGE", ids)
            else:
                imap.expunge()
    return ok


def clean(con, config, sender):
    """Move the sender's cleanable list emails to Trash in every inbox. Returns how many were moved."""
    saved_ids, _ = protected(ensure(con))
    rows = [r for r in con.execute("SELECT * FROM cleanup_mail WHERE sender = ? AND trashed_at IS NULL", (sender,))
            if safe_to_clean(r, saved_ids)]
    moved = 0
    by_box = {}
    for r in rows:
        by_box.setdefault((r["account"], r["folder"]), []).append(r)
    for (account, folder), items in by_box.items():
        password = dict(config.accounts).get(account)
        if not password:
            continue
        imap = mail.connect(config, account, password, timeout=60)
        try:
            trash = trash_folder(imap)
            if not trash or imap.select(folder, readonly=False)[0] != "OK":
                logger.warning("cleanup: no Trash folder or can't open %s on %s", folder, account)
                continue
            if _uidvalidity(imap) and items[0]["uidvalidity"] and _uidvalidity(imap) != items[0]["uidvalidity"]:
                uids = [u for u in (mail.uid_for_message_id(imap, r["message_id"]) for r in items if r["message_id"]) if u]
                uids = [int(u) for u in uids]
            else:
                uids = [r["uid"] for r in items]
            if _move(imap, uids, trash):
                now = time.time()
                for r in items:
                    con.execute("UPDATE cleanup_mail SET trashed_at = ? WHERE account = ? AND folder = ? AND uid = ?",
                                (now, account, folder, r["uid"]))
                con.commit()
                moved += len(items)
        finally:
            mail._close(imap)
    logger.info("cleanup %s: %d emails moved to Trash", domain(sender), moved)
    return moved


def bring_back(con, config, sender):
    """Move the emails Clean up sent to Trash back to the inbox. Returns how many came back."""
    rows = ensure(con).execute("SELECT * FROM cleanup_mail WHERE sender = ? AND trashed_at IS NOT NULL", (sender,)).fetchall()
    back = 0
    for account in {r["account"] for r in rows}:
        password = dict(config.accounts).get(account)
        if not password:
            continue
        mine = [r for r in rows if r["account"] == account and r["message_id"]]
        imap = mail.connect(config, account, password, timeout=60)
        try:
            trash = trash_folder(imap)
            if not trash or imap.select(trash, readonly=False)[0] != "OK":
                continue
            found = [(r, mail.uid_for_message_id(imap, r["message_id"])) for r in mine]
            uids = [int(u) for _, u in found if u]
            if _move(imap, uids, "INBOX"):
                for r, u in found:
                    if u:
                        con.execute("DELETE FROM cleanup_mail WHERE account = ? AND folder = ? AND uid = ?",
                                    (account, r["folder"], r["uid"]))
                con.commit()
                back += len(uids)
        finally:
            mail._close(imap)
    logger.info("cleanup %s: %d emails brought back", domain(sender), back)
    return back


# ---------------------------------------------------------------------------------------------------------------
# Background runs (scanning many inboxes and acting on many senders takes a while)

state = {"lock": threading.Lock(), "running": False, "what": "", "step": "", "done": "", "problems": []}


def _start(target, *args):
    with state["lock"]:
        if state["running"]:
            return False
        state.update(running=True, step="", done="", problems=[])
    def run():
        try:
            target(*args)
        except Exception as e:
            logger.exception("inbox cleanup run failed")
            state["problems"].append(str(e))
        finally:
            state["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return True


def run_scan(db_path, config, days):
    con = ensure(db.connect(db_path))
    state["what"], total = "Scanning", 0
    for address, password in config.accounts:
        state["step"] = address
        try:
            total += scan_inbox(con, config, address, password, days)
        except Exception as e:
            logger.warning("cleanup scan failed for %s: %s", address, e)
            state["problems"].append(f"{address}: {e}")
    state["done"] = f"Found {total:,} mailing-list emails."


def run_act(db_path, config, picked, do_unsub, do_clean):
    con = ensure(db.connect(db_path))
    state["what"] = "Cleaning up"
    unsub = opened = failed = moved = 0
    for i, sender in enumerate(picked, 1):
        state["step"] = f"{i} of {len(picked)}"
        if do_unsub:
            status = unsubscribe(con, config, sender)
            unsub += status == "unsubscribed"
            opened += status == "open"
            failed += status == "failed"
        if do_clean:
            try:
                moved += clean(con, config, sender)
            except Exception as e:
                state["problems"].append(f"{sender}: {e}")
    bits = []
    if do_unsub:
        bits.append(f"Unsubscribed from {unsub}")
        if opened:
            bits.append(f"{opened} need you to finish on their page")
        if failed:
            bits.append(f"{failed} couldn't be unsubscribed")
    if do_clean:
        bits.append(f"{moved:,} emails moved to Trash")
    state["done"] = ". ".join(bits) + "."


def run_back(db_path, config, sender):
    con = ensure(db.connect(db_path))
    state["what"], state["step"] = "Bringing back", sender
    state["done"] = f"{bring_back(con, config, sender):,} emails are back in your inbox."


def _blueprint():
    from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request

    from .config import Config

    bp = Blueprint("cleanup", __name__)

    def con():
        return ensure(db.connect(current_app.config["DB_PATH"]))

    @bp.get("/cleanup")
    def page():
        show = request.args.get("show", "todo")
        show = show if show in ("todo", "done", "kept", "all") else "todo"
        c = con()
        scans = c.execute("SELECT MIN(at), MAX(days) FROM cleanup_scans").fetchone()
        return render_template("cleanup.html", rows=senders(c, show), show=show, counts=counts(c), state=state,
                               inboxes=len(Config.from_env().accounts), scanned=scans[0], days=DAYS)

    @bp.get("/cleanup/state")
    def run_state():
        return jsonify(running=state["running"], what=state["what"], step=state["step"], done=state["done"])

    @bp.post("/cleanup/scan")
    def scan():
        config = Config.from_env()
        days = request.form.get("days", type=int)
        days = None if days == 0 else (days or DAYS)
        if config.accounts:
            _start(run_scan, current_app.config["DB_PATH"], config, days)
        return redirect("/cleanup")

    @bp.post("/cleanup/act")
    def act():
        picked = [s for s in request.form.getlist("sender") if s][:500]
        do = request.form.get("do", "both")
        if picked:
            _start(run_act, current_app.config["DB_PATH"], Config.from_env(), picked, do in ("both", "unsub"),
                   do in ("both", "clean"))
        else:
            flash("Tick at least one sender first.")
        return redirect(request.referrer or "/cleanup")

    @bp.post("/cleanup/keep")
    def keep_sender():
        keep(con(), request.form.get("sender", ""), request.form.get("keep", "1") == "1")
        return redirect(request.referrer or "/cleanup")

    @bp.post("/cleanup/finished")
    def finished():
        mark_done(con(), request.form.get("sender", ""))
        return redirect(request.referrer or "/cleanup")

    @bp.post("/cleanup/back")
    def back():
        sender = request.form.get("sender", "")
        if sender:
            _start(run_back, current_app.config["DB_PATH"], Config.from_env(), sender)
        return redirect(request.referrer or "/cleanup")

    return bp


bp = _blueprint()

