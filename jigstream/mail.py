"""Fetch candidate order and receipt emails over IMAP, from Gmail or any other mail server."""

import email
import imaplib
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from email import policy
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from . import mailserver


logger = logging.getLogger("jigstream.mail")


@dataclass
class Email:
    message_id: str
    sender: str
    subject: str
    date: str  # ISO 8601, or "" when the header is missing
    body: str
    account: str = ""  # the inbox it was read from
    to: str = ""  # the address the email was sent to (a profile's email that forwards here)
    images: list = field(default_factory=list)  # [(alt text, url)] of the pictures in it, for product photos
    header_only: bool = False  # only its headers were read (fetch_emails' skip_head said so); body is empty


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "head", "title"}
    BLOCK = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table", "td", "th"}
    # Cents drawn small next to the dollars ($45<sup>00</sup>, Amazon's a-price-fraction): without the dot they
    # read as $4500.
    CENTS = re.compile(r"fraction|cents?\b|decimal|price-small|price__cents", re.I)

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0
        self._cents = []  # one entry per open tag: is it a cents tag?

    def handle_starttag(self, tag, attrs):
        if tag not in ("br", "img", "hr", "meta", "input", "wbr"):
            self._cents.append(tag == "sup" or bool(self.CENTS.search(dict(attrs).get("class") or "")))
        if tag == "a":
            href = dict(attrs).get("href") or ""
            # Tracking numbers often only appear inside carrier links.
            if re.search(r"track|ups\.com|usps\.com|fedex\.com|dhl\.", href, re.I):
                self.parts.append(f" [{href}] ")
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n" if tag != "td" else " | ")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag not in ("br", "img", "hr", "meta", "input", "wbr") and self._cents:
            self._cents.pop()

    def handle_data(self, data):
        if self._skip:
            return
        if self._cents and self._cents[-1] and re.fullmatch(r"\s*\d{2}\s*", data):
            before = "".join(self.parts[-3:]).rstrip()
            if re.search(r"[$\u00a3\u20ac]\s?\d[\d,]*$", before):
                self.parts[-1] = self.parts[-1].rstrip()
                data = "." + data.strip()
        self.parts.append(data)


def html_to_text(html):
    parser = _TextExtractor()
    parser.feed(html)
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def readable(text):
    """Email text for people to read. html_to_text marks table cells with " | " so the AI can tell columns apart;
    order emails are tables inside tables, which leaves rows of bars between the words. Here each line keeps its
    words, cells side by side with a little space and no bars, and empty layout rows are dropped."""
    out, blank = [], False
    for line in (text or "").splitlines():
        cells = [c.strip() for c in line.split(" | ")]
        cells = [re.sub(r"^\|+\s*|\s*\|+$", "", c).strip() for c in cells]
        cells = [c for c in cells if c and not re.fullmatch(r"[|\s]+", c)]
        if not cells:
            if out and not blank:
                out.append("")
                blank = True
            continue
        out.append("   ".join(cells))
        blank = False
    return "\n".join(out).strip()


class _Images(HTMLParser):
    """The pictures in an email that could be products: no tracking pixels, spacers, logos or icons."""
    SMALL = re.compile(r"^\s*([0-9]|[1-4][0-9])(px)?\s*$")
    NOT_PRODUCT = re.compile(r"logo|icon|pixel|spacer|track|beacon|social|facebook|twitter|instagram|badge|banner|"
                             r"header|footer|button|arrow|star|rating|app-?store|google-?play", re.I)

    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag != "img":
            return
        a = dict(attrs)
        src, alt = (a.get("src") or "").strip(), (a.get("alt") or a.get("title") or "").strip()
        if not src.startswith("https://") or self.NOT_PRODUCT.search(src + " " + alt):
            return
        if any(self.SMALL.match(a.get(k) or "x") for k in ("width", "height")):
            return
        self.found.append((alt[:200], src[:600]))


def images_in(html):
    parser = _Images()
    try:
        parser.feed(html or "")
    except Exception:
        return []
    return parser.found[:30]


def message_text(msg):
    """Best readable text for a message: the HTML part (receipts put the
    details there), falling back to plain text."""
    html, plain = _parts(msg)
    if html:
        return html_to_text(html)
    return (plain or "").strip()


def _parts(msg):
    html = plain = None
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            content = part.get_payload(decode=True).decode("utf-8", "replace")
        if ctype == "text/html" and html is None:
            html = content
        elif ctype == "text/plain" and plain is None:
            plain = content
    return html, plain


ADDRESS = re.compile(r"[\w.+'=-]+@[\w-]+(?:\.[\w-]+)+")
FORWARD_SUBJECT = re.compile(r"^\s*((fwd?|fw|tr|wg|rv)\s*:\s*|\[fwd?:?\s*)+", re.I)
FORWARD_MARK = re.compile(r"-{2,}\s*(forwarded message|original message|message transf\w+)\s*-{2,}|"
                          r"^\s*begin forwarded message:", re.I | re.M)
FORWARD_HEADER = re.compile(r"^\s*\*?(from|sent|date|to|subject|cc)\s*:\s*\*?\s*(.*)$", re.I)


def _clean_address_text(text):
    # Outlook writes "Target <mailto:orders@target.com>" or "orders@target.com [mailto:orders@target.com]".
    text = re.sub(r"\s*\[mailto:[^\]]*\]", "", text, flags=re.I)
    return re.sub(r"mailto:", "", text, flags=re.I).strip()


def _forward_date(text):
    text = re.sub(r"\s+at\s+", " ", (text or "").strip())
    try:
        return parsedate_to_datetime(text).isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    from datetime import datetime
    for fmt in ("%A, %B %d, %Y %I:%M %p", "%a, %b %d, %Y %I:%M %p", "%B %d, %Y %I:%M:%S %p %Z",
                "%B %d, %Y %I:%M %p", "%a, %b %d, %Y, %I:%M %p", "%m/%d/%Y %I:%M %p"):
        try:
            return datetime.strptime(text[:40].strip(), fmt).isoformat()
        except ValueError:
            pass
    return ""


def forwarded_headers(body):
    """The original From / To / Subject / Date of a forwarded email, read from the block that Gmail,
    Outlook and Apple Mail put at the top of a forward. {} when the body has no such block."""
    lines = (body or "").splitlines()[:80]
    mark = FORWARD_MARK.search("\n".join(lines))
    start = "\n".join(lines)[:mark.end()].count("\n") + 1 if mark else 0
    found, key = {}, None
    for line in lines[start:start + 30]:
        clean = line.strip(" |").lstrip("> ").strip()
        m = FORWARD_HEADER.match(clean)
        if m:
            key = m.group(1).lower()
            key = "date" if key == "sent" else key
            if key not in found:
                found[key] = _clean_address_text(m.group(2))
            continue
        if found and not clean:
            continue
        if found:
            if key in ("to", "cc") and ADDRESS.search(clean) and ":" not in clean[:12]:
                found[key] += " " + _clean_address_text(clean)  # a To list wrapped onto the next line
                continue
            break
    # Without a "Forwarded message" line, only trust a block that looks like one: From plus Subject or Sent.
    if not mark and not ("from" in found and ("subject" in found or "date" in found)):
        return {}
    return found if "from" in found else {}


def original_recipients(msg, forwarded=None):
    """Who the store really sent this to, best first: the address in a forwarded block, then X-Original-To, then To,
    then Gmail's X-Forwarded-For and Delivered-To (the inboxes it was forwarded through). iCloud Hide My Email keeps
    the hidden address (the store account's email) in To; when that inbox forwards on to another Gmail, X-Forwarded-For
    names the forwarding Gmail, which is yours and not the account the order was placed with, so To comes first."""
    out = []
    for text in ((forwarded or {}).get("to"), msg["X-Original-To"], msg["To"],
                 (str(msg["X-Forwarded-For"] or "").split() or [""])[0], msg["Delivered-To"]):
        for a in ADDRESS.findall(str(text or "")):
            if a.lower() not in out:
                out.append(a.lower())
    return ", ".join(out)


# Emails BotTrack itself sends: Send logs, provider ideas, shared learning, access requests, keys and the link
# notes. A friend's logs can hold their orders, so these are never read as orders, expenses or sales.
OWN_SUBJECTS = ("BotTrack logs", "BotTrack provider suggestion", "BotTrack shared learning", "BotTrack training pack",
                "BotTrack shared steps", "BotTrack access request", "BotTrack link ", "Your BotTrack key")


def bottrack_own(subject):
    """True for an email BotTrack sent (see OWN_SUBJECTS), forwarded or not."""
    return re.sub(r"^((re|fwd?|fw)\s*:\s*)+", "", (subject or "").strip(), flags=re.I).startswith(OWN_SUBJECTS)


def parse_message(raw):
    msg = email.message_from_bytes(raw, policy=policy.default)
    date = ""
    if msg["Date"]:
        try:
            date = parsedate_to_datetime(str(msg["Date"])).isoformat()
        except (TypeError, ValueError):
            pass
    body = message_text(msg)
    sender, subject = str(msg["From"] or ""), str(msg["Subject"] or "")
    forwarded = forwarded_headers(body) if (FORWARD_SUBJECT.match(subject) or FORWARD_MARK.search(body[:4000])) else {}
    if forwarded:
        # A forward from Outlook (or by hand): the store's own sender and subject are inside.
        sender = forwarded.get("from") or sender
        subject = forwarded.get("subject") or subject
        date = date if not forwarded.get("date") else (_forward_date(forwarded["date"]) or date)
    return Email(
        message_id=str(msg["Message-ID"] or "").strip(),
        sender=sender,
        subject=FORWARD_SUBJECT.sub("", subject).strip() or subject,
        date=date,
        body=body,
        to=original_recipients(msg, forwarded),
        images=images_in(_parts(msg)[0]),
    )


def _quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _batches(items, size):
    for i in range(0, len(items), size):
        yield items[i : i + size]


TOO_MANY = "simultaneous connections"
LOGIN_WAITS = (5, 15, 30)  # seconds to wait before signing in again when Gmail says too many are open


def login(imap, address, password, waits=LOGIN_WAITS):
    """Sign in (with a password, or Sign in with Microsoft), waiting and trying again when the server says the
    inbox already has too many connections open (Gmail allows 15 per account, shared with phones and mail apps).
    Other errors go straight back."""
    for wait in (*waits, None):
        try:
            return mailserver.imap_login(imap, address, password)
        except imaplib.IMAP4.error as e:
            if wait is None or TOO_MANY not in str(e).lower():
                raise
            logger.warning("%s has too many connections open; trying again in %ss", address, wait)
            time.sleep(wait)


def connect(config, address, password, timeout=30, server=None):
    """A signed-in, read-only-use IMAP connection to the inbox's own server. imap.bt_gmail says whether Gmail's
    own search can be used. Raises RuntimeError (with the reason) when signing in fails."""
    server = server or mailserver.server_for(config, address)
    imap = mailserver.open_imap(server, timeout)
    try:
        login(imap, address, password)
    except imaplib.IMAP4.error as e:
        _close(imap)
        logger.error("login failed for %s on %s: %s", address, server.host, e)
        raise RuntimeError(f"{server.label} login failed for {address}: check the password ({e})") from e
    except Exception:
        _close(imap)
        raise
    caps = {c.upper() if isinstance(c, str) else str(c).upper() for c in (getattr(imap, "capabilities", None) or ())}
    imap.bt_gmail = "X-GM-EXT-1" in caps or mailserver.is_gmail_server(server)
    imap.bt_server = server
    return imap


def is_gmail(imap):
    return getattr(imap, "bt_gmail", True)


def check_login(config, address, password, server=None):
    """Try an IMAP login; return None if it works, else a message to show."""
    server = server or mailserver.server_for(config, address)
    try:
        imap = mailserver.open_imap(server, timeout=20)
    except OSError as e:
        return f"Could not reach {server.host}: {e}"
    try:
        login(imap, address, password)
        return None
    except imaplib.IMAP4.error as e:
        logger.warning("login check failed for %s on %s: %s", address, server.host, e)
        if mailserver.is_gmail_server(server):
            return ("Gmail rejected that address and app password. Use a 16-letter app password "
                    "(not your normal password), and make sure 2-Step Verification is on.")
        hint = mailserver.HELP.get(server.provider, ("the password or app password your provider gives for mail apps",))[0]
        return f"{server.label} rejected that address and password ({e}). Use {hint}."
    except RuntimeError as e:  # Sign in with Microsoft not finished or expired
        return str(e)
    finally:
        _close(imap)


# ---------------------------------------------------------------------------------------------------------------
# Folders and searching on any IMAP server. Gmail keeps its own path (All Mail + Spam, Gmail search); any other
# server reads every mail folder except Sent, Drafts and Trash, with Junk last, using standard IMAP SEARCH.

LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.+)$')
NOT_MAIL = {"sent", "sent items", "sent mail", "sent messages", "drafts", "draft", "trash", "deleted",
            "deleted items", "deleted messages", "bin", "outbox", "notes", "calendar", "contacts", "tasks", "journal",
            "conversation history", "sync issues", "conflicts", "local failures", "server failures", "templates",
            "scheduled", "snoozed", "starred", "flagged", "important", "all mail"}
JUNK_NAMES = {"junk", "junk e-mail", "junk email", "junk mail", "spam", "bulk", "bulk mail"}
SKIP_FLAGS = (b"\\noselect", b"\\nonexistent", b"\\sent", b"\\drafts", b"\\trash", b"\\flagged", b"\\important")


def _listed(imap):
    """[(flags lower bytes, quoted name, last part of the name lower)] from LIST."""
    status, data = imap.list()
    out = []
    if status != "OK":
        return out
    for line in data or []:
        if isinstance(line, tuple):  # a name sent as a literal
            line = line[0].rsplit(b"{", 1)[0] + b'"' + line[1].replace(b'"', b"") + b'"'
        if not isinstance(line, bytes):
            continue
        m = LIST_LINE.match(line.strip())
        if not m:
            continue
        name = m.group("name").decode("utf-8", "replace").strip()
        bare = name[1:-1] if name.startswith('"') and name.endswith('"') else name
        delim = m.group("delim").strip(b'"').decode() if m.group("delim") != b"NIL" else ""
        last = (bare.rsplit(delim, 1)[-1] if delim else bare).strip().lower()
        out.append((m.group("flags").lower(), _quote(bare.replace('\\"', '"').replace("\\\\", "\\")), last))
    return out


def mail_folders(imap):
    """[(folder, is_spam)] to read on a server that isn't Gmail, INBOX first and Junk last."""
    listed = _listed(imap)
    junk = [n for f, n, last in listed if b"\\junk" in f or (last in JUNK_NAMES and b"\\noselect" not in f)][:1]
    every = [n for f, n, last in listed if b"\\all" in f.split()]
    if every:  # a server with an "all mail" view, like Gmail's
        return [(every[0], False)] + [(j, True) for j in junk]
    inbox = [n for f, n, last in listed if n.strip('"').upper() == "INBOX"] or ['"INBOX"']
    rest = [n for f, n, last in listed
            if n not in inbox and n not in junk and last not in NOT_MAIL and last not in JUNK_NAMES
            and not any(flag in f for flag in SKIP_FLAGS) and b"\\all" not in f.split()]
    return [(inbox[0], False)] + [(n, False) for n in rest] + [(j, True) for j in junk]


def folders(imap, config):
    if is_gmail(imap):
        return [(config.mailbox, False), (spam_folder(imap), True)]
    return mail_folders(imap)


def _tokens(query):
    return re.findall(r'-?[\w.+@-]+:"[^"]*"|-?"[^"]*"|[(){}]|[^\s(){}]+', query or "")


def _ascii(text):
    return text if text.isascii() else None


def imap_criteria(query):
    """A Gmail-style search ("(order OR receipt) from:target.com -in:spam newer_than:3d") as standard IMAP SEARCH
    keys. Words search the whole message (TEXT); from:/to:/subject: become FROM/TO/SUBJECT; OR, ( ) and { } group;
    -word is NOT. Gmail-only parts (in:, label:, category:, has:, is:) are left out. "" when nothing is left."""
    toks, pos = _tokens(query), [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take():
        pos[0] += 1
        return toks[pos[0] - 1]

    def atom():
        tok = take()
        if tok in ("(", "{"):
            close = ")" if tok == "(" else "}"
            items = seq(close)
            if peek() == close:
                take()
            return _or(items) if tok == "{" else _and(items)
        if tok.startswith("-") and len(tok) > 1:
            inner = term(tok[1:])
            return f"NOT {inner}" if inner else None
        return term(tok)

    def term(tok):
        key, colon, value = tok.partition(":")
        if colon and not tok.startswith('"'):
            value = value.strip('"')
            key = key.lower()
            if key in ("in", "label", "category", "has", "is", "newer_than", "older_than", "rfc822msgid", "list",
                       "filename", "larger", "smaller", "deliveredto"):
                if key == "newer_than":
                    days = _days(value)
                    return f"SINCE {_since(days)}" if days else None
                return None
            field = {"from": "FROM", "to": "TO", "subject": "SUBJECT", "cc": "CC"}.get(key)
            if field and _ascii(value):
                return f"{field} {_quote(value)}"
            if not field:  # "re:" or a time like 10:30 in plain words
                return f"TEXT {_quote(tok)}" if _ascii(tok) else None
            return None
        word = tok.strip('"')
        if not word or word.upper() in ("AND",) or not _ascii(word):
            return None
        return f"TEXT {_quote(word)}"

    def seq(close=None):
        items = []
        while peek() is not None and peek() != close:
            if peek() in (")", "}"):
                take()
                continue
            alts = [atom()]
            while peek() == "OR":
                take()
                if peek() is None or peek() == close:
                    break
                alts.append(atom())
            items.append(_or(alts))
        return [i for i in items if i]

    return _and(seq())


def _or(items):
    items = [i for i in items if i]
    if not items:
        return None
    out = items[-1]
    for item in reversed(items[:-1]):
        out = f"OR {item} {out}"
    return out


def _and(items):
    items = [i for i in items if i]
    if not items:
        return None
    return items[0] if len(items) == 1 else "(" + " ".join(items) + ")"


def _days(value):
    m = re.fullmatch(r"(\d+)([dmy]?)", (value or "").strip().lower())
    if not m:
        return None
    return int(m.group(1)) * {"": 1, "d": 1, "m": 31, "y": 366}[m.group(2)]


def _since(days):
    from datetime import date, timedelta
    return (date.today() - timedelta(days=int(days))).strftime("%d-%b-%Y")


def generic_search(imap, query, days=None):
    """UIDs (bytes, oldest first) in the selected folder matching a Gmail-style query on any IMAP server. When the
    server refuses the keyword search, falls back to the date alone (the pre-pass then skips what isn't mail about
    an order), so nothing is missed. None when even that fails."""
    keys = imap_criteria(query)
    since = f"SINCE {_since(days)}" if days else ""
    tries = [" ".join(k for k in (keys, since) if k) or "ALL"]
    if keys:
        tries.append(since or "ALL")
    for criteria in tries:
        try:
            status, data = imap.uid("SEARCH", None, criteria)
        except imaplib.IMAP4.error as e:
            logger.info("search refused (%s), trying a plainer one", str(e)[:120])
            continue
        if status == "OK":
            return (data[0] or b"").split() if data else []
    return None


def find_uids(imap, query, spam=False, days=None):
    """UIDs (bytes, oldest first) in the selected folder that match the sync query, on Gmail or any server."""
    if is_gmail(imap):
        q = (query.replace("-in:spam", "").strip() + " in:spam") if spam else query
        q += f" newer_than:{days}d" if days else ""
        status, data = imap.uid("SEARCH", "X-GM-RAW", _quote(q))
        return data[0].split() if status == "OK" and data and data[0] else ([] if status == "OK" else None)
    return generic_search(imap, query.replace("-in:spam", "").replace("in:spam", ""), days)


def uid_for_message_id(imap, message_id):
    """The UID of the email with this Message-ID in the selected folder, or None."""
    if is_gmail(imap):
        status, data = imap.uid("SEARCH", "X-GM-RAW", _quote(f"rfc822msgid:{message_id.strip('<>')}"))
    else:
        wanted = "<" + message_id.strip().strip("<>") + ">"
        try:
            status, data = imap.uid("SEARCH", None, f"HEADER Message-ID {_quote(wanted)}")
        except imaplib.IMAP4.error:
            return None
    uids = data[0].split() if status == "OK" and data and data[0] else []
    return uids[0] if uids else None


def spam_folder(imap):
    """The Spam folder's name, found by its \\Junk flag since Gmail localizes it."""
    status, data = imap.list()
    if status == "OK":
        for line in data or []:
            if isinstance(line, bytes) and b"\\Junk" in line:
                m = re.search(rb'"[^"]*" ("?)(.+?)\1$', line) or re.search(rb" (\S+)$", line)
                if m:
                    name = m.group(m.lastindex).decode()
                    return name if name.startswith('"') else f'"{name}"'
    return '"[Gmail]/Spam"'


def _new_uids(imap, uids, skip, on_step=None):
    """The uids whose Message-ID isn't in skip, newest first. on_step(done, total) is told how far it got, since a
    whole mailbox (100,000 emails) takes minutes."""
    uids = uids[::-1]
    new = []
    # Read Message-IDs in batches so already-processed mail costs almost nothing.
    for n, batch in enumerate(_batches(uids, 500)):
        if on_step and n % 10 == 0:
            on_step(n * 500, len(uids))
        status, data = imap.uid("FETCH", b",".join(batch), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        if status != "OK":
            new.extend(batch)
            continue
        for i, part in enumerate(data):
            if not isinstance(part, tuple):
                continue
            # The UID item can come before or after the header literal.
            after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
            m = re.search(rb"UID (\d+)", part[0]) or re.search(rb"UID (\d+)", after)
            if not m:
                continue
            message_id = str(email.message_from_bytes(part[1])["Message-ID"] or "").strip()
            if message_id not in skip:
                new.append(m.group(1))
                if message_id:
                    skip.add(message_id)  # the same mail in two folders is read once
    order = {uid: i for i, uid in enumerate(uids)}
    new.sort(key=lambda u: order.get(u, 0))
    return new


def fetch_emails(config, address, password, days=None, skip_ids=(), on_total=None, skip_head=None, on_step=None):
    """Yield new Email objects from one inbox: on Gmail All Mail then Spam (forwarded receipts often land there),
    on any other server every mail folder with Junk last. Newest first within each folder.

    days=None searches the whole mailbox. Messages whose Message-ID is in skip_ids
    are never downloaded, which is what makes an interrupted backfill resumable.
    skip_head(message_id, sender, subject) returning True yields that email with only its headers (header_only), so
    an ad from a sender that only sends ads costs a header read, not a download. Headers are read 100 at a time
    as the emails are reached (CHUNK at a time), so the first email comes right away even in a mailbox of 100,000.
    on_step(text) says what it's doing before the first email (searching, checking which emails are new).
    """
    step = on_step or (lambda text: None)
    imap = connect(config, address, password, timeout=120)
    try:
        skip = set(skip_ids)
        plan = []
        for n, (folder, spam) in enumerate(folders(imap, config)):
            status, _ = imap.select(folder, readonly=True)
            if status != "OK":
                if n == 0:
                    raise RuntimeError(f"Could not open mailbox {folder} for {address}")
                logger.info("%s: folder %s not available, skipping it", address, folder)
                continue  # no Spam folder visible over IMAP: carry on without it
            where = folder.strip('"')
            step(f"Searching {where}...")
            uids = find_uids(imap, config.search_query, spam, days)
            if uids is None:
                if n == 0 and is_gmail(imap):
                    raise RuntimeError(f"Gmail search failed for {address}")
                logger.info("%s: search failed in %s, skipping it", address, folder)
                continue
            plan.append((folder, _new_uids(imap, uids, skip, lambda done, total, where=where: step(
                f"Finding new emails in {where}: {done:,} of {total:,} checked"))))
            logger.info("%s %s: %d new matching emails (last %s days)", address, folder, len(plan[-1][1]),
                        days or "all")
        if config.max_emails:
            left, capped = config.max_emails, []
            for folder, uids in plan:
                capped.append((folder, uids[:left]))
                left = max(0, left - len(uids))
            plan = capped
        if on_total:
            on_total(sum(len(uids) for _, uids in plan))

        for folder, uids in plan:
            if not uids:
                continue
            imap.select(folder, readonly=True)
            # A chunk at a time: its headers, then every body still wanted in one request. One request per email
            # was most of the time a big sync spent on mail the model never sees.
            for chunk in _batches(uids, CHUNK):
                heads = _headers(imap, chunk) if skip_head else {}
                want = []
                for uid in chunk:
                    head = heads.get(uid)
                    if head and head.message_id and skip_head(head.message_id, head.sender, head.subject):
                        head.account = address
                        yield head
                    else:
                        want.append(uid)
                bodies = _bodies(imap, want)
                for uid in want:
                    raw = bodies.get(uid)
                    if raw is None:
                        continue
                    msg = parse_message(raw)
                    if not msg.message_id:
                        msg.message_id = f"uid-{address}-{folder}-{uid.decode()}"
                    msg.account = address
                    yield msg
    finally:
        _close(imap)


CHUNK = 25  # emails downloaded per request in a sync


def _bodies(imap, uids):
    """{uid: raw message} for uids, in one FETCH; any the reply doesn't clearly give are fetched one by one."""
    out = {}
    if len(uids) > 1:
        status, data = imap.uid("FETCH", b",".join(uids), "(UID BODY.PEEK[])")
        if status == "OK":
            for i, part in enumerate(data or []):
                if not isinstance(part, tuple):
                    continue
                after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
                m = re.search(rb"UID (\d+)", part[0]) or re.search(rb"UID (\d+)", after)
                if m and m.group(1) in uids:
                    out[m.group(1)] = part[1]
    for uid in uids:
        if uid not in out:
            status, data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            if status == "OK" and data and isinstance(data[0], tuple):
                out[uid] = data[0][1]
    return out


def _headers(imap, uids):
    """{uid: Email with only Message-ID, From, Subject and Date (header_only)} in batches of 100."""
    out = {}
    for batch in _batches(uids, 100):
        status, data = imap.uid("FETCH", b",".join(batch),
                                "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)])")
        if status != "OK":
            continue
        for i, part in enumerate(data or []):
            if not isinstance(part, tuple):
                continue
            after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
            m = re.search(rb"UID (\d+)", part[0]) or re.search(rb"UID (\d+)", after)
            if not m:
                continue
            raw = email.message_from_bytes(part[1], policy=policy.default)
            if FORWARD_SUBJECT.match(str(raw["Subject"] or "")):
                continue  # a forward: the store's own sender is only in the body, so download it
            msg = parse_message(part[1])
            msg.body, msg.images, msg.header_only = "", [], True
            out[m.group(1)] = msg
    return out


def newest_emails(config, address, password, n=0, known=lambda ids: set(), days=1):
    """The matching emails of the last `days` day(s) in every folder read (only the n newest of each when n is
    set), minus the ones known(ids) says were already read. Only their Message-ID headers are looked at until one
    is new, so a quiet inbox costs one login and one header read per folder."""
    imap = connect(config, address, password, timeout=60)
    try:
        for folder, spam in folders(imap, config):
            status, _ = imap.select(folder, readonly=True)
            if status != "OK":
                continue
            uids = find_uids(imap, config.search_query, spam, days)
            if not uids:
                continue
            uids = uids[::-1]
            uids = uids[:n] if n else uids
            ids = {}
            for batch in _batches(uids, 500):
                status, data = imap.uid("FETCH", b",".join(batch), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                if status != "OK":
                    continue
                for i, part in enumerate(data):
                    if not isinstance(part, tuple):
                        continue
                    after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
                    m = re.search(rb"UID (\d+)", part[0]) or re.search(rb"UID (\d+)", after)
                    if m:
                        ids[m.group(1)] = str(email.message_from_bytes(part[1])["Message-ID"] or "").strip()
            seen = known([i for i in ids.values() if i])
            for uid in uids:
                if uid not in ids or (ids[uid] and ids[uid] in seen):
                    continue
                status, data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
                if status != "OK" or not data or not isinstance(data[0], tuple):
                    continue
                msg = parse_message(data[0][1])
                if not msg.message_id:
                    msg.message_id = f"uid-{address}-{folder}-{uid.decode()}"
                msg.account = address
                yield msg
    finally:
        _close(imap)


def _header_rows(imap, uids, address, spam):
    rows = []
    for batch in _batches(uids, 100):
        status, data = imap.uid("FETCH", b",".join(batch),
                                "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)])")
        if status != "OK":
            continue
        for i, part in enumerate(data):
            if not isinstance(part, tuple):
                continue
            msg = parse_message(part[1])
            after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
            uid = re.search(rb"UID (\d+)", part[0]) or re.search(rb"UID (\d+)", after)
            rows.append({"message_id": msg.message_id, "sender": msg.sender, "subject": msg.subject,
                         "date": msg.date, "account": address, "spam": spam, "uid": int(uid.group(1)) if uid else 0})
    return rows


# The Inbox page signs in again for every page it scrolls and every email it opens, which costs a second or two
# each time. Signed-in connections are kept for a few minutes instead, one per inbox, along with its folder list
# and the matching UIDs of the last search, so scrolling on doesn't search again.
KEEP_SECONDS = 240
_sessions = {}  # address -> {"imap", "used", "folders", "lock"}
_sessions_lock = threading.Lock()
_uid_cache = {}  # (address, folder, query) -> (time, [uid, ...] newest first)


@contextmanager
def session(config, address, password):
    """A signed-in IMAP connection for address, reused while it's fresh. Yields (imap, [(folder, is_spam)])."""
    with _sessions_lock:
        s = _sessions.setdefault(address, {"imap": None, "used": 0, "folders": None, "lock": threading.Lock()})
    with s["lock"]:
        imap = s["imap"]
        if imap is not None and time.monotonic() - s["used"] < KEEP_SECONDS:
            try:
                if imap.noop()[0] != "OK":
                    imap = None
            except Exception:
                imap = None
        else:
            imap = None
        if imap is None:
            _close(s["imap"])
            s["imap"] = None
            imap = connect(config, address, password, timeout=30)
            s.update(imap=imap, folders=s["folders"] or folders(imap, config))
        try:
            yield imap, s["folders"]
            s.update(imap=imap, used=time.monotonic())
        except Exception:
            _close(imap)  # a half-read connection isn't safe to hand out again
            s["imap"] = None
            raise


def _close(imap):
    if imap is not None:
        try:
            imap.logout()
        except Exception:
            pass


def _search_uids(imap, address, folder, query, fresh):
    key = (address, folder, query)
    hit = _uid_cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < KEEP_SECONDS:
        return hit[1]
    if not query:
        status, data = imap.uid("SEARCH", None, "ALL")  # plain IMAP is much quicker than a Gmail search for "all"
        found = data[0].split() if status == "OK" and data and data[0] else ([] if status == "OK" else None)
    elif is_gmail(imap):
        status, data = imap.uid("SEARCH", "X-GM-RAW", _quote(query))
        found = data[0].split() if status == "OK" and data and data[0] else ([] if status == "OK" else None)
    else:
        found = generic_search(imap, query)
    if found is None:
        return None
    uids = sorted((int(u) for u in found), reverse=True)
    _uid_cache[key] = (time.monotonic(), uids)
    return uids


def search_headers(config, address, password, query="", limit=50, after=None):
    """Newest emails matching a search (headers only, nothing downloaded), folder by folder: All Mail then Spam
    on Gmail, every mail folder with Junk last elsewhere. after = {"f": folder index, "u": uid} continues below
    the last email already shown. Each row carries its folder ("f") and "uid" so the caller can say where the
    next page starts."""
    after = after or {"f": 0, "u": None}
    query = (query or "").strip()
    with session(config, address, password) as (imap, boxes):
        rows = []
        for f, (folder, is_spam) in enumerate(boxes):
            if f < after["f"] or len(rows) >= limit or imap.select(folder, readonly=True)[0] != "OK":
                continue
            uids = _search_uids(imap, address, folder, query, fresh=not after.get("u") and f == after["f"])
            if uids is None:
                continue
            if f == after["f"] and after.get("u"):
                uids = [u for u in uids if u < after["u"]]
            found = _header_rows(imap, [str(u).encode() for u in uids[: limit - len(rows)]], address, is_spam)
            rows += sorted((dict(r, f=f) for r in found), key=lambda r: -r["uid"])
        return rows


def _fetch_one(imap, uid, address, message_id):
    status, data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
    if status == "OK" and data and isinstance(data[0], tuple):
        msg = parse_message(data[0][1])
        msg.account = address
        msg.message_id = msg.message_id or message_id
        return msg
    return None


def fetch_by_message_id(config, address, password, message_id):
    """One email by its Message-ID, read-only, from any folder that's read. None if it isn't there."""
    with session(config, address, password) as (imap, boxes):
        for folder, _ in boxes:
            if imap.select(folder, readonly=True)[0] != "OK":
                continue
            uid = uid_for_message_id(imap, message_id)
            if uid:
                found = _fetch_one(imap, uid, address, message_id)
                if found:
                    return found
        return None


RECIPIENT_HEADERS = "(UID BODY.PEEK[HEADER.FIELDS (TO X-ORIGINAL-TO X-FORWARDED-FOR DELIVERED-TO)])"


def recipients_by_message_id(config, address, password, message_ids):
    """original_recipients() of several emails by Message-ID, headers only, over one read-only sign-in: yields
    (message_id, "a, b" or None when it isn't found)."""
    imap = connect(config, address, password, timeout=30)
    try:
        boxes = [f for f, _ in folders(imap, config)]
        for message_id in message_ids:
            found = None
            for folder in boxes:
                if not folder or imap.select(folder, readonly=True)[0] != "OK":
                    continue
                uid = uid_for_message_id(imap, message_id)
                if not uid:
                    continue
                status, data = imap.uid("FETCH", uid, RECIPIENT_HEADERS)
                for part in data or []:
                    if status == "OK" and isinstance(part, tuple):
                        found = original_recipients(email.message_from_bytes(part[1], policy=policy.default))
                if found is not None:
                    break
            yield message_id, found
    finally:
        _close(imap)


def fetch_many(config, address, password, message_ids):
    """Several emails by Message-ID from one inbox over one sign-in: yields (message_id, Email or None)."""
    imap = connect(config, address, password, timeout=30)
    try:
        boxes = [f for f, _ in folders(imap, config)]
        for message_id in message_ids:
            found = None
            for folder in boxes:
                if not folder or imap.select(folder, readonly=True)[0] != "OK":
                    continue
                uid = uid_for_message_id(imap, message_id)
                found = _fetch_one(imap, uid, address, message_id) if uid else None
                if found:
                    break
            yield message_id, found
    finally:
        _close(imap)
