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
from html.parser import HTMLParser

from . import db, mail, mailserver

logger = logging.getLogger("jigstream.cleanup")

DAYS = 180  # the first scan's reach; ⋯ scans the whole mailbox
MAX_PER_FOLDER = 20000  # newest mailing-list emails read per folder in one scan
HEADERS = ("(UID FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM TO SUBJECT DATE LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST"
           " X-ORIGINAL-TO X-FORWARDED-FOR X-FORWARDED-TO)])")
MAX_BODIES = 20000  # forwarded emails downloaded per folder in one scan to find the unsubscribe link in them
# Inboxes that forward here (Outlook rules) and Apple's relays: their mail has the store's footer, not its headers.
FORWARDERS = {"outlook.com", "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
              "privaterelay.appleid.com"}
RELAY = re.compile(r"^(.+?)_at_(.+?)_[a-z0-9]{4,}@(?:icloud\.com|privaterelay\.appleid\.com)$", re.I)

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
        CREATE TABLE IF NOT EXISTS cleanup_subs (
            sender TEXT, subscriber TEXT, status TEXT DEFAULT '', note TEXT DEFAULT '', link TEXT DEFAULT '', at REAL,
            PRIMARY KEY (sender, subscriber));
    """)
    have = {r[1] for r in con.execute("PRAGMA table_info(cleanup_mail)")}
    for col, decl in (("subscriber", "TEXT DEFAULT ''"), ("http", "TEXT DEFAULT ''"), ("mailto", "TEXT DEFAULT ''"),
                      ("one_click", "INTEGER DEFAULT 0"), ("in_body", "INTEGER DEFAULT 0")):
        if col not in have:
            con.execute(f"ALTER TABLE cleanup_mail ADD COLUMN {col} {decl}")


def ensure(con):
    db.setup_once(con, "cleanup2", setup)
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
    """(the store's own address, its name). A Hide My Email relay (news_at_em_shop_com_x1y2@icloud.com) gives
    the store behind it (news@em.shop.com), so every alias of one store counts as one sender."""
    name, addr = parseaddr(str(value or ""))
    addr = addr.strip().lower()
    m = RELAY.match(addr)
    if m:
        addr = f"{m.group(1)}@{m.group(2).replace('_', '.')}"
    return addr, name.strip().strip('"')


def domain(addr):
    """The sender's main domain: em.target.com and target.com both give target.com (relays too)."""
    host = sender_of(f"<{addr}>")[0].rsplit("@", 1)[-1] if "@" in (addr or "") else (addr or "").lower()
    parts = host.split(".")
    two_part = len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac") and len(parts[-1]) == 2
    return ".".join(parts[-3:] if two_part else parts[-2:])


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._text = dict(attrs).get("href") or "", []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href.strip(), " ".join("".join(self._text).split())))
            self._href = None


UNSUB_TEXT = re.compile(r"unsubscribe|opt[\s-]?out|stop (receiving|getting)|email preferences|manage (your )?"
                        r"(email|subscriptions?|preferences|communication)|update (your )?preferences", re.I)
UNSUB_HREF = re.compile(r"unsub|opt-?out|optout|preferences|email-?pref|subscription", re.I)


def body_link(html, plain=""):
    """The unsubscribe link in an email's footer (what a forward keeps when its headers are gone), or ""."""
    best = ""
    if html:
        p = _Links()
        try:
            p.feed(html)
        except Exception:
            pass
        for href, text in p.links:
            if not href.lower().startswith(("https://", "http://")):
                continue
            if re.search(r"unsubscribe", text, re.I):
                return href
            if not best and (UNSUB_TEXT.search(text) or UNSUB_HREF.search(href)):
                best = href
    if not best and plain:
        m = re.search(r"unsubscribe[^\n]{0,80}?(https?://\S+)", plain, re.I) or \
            re.search(r"(https?://\S*(?:unsub|optout|opt-out)\S*)", plain, re.I)
        best = m.group(1).rstrip(">).,]") if m else ""
    return best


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
    return mail.generic_search(imap, "unsubscribe", days) or []


def _decoded(value):
    return str(email.header.make_header(email.header.decode_header(str(value or ""))))


def _date(value):
    try:
        return email.utils.parsedate_to_datetime(str(value)).isoformat() if value else ""
    except (TypeError, ValueError, IndexError):
        return ""


def _first(text):
    return (mail.ADDRESS.findall(text or "") or [""])[0].lower()


def looks_forwarded(msg, own):
    """An email another inbox passed along (an Outlook forward, a Hide My Email relay, Gmail forwarding)."""
    addr = parseaddr(str(msg["From"] or ""))[1].lower()
    return bool(mail.FORWARD_SUBJECT.match(_decoded(msg["Subject"])) or msg["X-Forwarded-For"] or msg["X-Forwarded-To"]
                or addr in own or addr.rsplit("@", 1)[-1] in FORWARDERS)


def _read_headers(imap, uids, own=()):
    """(list emails [{uid, message_id, from, subject, date, starred, subscriber, http, mailto, one_click}],
    UIDs of forwarded emails with no List-Unsubscribe header, whose footers need reading)."""
    out, forwarded = [], []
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
                if looks_forwarded(msg, own):
                    forwarded.append(uid.group(1))
                continue
            http, mailto, one_click = unsubscribe_ways(msg["List-Unsubscribe"], msg["List-Unsubscribe-Post"])
            out.append({"uid": int(uid.group(1)), "message_id": str(msg["Message-ID"] or "").strip(),
                        "from": _decoded(msg["From"]), "subject": _decoded(msg["Subject"]), "date": _date(msg["Date"]),
                        "starred": b"\\Flagged" in meta, "subscriber": _first(mail.original_recipients(msg)),
                        "http": http, "mailto": mailto, "one_click": one_click, "in_body": False})
    return out, forwarded


def _read_forwards(imap, uids):
    """List emails among forwarded ones: the original sender from the forward block, the address the store wrote
    to, and the unsubscribe link from the footer. Emails with no such link aren't on a list."""
    out = []
    for batch in mail._batches(uids, 25):
        status, data = imap.uid("FETCH", b",".join(batch), "(UID FLAGS BODY.PEEK[])")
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
            try:
                msg = email.message_from_bytes(part[1], policy=policy.default)
                html, plain = mail._parts(msg)
            except Exception:
                continue
            link = body_link(html, plain)
            if not link:
                continue
            text = mail.message_text(msg)
            fwd = mail.forwarded_headers(text) if (mail.FORWARD_SUBJECT.match(str(msg["Subject"] or ""))
                                                   or mail.FORWARD_MARK.search(text[:4000])) else {}
            subject = str(msg["Subject"] or "")
            out.append({"uid": int(uid.group(1)), "message_id": str(msg["Message-ID"] or "").strip(),
                        "from": fwd.get("from") or str(msg["From"] or ""),
                        "subject": fwd.get("subject") or mail.FORWARD_SUBJECT.sub("", subject).strip() or subject,
                        "date": _date(msg["Date"]), "starred": b"\\Flagged" in meta,
                        "subscriber": _first(mail.original_recipients(msg, fwd)),
                        "http": link, "mailto": "", "one_click": False, "in_body": True})
    return out


def scan_inbox(con, config, address, password, days=DAYS):
    """Read one inbox's mailing-list emails into cleanup_mail (replacing that inbox's earlier scan): headers for
    mail straight from a list, and the footer of forwarded mail (Outlook forwards, Hide My Email relays) whose
    list headers were lost on the way. Returns how many list emails it found."""
    ensure(con)
    own = {a.lower() for a, _ in config.accounts}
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
            rows, forwarded = _read_headers(imap, uids, own)
            rows += _read_forwards(imap, forwarded[:MAX_BODIES])
            found += [(folder, validity, r) for r in rows]
    finally:
        mail._close(imap)
    con.execute("DELETE FROM cleanup_mail WHERE account = ? AND trashed_at IS NULL", (address,))
    newest = {}
    for folder, validity, r in found:
        addr, name = sender_of(r["from"])
        if not addr or addr in own or mail.bottrack_own(r["subject"]):
            continue
        con.execute("INSERT OR REPLACE INTO cleanup_mail (account, folder, uidvalidity, uid, message_id, sender, subject,"
                    " date, starred, subscriber, http, mailto, one_click, in_body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (address, folder, validity, r["uid"], r["message_id"], addr, r["subject"][:300], r["date"],
                     int(r["starred"]), r["subscriber"] or address, r["http"][:2000], r["mailto"][:500],
                     int(r["one_click"]), int(r["in_body"])))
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
    """One row per store address (every Hide My Email alias and forward of it together), most emails first:
    {sender, name, count, cleanable, reasons, inboxes, newest, subject, status, note, way, http, trashed,
    sends_orders, subs: [{subscriber, status, note, link}] per address the store writes to, pending: subs to finish
    on their page}."""
    ensure(con)
    saved_ids, saved_domains = protected(con)
    groups = {}
    for r in con.execute("SELECT * FROM cleanup_mail WHERE trashed_at IS NULL ORDER BY date DESC"):
        g = groups.setdefault(r["sender"], {"count": 0, "cleanable": 0, "inboxes": set(), "newest": r["date"],
                                            "subject": r["subject"], "reasons": {}, "subs": set(), "ways": set()})
        g["count"] += 1
        g["inboxes"].add(r["account"])
        g["subs"].add(r["subscriber"] or r["account"])
        g["ways"].add("one click" if r["one_click"] else "email" if r["mailto"] else
                      "footer link" if r["in_body"] else "their page" if r["http"] else "")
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
        g = g or {"count": 0, "cleanable": 0, "inboxes": set(), "newest": "", "subject": "", "reasons": {},
                  "subs": set(), "ways": set()}
        status = "kept" if s["kept"] else (s["status"] or "")
        if show == "todo" and (status or not g["count"]):
            continue
        if show == "done" and status not in ("unsubscribed", "open", "failed") and not trashed.get(s["sender"]):
            continue
        if show == "kept" and status != "kept":
            continue
        way = next((w for w in ("one click", "email", "footer link", "their page") if w in g["ways"]), "")
        subs = [dict(r) for r in con.execute("SELECT * FROM cleanup_subs WHERE sender = ? ORDER BY subscriber",
                                             (s["sender"],))]
        known = {x["subscriber"] for x in subs}
        subs += [{"subscriber": a, "status": "", "note": "", "link": ""} for a in sorted(g["subs"] - known)]
        out.append(dict(sender=s["sender"], name=s["name"] or s["sender"], count=g["count"], cleanable=g["cleanable"],
                        reasons=g["reasons"], inboxes=sorted(g["inboxes"]), newest=g["newest"], subject=g["subject"],
                        status=status, note=s["note"], way=way, http=s["http"], trashed=trashed.get(s["sender"], 0),
                        sends_orders=domain(s["sender"]) in saved_domains, subs=subs,
                        pending=[x for x in subs if x["status"] == "open" and x["link"]]))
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
    con.execute("UPDATE cleanup_subs SET status = 'unsubscribed', note = 'on their page' WHERE sender = ? AND status = 'open'",
                (sender,))
    con.commit()


# ---------------------------------------------------------------------------------------------------------------
# Unsubscribing

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx answer is taken as done; following it could lead anywhere


def public_https(url, schemes=("https",)):
    """True for a link to a public address (never this Mac, the home network or a link-local address)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in schemes or not parts.hostname:
            return False
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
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


DONE_PAGE = re.compile(r"(you('ve| have)?( been| successfully been)? (successfully )?(unsubscribed|removed|opted out)|"
                       r"(successfully|now) unsubscribed|unsubscribed successfully|unsubscribe (was )?successful|"
                       r"(you|your email|your address|you're|you are) (has been |have been |will be |will |is |are )?no longer "
                       r"(receive|be receiving|get|subscribed|on)|removed from (our|the|this|all) (\w+ )?(mailing |email )?lists?|"
                       r"you('re| are) (now )?unsubscribed|your preferences have been (saved|updated))", re.I)
VISIT_MAX = 400_000


def visit(url, timeout=20):
    """Open a footer unsubscribe link the way a click does (GET, following up to 6 redirects, each checked to be a
    public address). Many lists unsubscribe on the click and say so; others show a page with a button.
    Returns (done, why)."""
    for _ in range(7):
        if not public_https(url, ("https", "http")):
            return False, "the link isn't a public web address"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh) BotTrack", "Accept": "text/html"})
        try:
            resp = urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if 300 <= e.code < 400 and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                continue
            return False, f"their page answered {e.code}"
        except (urllib.error.URLError, OSError) as e:
            return False, f"couldn't reach their page ({getattr(e, 'reason', e)})"
        with resp:
            body = resp.read(VISIT_MAX).decode(resp.headers.get_content_charset() or "utf-8", "replace")
        text = mail.html_to_text(body) if "<" in body else body
        return (True, "") if DONE_PAGE.search(text) else (False, "their page asks you to confirm")
    return False, "their link redirects too many times"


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


def unsubscribe_one(config, row, subscriber):
    """Unsubscribe one address from a list, using that address's own newest email (each address has its own
    link). Returns (status, note, link to finish on)."""
    own = {a.lower() for a, _ in config.accounts}
    if row["one_click"] and row["http"]:
        why = one_click(row["http"])
        if not why:
            return "unsubscribed", "one click", ""
    if row["mailto"] and subscriber.lower() in own:
        why = send_mailto(config, row["mailto"], subscriber.lower())
        if not why:
            return "unsubscribed", "emailed", ""
    if row["http"]:
        done, why = visit(row["http"])
        if done:
            return "unsubscribed", "their page said so", ""
        return "open", why, row["http"]
    if row["mailto"]:
        return "failed", f"the list only takes an email from {subscriber}, which BotTrack can't send from", ""
    return "failed", "this list gives no way to unsubscribe", ""


def unsubscribe(con, config, sender):
    """Unsubscribe every address the sender writes to (each Hide My Email alias, each forwarding inbox). Returns
    the sender's new status: unsubscribed (all of them), open (some need finishing on their page) or failed."""
    if not ensure(con).execute("SELECT 1 FROM cleanup_senders WHERE sender = ?", (sender,)).fetchone():
        return "failed"
    newest = {}
    for r in con.execute("SELECT * FROM cleanup_mail WHERE sender = ? ORDER BY date DESC", (sender,)):
        newest.setdefault((r["subscriber"] or r["account"]).lower(), r)
    done = {r[0] for r in con.execute("SELECT subscriber FROM cleanup_subs WHERE sender = ? AND status = 'unsubscribed'",
                                      (sender,))}
    tally = {"unsubscribed": len(done & set(newest)), "open": 0, "failed": 0}
    last = ""
    for sub, r in newest.items():
        if sub in done:
            continue
        status, note, link = unsubscribe_one(config, r, sub)
        tally[status] += 1
        last = note
        con.execute("INSERT OR REPLACE INTO cleanup_subs (sender, subscriber, status, note, link, at) VALUES (?,?,?,?,?,?)",
                    (sender, sub, status, note[:200], link[:2000], time.time()))
    n = len(newest)
    status = "unsubscribed" if tally["unsubscribed"] == n else "open" if tally["open"] else \
        "unsubscribed" if tally["unsubscribed"] else "failed"
    if n > 1:
        bits = [f"{tally['unsubscribed']} of {n} addresses unsubscribed"]
        if tally["open"]:
            bits.append(f"{tally['open']} to finish on their page")
        if tally["failed"]:
            bits.append(f"{tally['failed']} didn't work")
        note = ", ".join(bits)
    else:
        note = last or "already unsubscribed"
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
        if request.form.get("all") == "1":  # "All" ticked: every sender in that view, however many
            show = request.form.get("show", "todo")
            picked = [r["sender"] for r in senders(con(), show if show in ("todo", "done", "all") else "todo")
                      if r["status"] != "kept"]
        else:
            picked = list(dict.fromkeys(s for s in request.form.getlist("sender") if s))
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

