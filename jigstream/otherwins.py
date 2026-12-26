"""Raffle wins from any store: Premium Bandai "Chance to Buy" drawings, lottery sales, sneaker-style raffles and the
like. Target's drawings keep their own page (rafflewins.py); this one finds every other win in your inboxes and
lists them by store, then by the product won.

How an email is judged (rules first, the local AI only for unclear ones, your own choices always win):
1. The usual win wording ("you've been selected as a winner", "you won", "lottery results", "purchase period")
   picks candidate emails out of All Mail and Spam, read-only.
2. Rules sort each one: a win, not a win (an entry confirmation, a "not selected", an ad saying "enter for a
   chance"), or unclear.
3. Unclear ones go to the local model with your own earlier choices as examples. When the model isn't running they
   wait under "To check" for you to tap Win or Not a win.
4. Anything you fix (store name, product, deadline, win or not) is kept across scans and teaches the next ones:
   a store name you set is used for every email from that sender's domain, and a Win / Not a win choice is used
   for the same kind of email from that sender and becomes an example for the AI.

Page: /raffle-wins (Bot tools > Other raffle wins).
"""
import email
import imaplib
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

from . import db
from .mail import (ADDRESS, FORWARD_SUBJECT, _close, _parts, _quote, bottrack_own, connect, folders, forwarded_headers,
                   generic_search, html_to_text, is_gmail, original_recipients)
from .rafflewins import _Html, _clean, is_win as is_target_win, name_score

logger = logging.getLogger("jigstream.otherwins")

# ---------------------------------------------------------------------------------------------------------------
# Wording

# Saying you won.
WIN = re.compile(
    r"you(?:'ve|\s+have|\s+were|\s+are|’ve)?\s+(?:been\s+)?(?:selected|chosen|drawn)\s+(?:as\s+(?:a|the|one\s+of\s+the)\s+"
    r"(?:lucky\s+)?winners?|to\s+(?:buy|purchase|receive)|for\s+(?:a|the)\s+chance\s+to\s+(?:buy|purchase)"
    r"|in\s+(?:the|our)\s+(?:lottery|raffle|draw|drawing|ballot))"
    r"|you(?:'ve|\s+have|’ve)?\s+won\b(?!\s+(?:a\s+)?chance\s+to\s+enter)"
    r"|you(?:'re|\s+are|’re)\s+(?:a|the|one\s+of\s+the|our)\s+(?:lucky\s+)?winners?\b"
    r"|\b(?:winning|won)\s+(?:entry|ticket|number|results?|item\(?s?\)?|notice|notification)\b"
    r"|\blucky\s+winner|\bwon\s+the\s+(?:lottery|raffle|draw|drawing|ballot)"
    r"|\bwinner\s+(?:announcement|notification|notice)|\bcongrat(?:ulation)?s?\b[^.!\n]{0,60}\b(?:won|winner|selected|chosen)\b"
    r"|当選(?!しませんでした)", re.I)
# A drawing of some kind (the email is about a raffle, not a "selected offers for you" ad).
CONTEXT = re.compile(r"\b(?:raffle|lottery|draw|drawing|drawn|ballot|chance\s+to\s+buy|purchase\s+(?:period|window|right)"
                     r"|pre-?order\s+period|winners?|entr(?:y|ies)|selected|抽選)\b|抽選", re.I)
# Saying you didn't.
LOSE = re.compile(r"\bunfortunately\b|regret\s+to\s+inform|\bnot\s+(?:been\s+)?(?:selected|chosen|drawn)\b"
                  r"|(?:weren't|were\s+not|was\s+not|wasn't|have\s+not\s+been|haven't\s+been)\s+(?:selected|chosen|drawn)"
                  r"|did\s*n[o']t\s+win|not\s+(?:a|among\s+the)\s+winners?|better\s+luck|落選|当選しませんでした", re.I)
# Only an entry (thanks for entering, application received).
ENTRY = re.compile(r"thank(?:s|\s+you)\s+for\s+(?:entering|your\s+(?:entry|application)|applying)"
                   r"|(?:entry|application|registration)\s+(?:has\s+been\s+|was\s+|is\s+)?(?:received|confirmed|submitted|complete[d]?|accepted)"
                   r"|you(?:'re|\s+are|\s+have\s+been|'ve\s+been)\s+(?:successfully\s+)?entered|successfully\s+(?:entered|applied)"
                   r"|抽選(?:への)?(?:お)?申(?:し)?込(?:み)?(?:を)?(?:受け付け|完了)", re.I)
# An ad for a raffle ("enter now", "applications open").
AD = re.compile(r"\benter\s+(?:now|today|here|to\s+win|for\s+(?:a|your)\s+chance)|\b(?:a|your)\s+chance\s+to\s+win"
                r"|\bcould\s+win\b|\bapply\s+(?:now|today|here)|applications?\s+(?:are\s+)?(?:now\s+)?open"
                r"|(?:lottery|raffle|drawing|draw)\s+(?:sale\s+|period\s+)?(?:is\s+)?(?:now\s+)?(?:open|live|begins|starts)"
                r"|\bgiveaway\b|no\s+purchase\s+necessary|\bsweepstakes\b", re.I)

# What the scan asks Gmail for (subject words, plus the phrases win emails use in the body).
QUERY = ('{subject:congratulations subject:congrats subject:winner subject:won subject:selected subject:lottery '
         'subject:raffle subject:drawing subject:"draw results" subject:"chance to buy" "selected as a winner" '
         '"you\'ve been selected" "you have been selected" "you have won" "you\'re a winner" "lucky winner" '
         '"winning results" "lottery results" "raffle results" "purchase period" "purchase window"}')
QUERY_JA = "{subject:当選 subject:抽選結果}"  # Japanese stores (Premium Bandai Japan): won / drawing results
GENERIC = ['subject:congratulations', 'subject:winner', 'subject:selected', 'subject:lottery', 'subject:raffle',
           'subject:drawing', '"selected as a winner"', '"you have won"', '"purchase period"']
MAX_PER_INBOX = 3000


# ---------------------------------------------------------------------------------------------------------------
# Reading one email

def judge(subject, text):
    """("win" | "no" | "unclear", why) from the words alone."""
    head = f"{subject}\n{text[:6000]}"
    win, lose = WIN.search(head), LOSE.search(head)
    if win and lose:
        # "Congratulations… if you were not selected…": the subject decides, else it's unclear
        if WIN.search(subject or "") and not LOSE.search(subject or ""):
            return "win", "says you won (subject)"
        if LOSE.search(subject or ""):
            return "no", "says you weren't selected"
        return "unclear", "says both won and not selected"
    if lose:
        return "no", "says you weren't selected"
    if win:
        if CONTEXT.search(head):
            return "win", f"says “{_clean(win.group(0))[:40]}”"
        return "unclear", "says selected, but no drawing named"
    if ENTRY.search(head):
        return "no", "only an entry confirmation"
    if AD.search(head):
        return "no", "an ad for a drawing"
    if re.search(r"\b(?:lottery|raffle|drawing|draw)\s+results?\b|抽選結果", head, re.I):
        return "unclear", "drawing results, win not clear"
    if re.search(r"\bcongrat", subject or "", re.I) and CONTEXT.search(head):
        return "unclear", "congratulations about a drawing"
    return "no", "no win wording"


RELAY = re.compile(r"^(.+?)_at_(.+?)_[a-z0-9]{4,}@(?:icloud|privaterelay\.appleid)\.com$", re.I)
NOISE = re.compile(r"\b(?:no[-\s]?reply|do\s*not\s*reply|donotreply|notifications?|mailer|info|news(?:letter)?|support|"
                   r"customer\s+service|team|hello|store|shop\s+team)\b", re.I)
SUBDOMAIN = re.compile(r"^(?:mail|email|e|em|news|info|noreply|no-reply|mailer|m|t|click|send|bounce|mg|links?)\.", re.I)


def sender_domain(sender):
    """The store's own domain, also behind an iCloud Hide My Email relay (info-us_at_example_com_xyz@icloud.com)."""
    addr = parseaddr(sender or "")[1].lower()
    m = RELAY.match(addr)
    if m:
        return m.group(2).replace("_", ".")
    return addr.split("@")[-1] if "@" in addr else ""


def _nice(name):
    """ "PREMIUM BANDAI USA" -> "Premium Bandai USA"; mixed case stays as written."""
    if name.isupper() or name.islower():
        return " ".join(w if (len(w) <= 3 and w.isupper()) else w.capitalize() for w in name.split())
    return name


def store_of(sender, lessons=None):
    """The store / site / brand a win is from: a name you set for the sender's domain, else the sender's name,
    else the domain itself."""
    domain = sender_domain(sender)
    if lessons and domain in lessons:
        return lessons[domain]
    name = _clean(parseaddr(sender or "")[0]).strip(" \"'")
    name = re.sub(r"\s+via\s+.*$", "", name, flags=re.I)
    name = re.sub(r"\S+@\S+", "", name)
    kept = _clean(NOISE.sub(" ", name)).strip(" -|:·,")
    if kept and re.search(r"[A-Za-z0-9]{2}", kept):
        return _nice(kept)[:60]
    base = SUBDOMAIN.sub("", domain)
    while SUBDOMAIN.match(base):
        base = SUBDOMAIN.sub("", base)
    label = base.split(".")[0] if base else ""
    return _nice(label.replace("-", " ").replace("_", " ")) if label else "Unknown store"


LABELLED = re.compile(r"^\s*(?:winning\s+|won\s+|selected\s+)?(?:product(?:\s+name)?|item(?:\s+name)?|prize|reward|"
                      r"商品名?)\s*[:：]\s*(.{3,200})$", re.I | re.M)
IN_PROMO = re.compile(r"(?:winner|selected|won|chosen)\b[^.!\n]{0,40}?\b(?:in|for|of|to\s+(?:buy|purchase))\s+(?:our|the|this)?\s*"
                      r"(?:recent\s+)?(.{3,180}?)\s+(?:promotion|lottery|raffle|drawing|draw|ballot|giveaway|sale)\b", re.I)
FOR_DRAW = re.compile(r"\b(?:lottery|raffle|drawing|draw|ballot|chance\s+to\s+buy)\s*(?:sale\s+)?(?:for|of|:|-)\s+(?:the\s+)?"
                      r"(.{3,160}?)(?:\s+(?:promotion|has|have|is|was|ends?)\b|[.!\n])", re.I)
PROMO_PREFIX = re.compile(r"^\s*(?:chance\s+to\s+buy|lottery(?:\s+sale)?|raffle|draw(?:ing)?|ballot|entry|pre-?order)"
                          r"\s*(?:drawing\s*)?[:\-–—]\s*", re.I)
NOT_PRODUCT = re.compile(r"^(?:(?:a|the|our)\s+)?(?:chance\s+to\s+(?:buy|purchase|win)|(?:recent\s+)?promotion)\b.{0,12}$|^(?:congrat|you|we|dear|hi\b|hello|winning results|purchase period|how to|step\s*\d|login|"
                         r"view|shop now|buy now|application history|applicable promotion|enter for|logo|.*\blogo\b)", re.I)


def _product_text(t):
    t = _clean(PROMO_PREFIX.sub("", _clean(t))).strip(" \"'“”‘’-–—:,")
    t = re.sub(r"^(?:our|the)\s+(?:recent\s+)?", "", t, flags=re.I) if not t.isupper() else t
    return t if (len(t) >= 3 and re.search(r"[A-Za-z0-9]", t) and not NOT_PRODUCT.match(t) and len(t) <= 200) else ""


def product_of(subject, text, html=""):
    """(product, how it was found) for a win, rules only: a "Product:" line, "winner in our … promotion", a title
    link or picture that names it, or the subject."""
    m = LABELLED.search(text)
    if m and _product_text(m.group(1)):
        return _product_text(m.group(1)), "label"
    for rx in (IN_PROMO, FOR_DRAW):
        for m in rx.finditer(text):
            p = _product_text(m.group(1))
            if p and not WIN.search(p) and len(p.split()) >= 2:
                return p, "wording"
    parser = _Html()
    try:
        parser.feed(html or "")
    except Exception:
        pass
    texts = [_product_text(t) for _, t in parser.links] + [_product_text(t) for t in parser.alts]
    texts = [t for t in texts if t and len(t.split()) >= 3 and not WIN.search(t) and not AD.search(t)
             and not CONTEXT.fullmatch(t)]
    if texts:  # the name the email repeats most (title link + picture), else the longest
        best = max(texts, key=lambda t: (texts.count(t), len(t)))
        return best, "link"
    parts = [_product_text(p) for p in re.split(r"\s[|:\-–—]\s|:\s", subject or "")]
    parts = [p for p in parts if p and not WIN.search(p) and not re.search(
        r"\b(?:congrat|results?|winner|selected|lottery|raffle|drawing|notice)\b", p, re.I) and len(p.split()) >= 2]
    if parts:
        return max(parts, key=len), "subject"
    return "", ""


MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
ZONES = {"et": -5, "est": -5, "edt": -4, "ct": -6, "cst": -6, "cdt": -5, "mt": -7, "mst": -7, "mdt": -6, "pt": -8,
         "pst": -8, "pdt": -7, "utc": 0, "gmt": 0, "jst": 9, "bst": 1, "cet": 1, "cest": 2}
WHEN = re.compile(
    r"(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?P<year>\d{4})?"
    r"|(?P<y2>\d{4})[/.-](?P<m2>\d{1,2})[/.-](?P<d2>\d{1,2})|(?P<m3>\d{1,2})/(?P<d3>\d{1,2})(?:/(?P<y3>\d{2,4}))?)"
    r"(?:,?\s*(?:at\s+)?(?P<h>\d{1,2})(?::(?P<mi>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)?)?"
    r"\s*\(?(?P<tz>[A-Z]{2,4})?\)?", re.I)
DEADLINE_AT = re.compile(r"purchase\s+(?:period|window|deadline)|pre-?order\s+period|payment\s+(?:period|deadline)|"
                         r"(?:complete|finish|make)\s+(?:your\s+)?(?:purchase|payment|order)\s+(?:by|before|until)|"
                         r"(?:you\s+have\s+)?until|expires?|deadline|ends?\s+(?:on|at)|購入期間|お支払い期限", re.I)


def _moment(m, received):
    g = m.groupdict()
    try:
        if g["mon"]:
            month = MONTHS.get(g["mon"][:3].lower())
            if not month:
                return None
            year, day = int(g["year"] or 0), int(g["day"])
        elif g["y2"]:
            year, month, day = int(g["y2"]), int(g["m2"]), int(g["d2"])
        else:
            year, month, day = int(g["y3"] or 0), int(g["m3"]), int(g["d3"])
            year = year + 2000 if 0 < year < 100 else year
        base = received or datetime.now(timezone.utc)
        hour, minute = (int(g["h"]), int(g["mi"] or 0)) if g["h"] else (23, 59)
        if g["ap"]:
            hour = hour % 12 + (12 if g["ap"].lower().startswith("p") else 0)
        when = datetime(year or base.year, month, day, hour, minute)
        if not year and when < base.replace(tzinfo=None) - timedelta(days=60):
            when = when.replace(year=when.year + 1)
    except (ValueError, TypeError):
        return None
    offset = ZONES.get((g["tz"] or "").lower(), -5)  # US stores mostly write Eastern time
    return when.replace(tzinfo=timezone(timedelta(hours=offset)))


def deadline_of(text, received=None):
    """(words as written, aware datetime) of the last day to buy, or ("", None). A purchase period
    ("Dec. 8 2026 21:00 (EST) - Dec. 13 2026 23:59 (EST)") gives its end."""
    for anchor in DEADLINE_AT.finditer(text or ""):
        window = text[anchor.end():anchor.end() + 160]
        found = [(m, _moment(m, received)) for m in WHEN.finditer(window)
                 if (m.group("mon") and m.group("mon")[:3].lower() in MONTHS) or m.group("y2") or m.group("m3")]
        found = [(m, t) for m, t in found if t]
        if found:
            if len(found) > 1 and window[found[0][0].end():found[1][0].start()].strip(" ()").strip() not in ("-", "–", "—", "to", "~", "until", "through", "thru"):
                found = found[:1]
            m, t = found[-1] if len(found) > 1 else found[0]
            return _clean(window[found[0][0].start():m.end()]).strip(" ()") if len(found) > 1 else _clean(m.group(0)).strip(" ()"), t
    return "", None


def winner_account(msg, forwarded, inbox=""):
    """The account that won: the forwarded block's To, else To (an Outlook auto-forward keeps the Outlook
    address there), else the other headers that name the first recipient. Your own inbox address only when
    nothing else is there."""
    mine = (inbox or "").lower()
    picks = [a.lower() for a in ADDRESS.findall(str((forwarded or {}).get("to") or ""))]
    picks += [a.lower() for a in ADDRESS.findall(str(msg["To"] or ""))]
    picks += [a for a in original_recipients(msg).split(", ") if a]
    for a in picks:
        if a != mine:
            return a
    return picks[0] if picks else mine


def parse(raw, inbox="", lessons=None):
    """A candidate win dict from a raw email, or None when it can't be one (Target's drawings have their own page,
    and BotTrack's own emails are never read). A forwarded win (Outlook auto-forwards, or Forward by hand) is
    read as the store's own email, for the account it was first sent to: seven forwards are seven wins."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    sender, subject = str(msg["From"] or ""), _clean(str(msg["Subject"] or ""))
    if bottrack_own(subject):
        return None
    html, plain = _parts(msg)
    text = html_to_text(html) if html else (plain or "")
    forwarded = forwarded_headers(text) if (FORWARD_SUBJECT.match(subject) or "forward" in text[:600].lower()) else {}
    if forwarded.get("from"):
        sender = forwarded["from"]
        subject = _clean(FORWARD_SUBJECT.sub("", forwarded.get("subject") or subject))
    if is_target_win(sender, subject):
        return None
    received = None
    try:
        received = parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else None
    except (TypeError, ValueError):
        pass
    verdict, why = judge(subject, text)
    if verdict == "no":
        return None
    domain = sender_domain(sender)
    taught = (lessons or {}).get("verdict", {}).get((domain, subject_shape(subject)))
    if taught:
        verdict, why = taught, "you said so for this kind of email"
        if verdict == "no":
            return None
    elif domain and domain in (lessons or {}).get("blocked", ()):
        return None  # you said nothing from this sender is a raffle win
    elif verdict == "win" and domain and domain in (lessons or {}).get("doubt", ()):
        verdict, why = "check", "you marked an email from this sender not a win before"
    product, how = product_of(subject, text, html)
    dl_text, dl = deadline_of(text, received)
    account = winner_account(msg, forwarded, inbox)
    mid = str(msg["Message-ID"] or "").strip() or f"<{inbox}:{subject}:{msg['Date']}>"
    return {"message_id": f"{mid}|{account}",  # one email sent to several accounts is one win each
            "inbox": inbox, "account": account, "sender": _clean(parseaddr(sender)[0]) or domain,
            "domain": domain, "subject": subject[:300], "store": store_of(sender, (lessons or {}).get("store")),
            "product": product[:300], "product_how": how, "verdict": "win" if verdict == "win" else "check",
            "verdict_by": "rules", "why": why, "deadline_text": dl_text[:120], "deadline": dl.isoformat() if dl else "",
            "received": received.isoformat() if received else "", "snippet": _snippet(text)}


def _snippet(text):
    """The part of the email that says it (for the details and as an AI example), never more than 1500 characters."""
    t = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    m = WIN.search(t) or CONTEXT.search(t)
    start = max(0, (m.start() if m else 0) - 300)
    return t[start:start + 1500]


def subject_shape(subject):
    """A subject without numbers and product names, for "this kind of email from this sender"."""
    s = re.sub(r"\d+", "#", (subject or "").lower())
    s = re.split(r"[:\-–—|]", s)[0]
    return re.sub(r"\s+", " ", s).strip()[:80]


# ---------------------------------------------------------------------------------------------------------------
# Unclear ones: the local AI (with your own choices as examples)

SYSTEM = ("You read one email and say whether it tells the reader they WON a raffle, lottery or drawing (for "
          "example a store's 'chance to buy' drawing) and may now buy or receive the product. An entry "
          "confirmation, an ad inviting people to enter, or a 'not selected' notice is NOT a win. Copy the store and "
          "the product name exactly as the email writes them; use \"\" when it doesn't say. Reply with JSON only.")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["won", "store", "product"],
          "properties": {"won": {"type": "boolean"}, "store": {"type": "string"}, "product": {"type": "string"}}}


def _prompt(w):
    return f"From: {w['sender']} ({w['domain']})\nSubject: {w['subject']}\n\n{w['snippet'][:1500]}"


def examples_for(con, w, n=2):
    """Your own Win / Not a win choices, same sender domain first, as (email, answer) pairs."""
    ensure(con)
    rows = con.execute("SELECT * FROM other_wins WHERE verdict_by = 'hand' AND verdict IN ('win', 'no')"
                       " ORDER BY (domain = ?) DESC, id DESC LIMIT ?", (w.get("domain") or "", n)).fetchall()
    return [(_prompt(dict(r)), json.dumps({"won": r["verdict"] == "win", "store": r["store"] if r["verdict"] == "win" else "",
                                           "product": r["product"] if r["verdict"] == "win" else ""})) for r in rows]


def ask_ai(llm, con, w):
    """Settle an unclear email with the local model. The product must be written in the email to be kept."""
    reply = llm.chat_json(SYSTEM, _prompt(w), examples_for(con, w), schema=SCHEMA)
    if not isinstance(reply, dict):
        return w
    hay = (w["subject"] + " " + w["snippet"]).lower()
    product = _clean(str(reply.get("product") or ""))
    if reply.get("won") is True:
        w.update(verdict="win", verdict_by="ai", why="the local AI read it as a win")
        if product and product.lower() in hay and not w["product"]:
            w.update(product=product[:300], product_how="ai")
    elif reply.get("won") is False:
        w.update(verdict="no", verdict_by="ai", why="the local AI read it as not a win")
    return w


# ---------------------------------------------------------------------------------------------------------------
# Saving (your choices are never overwritten by a scan)

def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS other_wins (
            id INTEGER PRIMARY KEY,
            message_id TEXT UNIQUE NOT NULL,
            inbox TEXT NOT NULL DEFAULT '', account TEXT NOT NULL DEFAULT '', sender TEXT NOT NULL DEFAULT '',
            domain TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',
            store TEXT NOT NULL DEFAULT '', store_by_hand INTEGER NOT NULL DEFAULT 0,
            product TEXT NOT NULL DEFAULT '', product_how TEXT NOT NULL DEFAULT '', product_by_hand INTEGER NOT NULL DEFAULT 0,
            verdict TEXT NOT NULL DEFAULT 'check', verdict_by TEXT NOT NULL DEFAULT 'rules', why TEXT NOT NULL DEFAULT '',
            deadline_text TEXT NOT NULL DEFAULT '', deadline TEXT NOT NULL DEFAULT '', deadline_by_hand INTEGER NOT NULL DEFAULT 0,
            received TEXT NOT NULL DEFAULT '', snippet TEXT NOT NULL DEFAULT '',
            bought INTEGER NOT NULL DEFAULT 0, bought_at TEXT NOT NULL DEFAULT '',
            order_id INTEGER, order_number TEXT NOT NULL DEFAULT '', order_status TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS other_wins_domain ON other_wins (domain);
        CREATE TABLE IF NOT EXISTS other_win_stores (domain TEXT PRIMARY KEY, store TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS other_win_blocks (domain TEXT PRIMARY KEY, reason TEXT NOT NULL DEFAULT '');
    """)


def ensure(con):
    db.setup_once(con, "other_wins", setup)
    return con


def lessons(con):
    """What your corrections teach the next scan:
    store: {domain: name you set}
    verdict: {(domain, subject shape): "win"|"no"}: the same kind of email from that sender follows your choice
    blocked: domains you said never send raffle wins (skipped entirely)
    doubt: domains you've marked Not a win that have no wins at all: their new "wins" wait under To check (and
           the AI, which sees your choices as examples) instead of counting straight away. A store that does send
           you real wins (Bandai) keeps counting them even after you mark one of its ads."""
    ensure(con)
    out = {"store": {r["domain"]: r["store"] for r in con.execute("SELECT * FROM other_win_stores")}, "verdict": {},
           "blocked": {r["domain"] for r in con.execute("SELECT domain FROM other_win_blocks")}}
    said = {}
    for r in con.execute("SELECT domain, subject, verdict FROM other_wins WHERE verdict_by = 'hand' ORDER BY id"):
        out["verdict"][(r["domain"], subject_shape(r["subject"]))] = r["verdict"]
        said.setdefault(r["domain"], set()).add(r["verdict"])
    has_wins = {r[0] for r in con.execute("SELECT DISTINCT domain FROM other_wins WHERE verdict = 'win'")}
    out["doubt"] = {d for d, v in said.items() if d and v == {"no"} and d not in has_wins}
    return out


def known(con):
    ensure(con)
    return {r[0] for r in con.execute("SELECT message_id FROM other_wins")}


def save(con, wins):
    """Add new ones and refresh found ones, keeping everything you set by hand. Returns how many were new."""
    ensure(con)
    new = 0
    for w in wins:
        cur = con.execute(
            "INSERT OR IGNORE INTO other_wins (message_id, inbox, account, sender, domain, subject, store, product,"
            " product_how, verdict, verdict_by, why, deadline_text, deadline, received, snippet)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (w["message_id"], w["inbox"], w["account"], w["sender"], w["domain"], w["subject"], w["store"], w["product"],
             w["product_how"], w["verdict"], w["verdict_by"], w["why"], w["deadline_text"], w["deadline"], w["received"],
             w["snippet"]))
        if cur.rowcount:
            new += 1
            continue
        mid = w["message_id"]
        con.execute("UPDATE other_wins SET account=?, received=?, snippet=? WHERE message_id=?",
                    (w["account"], w["received"], w["snippet"], mid))
        con.execute("UPDATE other_wins SET store=? WHERE message_id=? AND store_by_hand=0", (w["store"], mid))
        con.execute("UPDATE other_wins SET product=?, product_how=? WHERE message_id=? AND product_by_hand=0 AND ?<>''",
                    (w["product"], w["product_how"], mid, w["product"]))
        con.execute("UPDATE other_wins SET deadline=?, deadline_text=? WHERE message_id=? AND deadline_by_hand=0 AND ?<>''",
                    (w["deadline"], w["deadline_text"], mid, w["deadline"]))
        con.execute("UPDATE other_wins SET verdict=?, verdict_by=?, why=? WHERE message_id=? AND verdict_by='rules'",
                    (w["verdict"], w["verdict_by"], w["why"], mid))
    return new


# Why a pick isn't a win (the Not a win choices on the page).
NOT_WIN = {"not_raffle": "Not a raffle (an ad, newsletter, order or other email)",
           "entry": "Only an entry confirmation",
           "lost": "A drawing I didn't win",
           "other": "Something else"}


def set_verdict(con, win_id, won, reason="", whole_sender=False):
    """Win / Not a win by hand. Teaches: the same kind of email from that sender follows it from now on, earlier
    picks like it change with it, new "wins" from a sender you've only said no to wait under To check, and the AI
    sees it as an example. whole_sender: nothing from that sender's domain is a raffle win (all its picks go).
    Returns how many other picks changed with it."""
    ensure(con)
    verdict = "win" if won else "no"
    why = "you said it's a win" if won else f"you said: {NOT_WIN.get(reason, NOT_WIN['other']).split(' (')[0].lower()}"
    con.execute("UPDATE other_wins SET verdict=?, verdict_by='hand', why=? WHERE id=?", (verdict, why, win_id))
    r = con.execute("SELECT domain, subject FROM other_wins WHERE id=?", (win_id,)).fetchone()
    if not r:
        return 0
    changed = 0
    if won and r["domain"]:
        con.execute("DELETE FROM other_win_blocks WHERE domain=?", (r["domain"],))
    if not won and whole_sender and r["domain"]:
        con.execute("INSERT INTO other_win_blocks (domain, reason) VALUES (?, ?) ON CONFLICT(domain) DO UPDATE SET"
                    " reason=excluded.reason", (r["domain"], reason or "other"))
        changed += con.execute("UPDATE other_wins SET verdict='no', verdict_by='rules', why='you said nothing from this"
                               " sender is a raffle win' WHERE domain=? AND verdict_by<>'hand' AND id<>? AND verdict<>'no'",
                               (r["domain"], win_id)).rowcount
    shape = subject_shape(r["subject"])
    for o in con.execute("SELECT id, subject FROM other_wins WHERE domain=? AND verdict_by<>'hand' AND id<>? AND verdict<>?",
                         (r["domain"], win_id, verdict)).fetchall():
        if subject_shape(o["subject"]) == shape:
            con.execute("UPDATE other_wins SET verdict=?, verdict_by='rules', why='same as one you marked' WHERE id=?",
                        (verdict, o["id"]))
            changed += 1
    return changed


def blocked(con):
    """[(domain, store, reason)] senders you said never send raffle wins."""
    ensure(con)
    return [(r["domain"], r["store"] or r["domain"], r["reason"]) for r in con.execute(
        "SELECT b.domain, b.reason, (SELECT store FROM other_wins w WHERE w.domain = b.domain LIMIT 1) AS store"
        " FROM other_win_blocks b ORDER BY b.domain")]


def unblock(con, domain):
    ensure(con)
    con.execute("DELETE FROM other_win_blocks WHERE domain=?", (domain,))


def set_store(con, win_id, store):
    """A store name by hand: used for every email from that sender's domain from now on."""
    ensure(con)
    store = _clean(store)[:60]
    r = con.execute("SELECT domain FROM other_wins WHERE id=?", (win_id,)).fetchone()
    if not store or not r:
        return
    con.execute("UPDATE other_wins SET store=?, store_by_hand=1 WHERE id=?", (store, win_id))
    if r["domain"]:
        con.execute("INSERT INTO other_win_stores (domain, store) VALUES (?, ?)"
                    " ON CONFLICT(domain) DO UPDATE SET store=excluded.store", (r["domain"], store))
        con.execute("UPDATE other_wins SET store=? WHERE domain=? AND store_by_hand=0", (store, r["domain"]))


def rename_store(con, old, new):
    """Rename a whole store group (every domain under it learns the new name)."""
    ensure(con)
    new = _clean(new)[:60]
    if not new:
        return
    for r in con.execute("SELECT id FROM other_wins WHERE store=?", (old,)).fetchall():
        set_store(con, r["id"], new)


def set_product(con, win_id, product):
    ensure(con)
    product = _clean(product)[:300]
    if product:
        con.execute("UPDATE other_wins SET product=?, product_how='hand', product_by_hand=1 WHERE id=?", (product, win_id))


def set_deadline(con, win_id, words):
    """A deadline typed by hand ("Dec 13 2026 11:59pm ET"); empty clears it."""
    ensure(con)
    words = _clean(words)[:120]
    r = con.execute("SELECT received FROM other_wins WHERE id=?", (win_id,)).fetchone()
    received = datetime.fromisoformat(r["received"]) if r and r["received"] else None
    _, when = deadline_of("deadline " + words, received) if words else ("", None)
    con.execute("UPDATE other_wins SET deadline_text=?, deadline=?, deadline_by_hand=1 WHERE id=?",
                (words, when.isoformat() if when else "", win_id))


def set_bought(con, win_id, bought=True):
    ensure(con)
    con.execute("UPDATE other_wins SET bought=?, bought_at=? WHERE id=?",
                (int(bool(bought)), datetime.now(timezone.utc).isoformat(timespec="seconds") if bought else "", win_id))


# ---------------------------------------------------------------------------------------------------------------
# Status, grouping, matching orders

CANCELLED = ("cancelled", "refunded", "returned")


def status(row, now=None):
    """no (you said not a win) / check (not yet sure it's a win) / bought / due / missed / open (no deadline read)."""
    if row["verdict"] == "no":
        return "no"
    if row["verdict"] == "check":
        return "check"
    if row["bought"] or (row.get("order_id") and row.get("order_status") not in CANCELLED):
        return "bought"
    if not row["deadline"]:
        return "open"
    now = now or datetime.now(timezone.utc)
    return "due" if datetime.fromisoformat(row["deadline"]) > now else "missed"


def rows(con, show="all", now=None):
    ensure(con)
    out = []
    # not-wins (yours, ones like them, the AI's) are only listed under Not wins, so you can put one back
    which = "=" if show == "no" else "<>"
    for r in con.execute(f"SELECT * FROM other_wins WHERE verdict {which} 'no' ORDER BY received DESC").fetchall():
        d = dict(r)
        d["status"] = status(d, now)
        if show == "all" or d["status"] == show or (show == "tobuy" and d["status"] in ("due", "open")):
            out.append(d)
    return out


def _key(text):
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower().replace("é", "e")))


def grouped(wins):
    """[(store, [(product, [win, ...]), ...]), ...]: stores with something to buy first, then by name; products
    by soonest deadline; a product named the same way (any case or punctuation) is one product."""
    rank = {"due": 0, "open": 0, "check": 1, "bought": 2, "missed": 3, "no": 4}
    stores = {}
    for w in wins:
        s = stores.setdefault(_key(w["store"]) or "unknown", {"name": w["store"] or "Unknown store", "products": {}})
        p = s["products"].setdefault(_key(w["product"]) or "", {"name": w["product"] or "Unknown product", "wins": []})
        p["wins"].append(w)

    def first(ws):
        return (min(rank.get(w["status"], 0) for w in ws), min((w["deadline"] or "9999") for w in ws))

    out = []
    for s in stores.values():
        prods = [(p["name"], sorted(p["wins"], key=lambda w: (rank.get(w["status"], 0), w["deadline"] or "9999", w["account"])))
                 for p in s["products"].values()]
        prods.sort(key=lambda kv: (first(kv[1]), kv[0].lower()))
        out.append((s["name"], prods))
    out.sort(key=lambda s: (min(first(ws) for _, ws in s[1]), s[0].lower()))
    return out


def summary(wins):
    """(status, soonest deadline, words) for a product card."""
    tobuy = [w for w in wins if w["status"] in ("due", "open")]
    if tobuy:
        due = sorted(w["deadline"] for w in tobuy if w["deadline"])
        return "tobuy", (due[0] if due else ""), f"{len(tobuy)} to buy"
    check = [w for w in wins if w["status"] == "check"]
    if check:
        return "check", "", f"{len(check)} to check"
    if all(w["status"] == "no" for w in wins):
        return "no", "", "Not a win" if len(wins) == 1 else f"{len(wins)} not wins"
    if all(w["status"] == "bought" for w in wins):
        return "bought", "", "Bought" if len(wins) == 1 else f"All {len(wins)} bought"
    bought = sum(1 for w in wins if w["status"] == "bought")
    return "missed", "", f"{bought} bought · {len(wins) - bought} missed" if bought else "Missed"


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 4}


def match_orders(con):
    """Link a win to the order you placed for it: same store (a shared word in the store and the retailer, or the
    sender's domain), placed between the win and a day after its deadline, holding the product."""
    ensure(con)
    try:
        orders = con.execute("SELECT id, retailer, order_number, order_date, last_email_date, items, shipping_status,"
                             " recipient_email FROM tracked_orders").fetchall()
    except Exception:
        return 0
    used, n = set(), 0
    for w in con.execute("SELECT * FROM other_wins WHERE verdict = 'win' ORDER BY deadline, received").fetchall():
        start = (w["received"] or "")[:10]
        end = (datetime.fromisoformat(w["deadline"]) + timedelta(days=1)).date().isoformat() if w["deadline"] else \
            ((datetime.fromisoformat(w["received"]) + timedelta(days=14)).date().isoformat() if w["received"] else "")
        store_words = _words(w["store"]) | _words(w["domain"].split(".")[0] if w["domain"] else "")
        best, best_score = None, 0.6
        for o in orders:
            if o["id"] in used or not (store_words & _words(o["retailer"])):
                continue
            if w["account"] and o["recipient_email"] and o["recipient_email"].lower() != w["account"].lower():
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
                score = max(name_score(w["product"], name), name_score(name, w["product"]))
                if score > best_score:
                    best, best_score = o, score
        if best is None:
            if w["order_id"]:
                con.execute("UPDATE other_wins SET order_id=NULL, order_number='', order_status='' WHERE id=?", (w["id"],))
            continue
        used.add(best["id"])
        n += 1
        con.execute("UPDATE other_wins SET order_id=?, order_number=?, order_status=? WHERE id=?",
                    (best["id"], best["order_number"] or "", best["shipping_status"] or "", w["id"]))
    return n


# ---------------------------------------------------------------------------------------------------------------
# Scanning inboxes

def _search(imap, days):
    """UIDs of candidate emails in the selected folder (newest MAX_PER_INBOX)."""
    when = f" newer_than:{int(days)}d" if days else ""
    if is_gmail(imap):
        status_, data = imap.uid("SEARCH", "X-GM-RAW", _quote(QUERY + when))
        uids = set((data[0] or b"").split()) if status_ == "OK" and data else set()
        try:  # Japanese wording needs a UTF-8 literal
            imap.literal = (QUERY_JA + when).encode("utf-8")
            status_, data = imap.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
            uids |= set((data[0] or b"").split()) if status_ == "OK" and data else set()
        except Exception:
            pass
        finally:
            try:
                imap.literal = None
            except Exception:
                pass
    else:
        uids = set()
        for q in GENERIC:
            uids |= set(generic_search(imap, q, days) or [])
    return sorted(uids, key=lambda u: int(u))[-MAX_PER_INBOX:]


def scan_inbox(config, address, password, days=None, teach=None, skip=()):
    """Candidate wins in one inbox (All Mail and Spam), read-only."""
    found, seen = [], set()
    imap = connect(config, address, password, timeout=30)
    try:
        for folder, _ in folders(imap, config):
            if imap.select(folder, readonly=True)[0] != "OK":
                continue
            uids = _search(imap, days)
            for i in range(0, len(uids), 25):
                status_, data = imap.uid("FETCH", b",".join(uids[i:i + 25]), "(BODY.PEEK[])")
                for part in data or []:
                    if not isinstance(part, tuple):
                        continue
                    try:
                        w = parse(part[1], address, teach)
                    except Exception:
                        logger.exception("could not read a possible raffle email in %s", address)
                        continue
                    if w and w["message_id"] not in seen:
                        seen.add(w["message_id"])
                        found.append(w)
    finally:
        _close(imap)
    return found


def scan(config, days=None, on_inbox=None, teach=None):
    wins, problems, seen = [], [], set()
    for address, password in config.accounts:
        if on_inbox:
            on_inbox(address)
        try:
            for w in scan_inbox(config, address, password, days, teach):
                if w["message_id"] not in seen:
                    seen.add(w["message_id"])
                    wins.append(w)
        except (imaplib.IMAP4.error, OSError, RuntimeError) as e:
            logger.warning("other raffle scan of %s failed: %s", address, e)
            problems.append(f"{address}: {e}")
    logger.info("other raffle scan: %d candidate(s) in %d inbox(es)", len(wins), len(config.accounts))  # counts only
    return wins, problems


state = {"running": False, "inbox": "", "done": "", "problems": [], "lock": threading.Lock()}


def settle_unclear(con, config, wins):
    """Ask the local AI about the new unclear ones. When it isn't reachable they stay To check."""
    from .llm import LLMError, from_config
    seen = known(con)
    todo = [w for w in wins if w["verdict"] == "check" and w["message_id"] not in seen]
    if not todo:
        return 0
    llm = from_config(config)
    llm.ask_again = False
    asked = 0
    for w in todo:
        state.update(inbox=f"the local AI ({asked + 1} of {len(todo)} unclear)")
        try:
            ask_ai(llm, con, w)
            asked += 1
        except LLMError as e:
            logger.warning("other raffle wins: local AI unavailable, leaving %d to check (%s)", len(todo) - asked, e)
            break
    return asked


def _run(db_path, config, days):
    try:
        con = db.connect(db_path)
        wins, problems = scan(config, days, on_inbox=lambda a: state.update(inbox=a), teach=lessons(con))
        settle_unclear(con, config, wins)
        new = save(con, [w for w in wins if w["verdict"] != "no" or w["verdict_by"] == "ai"])
        from .orderstore import Store, repair_recipients
        Store(con)
        repair_recipients(con, config)
        matched = match_orders(con)
        real = sum(1 for w in wins if w["verdict"] == "win")
        check = sum(1 for w in wins if w["verdict"] == "check")
        state.update(done=f"Found {real} win(s){f' and {check} to check' if check else ''}, {new} new; "
                          f"{matched} matched to an order.", problems=problems)
    except Exception as e:
        logger.exception("other raffle scan failed")
        state.update(done="", problems=[str(e)])
    finally:
        state.update(running=False, inbox="", finished=time.time())


# ---------------------------------------------------------------------------------------------------------------
# The page

def email_id(w):
    """The email's own Message-ID (a win is stored as "<id>|account": one email sent to several accounts is one win
    each), or "" when the email had none and can't be opened again."""
    mid = (w.get("message_id") or "").rsplit("|", 1)[0]
    made_up = mid.startswith(f"<{w.get('inbox') or ''}:")  # parse() makes one up when the header is missing
    return mid if mid.startswith("<") and "@" in mid and not made_up else ""


SHEET_FIELDS = ("id", "store", "product", "account", "received", "deadline", "deadline_text", "status", "bought", "verdict",
                "verdict_by", "why", "order_id", "order_number", "order_status", "inbox", "sender", "domain", "subject",
                "snippet")


def _blueprint():
    from flask import Blueprint, current_app, jsonify, redirect, render_template, request

    from .config import Config

    bp = Blueprint("otherwins", __name__)

    def con():
        return ensure(db.connect(current_app.config["DB_PATH"]))

    def done():
        return jsonify(ok=True) if request.headers.get("X-Requested-With") else redirect(request.referrer or "/raffle-wins")

    @bp.get("/raffle-wins")
    def page():
        show = request.args.get("show", "all")
        show = show if show in ("all", "tobuy", "check", "bought", "missed", "no") else "all"
        c = con()
        match_orders(c)
        everything, nots = rows(c), rows(c, "no")
        wins = nots if show == "no" else [w for w in everything if show == "all" or w["status"] == show
                                          or (show == "tobuy" and w["status"] in ("due", "open"))]
        counts = {k: sum(1 for w in everything if w["status"] == k) for k in ("due", "open", "check", "bought", "missed")}
        counts["tobuy"] = counts["due"] + counts["open"]
        counts["no"] = len(nots)
        info = {w["id"]: dict({k: w.get(k) for k in SHEET_FIELDS}, email_id=email_id(w)) for w in wins}
        return render_template("otherwins.html", groups=grouped(wins), show=show, counts=counts, total=len(everything),
                               stores=len({_key(w["store"]) for w in everything}), state=state,
                               inboxes=len(Config.from_env().accounts), info=info, summary=summary,
                               not_win=NOT_WIN, blocked=blocked(c))

    @bp.post("/raffle-wins/scan")
    def start_scan():
        config = Config.from_env()
        days = request.form.get("days", type=int)
        days = None if days == 0 else (days or 365)
        with state["lock"]:
            if not state["running"] and config.accounts:
                state.update(running=True, done="", problems=[])
                threading.Thread(target=_run, args=(current_app.config["DB_PATH"], config, days), daemon=True).start()
        return redirect("/raffle-wins")

    @bp.get("/raffle-wins/state")
    def scan_state():
        return jsonify(running=state["running"], inbox=state["inbox"], done=state["done"])

    @bp.post("/raffle-wins/<int:win_id>/bought")
    def bought(win_id):
        set_bought(con(), win_id, request.form.get("bought") == "1")
        return done()

    @bp.post("/raffle-wins/<int:win_id>/verdict")
    def verdict(win_id):
        reason = request.form.get("reason", "")
        more = set_verdict(con(), win_id, request.form.get("won") == "1", reason if reason in NOT_WIN else "",
                           request.form.get("whole_sender") == "1")
        if request.headers.get("X-Requested-With"):
            return jsonify(ok=True, more=more)
        return done()

    @bp.post("/raffle-wins/unblock")
    def unblock_sender():
        unblock(con(), request.form.get("domain", ""))
        return done()

    @bp.post("/raffle-wins/<int:win_id>/fix")
    def fix(win_id):
        c = con()
        if request.form.get("store") is not None:
            set_store(c, win_id, request.form["store"])
        if request.form.get("product") is not None:
            set_product(c, win_id, request.form["product"])
        if request.form.get("deadline") is not None:
            set_deadline(c, win_id, request.form["deadline"])
        return done()

    @bp.post("/raffle-wins/store")
    def store_rename():
        rename_store(con(), request.form.get("old", ""), request.form.get("new", ""))
        return done()

    return bp


bp = _blueprint()
