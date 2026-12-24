"""Pull new emails from each inbox in turn, extract them with the local model, and store the results."""

import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from . import resale, sales
from .extract import (MONEY, botting_signals, cancel_signal, carrier_for, extract, find_tracking, food_items_only,
                      food_kind, looks_like_purchase, platforms_named, purchase_proof, resale_hits)
from .llm import LLMError, from_config as llm_for
from .mail import bottrack_own, fetch_emails, newest_emails
from . import packs
from .training import few_shot

logger = logging.getLogger("jigstream.sync")


RECHECK_DAYS = 60
ERROR_STREAK = 5
RETRY_AFTER = 30  # minutes before a quick check reads an email the model failed on again


def search_days(config, state):
    """How far back to search one inbox: None means the whole mailbox."""
    if config.full_history:
        return None
    if config.days_back:
        return config.days_back
    if state and state.get("last_synced_at"):
        last = datetime.fromisoformat(state["last_synced_at"])
        # Gmail's newer_than works in whole days; overlap by two so nothing slips through. Every sync also
        # looks back RECHECK_DAYS (60), so mail that was missed or labelled late still gets read and a late
        # cancel (Pokemon Center can cancel a month on) finds its order. Mail already read is skipped cheaply.
        return max(RECHECK_DAYS, (datetime.now(timezone.utc) - last).days + 2)
    return config.first_sync_days


QUIET_AFTER = 3  # a sender whose last emails were all "not relevant" this many times stops going to the model
# Subjects that always go to the model, whoever sends them.
TRANSACTIONAL = re.compile(r"\b(order|receipt|invoice|payment|paid|purchase|confirm|confirmation|ship|shipped|shipping|"
                           r"deliver|delivered|tracking|cancel|cancell?ed|refund|return|renew|renewal|subscription|"
                           r"charge|charged|billing|bill|sold|payout|sale)\b", re.I)
ADDRESS = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


def sender_address(sender):
    m = ADDRESS.search(sender or "")
    return m.group(0).lower() if m else (sender or "").strip().lower()


def quiet_senders(db):
    """Senders the model has only ever called "not relevant" (newsletters, sale ads), QUIET_AFTER times or more.
    Their next ads skip the model; anything with order, receipt, shipping, cancel or payment wording still goes."""
    useful, other = set(), {}
    for r in db.execute("SELECT sender, kind FROM emails WHERE kind IN ('other', 'order', 'botting_expense', 'sale')"):
        a = sender_address(r["sender"])
        if r["kind"] == "other":
            other[a] = other.get(a, 0) + 1
        else:
            useful.add(a)
    out = {a for a, n in other.items() if n >= QUIET_AFTER and a not in useful}
    from . import fresh
    out |= {a for a in fresh.quiet(db) if a not in useful}  # quiet before the last fresh start
    # The same ad sent to many forwarding addresses (iCloud Hide My Email gives every alias its own sender, so
    # "Target <alias@icloud.com>" never repeats): the same store name and subject, only ever "not relevant".
    ads, kept = {}, set()
    for r in db.execute("SELECT sender, subject, kind FROM emails WHERE kind IN ('other', 'order', 'botting_expense', 'sale')"):
        key = ad_key(r["sender"], r["subject"])
        if r["kind"] == "other":
            ads[key] = ads.get(key, 0) + 1
        else:
            kept.add(key)
    return out | {k for k, n in ads.items() if n >= QUIET_AFTER and k not in kept}


def ad_key(sender, subject):
    """The store's name and the subject, so one ad sent through many forwarding addresses counts as one sender."""
    name = (sender or "").split("<")[0].strip().strip('"').lower()
    domain = sender_address(sender).rsplit("@", 1)[-1]
    return ("ad", f"{name}|{domain}", re.sub(r"\s+", " ", (subject or "").strip().lower()))


# Subjects of bills and renewals that may show no receipt wording ("Your plan renewed"): they still go to the model.
BILLING = re.compile(r"\b(invoice|payment|paid|charged?|billing|bill|renew(al|ed)?|subscription|receipt|refund(ed)?|"
                     r"payouts?|sold|sale)\b", re.I)
# What a shipping notice says, newest step first. Only these are read without the model.
SHIP_STEPS = (
    ("delivered", re.compile(r"\b(has been|was|were|have been|got) delivered\b|\bdelivered:|^\W*delivered\b|"
                             r"\b(your )?(order|package|items?|shipment) (is|are) delivered\b", re.I | re.M)),
    ("out_for_delivery", re.compile(r"\bout for delivery\b", re.I)),
    ("shipped", re.compile(r"\b(has|have) shipped\b|\b(is|are) on (its|their|the) way\b|\bshipped\b|"
                           r"\bshipping confirmation\b|\bon the move\b", re.I)),
)


ENDING = re.compile(r"\border\b[^\n]{0,40}?\bending(?: in)?\s*(?:#\s*)?(\d{4})\b", re.I)


def order_by_ending(email, store):
    """(the last 4 digits an email gives instead of the order number, the one open order of that store they fit)
    ("order ending in 7484", as Target writes on item cancels and delivery-date changes). (None, None) when the
    email gives a full number or no ending; (digits, None) when no single order fits."""
    from .extract import find_order_number
    text = f"{email.subject}\n{(email.body or '')[:3000]}"
    m = ENDING.search(text)
    if not m or find_order_number(email):
        return None, None
    from .booktrain import domain
    digits, shop = m.group(1), domain(email.sender).split(".")[0]
    rows = [r for r in store.db.execute(
        "SELECT * FROM tracked_orders WHERE order_number LIKE ? AND COALESCE(shipping_status, '')"
        " NOT IN ('cancelled', 'refunded', 'returned', 'not_an_order', 'expense', 'sale')", (f"%{digits}",))
        if re.sub(r"\D", "", r["order_number"] or "").endswith(digits)]
    if len(rows) > 1 and shop:
        rows = [r for r in rows if shop in re.sub(r"[^a-z]", "", (r["retailer"] or "").lower())
                or shop in (r["merge_key"] or "").lower()]
    return digits, (rows[0] if len(rows) == 1 else None)


def ending_update(email, store):
    """An email that names its order only by the last 4 digits: joined to that order, as your bookkeeping sheet
    does. A partial cancel or a new delivery date changes nothing but adds the email to the order; shipped or
    delivered moves it on; a full cancel cancels it. Never a price, never a new order. Returns (result or None,
    whether the email named an order this way)."""
    digits, row = order_by_ending(email, store)
    if digits is None:
        return None, False
    if row is None:
        return None, True
    subject = email.subject or ""
    status = row["shipping_status"]
    signal = cancel_signal(email)
    if signal == "cancelled":
        status = "cancelled"
    elif not re.search(r"\bcancel", subject, re.I):
        status = next((step for step, pattern in SHIP_STEPS if pattern.search(subject)), status)
    tracking, carrier = find_tracking(f"{subject}\n{(email.body or '')[:20000]}")
    return {"kind": "order", "retailer": row["retailer"], "order_number": row["order_number"], "order_date": None,
            "items": [], "total": None, "currency": row["currency"], "shipping_address": None, "shipping_name": None,
            "recipient_email": None, "tracking_number": tracking, "tracking_url": None,
            "carrier": carrier or carrier_for(tracking), "shipping_status": status, "estimated_delivery": None}, True


def one_off(email):
    """No order number, tracking number or cancel in it: nothing that makes one copy differ from the next, so
    the same store and subject read as "not relevant" once is the same ad again."""
    from .extract import find_order_number
    return not find_order_number(email) and not cancel_signal(email) \
        and not find_tracking(f"{email.subject}\n{(email.body or '')[:20000]}")[0]


def shipping_update(email, store, label=None):
    """A shipping notice ("your order has shipped", "out for delivery", "delivered") with a tracking number, for
    exactly one order you already have: what to save, without asking the model. The order's items and prices
    stay as read from its confirmation. None for anything else (no tracking, a cancel or refund, an order not
    seen yet, two orders named), which goes to the model as before. label: what your bookkeeping sheet says
    emails like this are; "shipped" needs no tracking number, "cancelled" cancels the order it names."""
    subject = email.subject or ""
    if label == "cancelled" and cancel_signal(email) == "cancelled" and (row := store.order_named_in(email)) is not None:
        return {"kind": "order", "retailer": row["retailer"], "order_number": row["order_number"], "order_date": None,
                "items": [], "total": None, "currency": row["currency"], "shipping_address": None,
                "shipping_name": None, "recipient_email": None, "tracking_number": None, "tracking_url": None,
                "carrier": None, "shipping_status": "cancelled", "estimated_delivery": None}
    if label not in (None, "shipped"):
        return None
    if cancel_signal(email) or re.search(r"\b(refund|return|cancel|delay|exception|problem|unable)\w*", subject, re.I):
        return None
    status = next((step for step, pattern in SHIP_STEPS if pattern.search(subject)), None)
    if not status and label == "shipped":
        status = "delivered" if re.search(r"\barriv|\bdeliver", subject, re.I) else "shipped"
    if not status:
        return None
    tracking, carrier = find_tracking(f"{subject}\n{(email.body or '')[:20000]}")
    if not tracking and label != "shipped":
        return None
    row = store.order_named_in(email)
    if row is None:
        return None
    from .extract import find_tracking_url
    return {"kind": "order", "retailer": row["retailer"], "order_number": row["order_number"], "order_date": None,
            "items": [], "total": None, "currency": row["currency"], "shipping_address": None, "shipping_name": None,
            "recipient_email": None, "tracking_number": tracking,
            "tracking_url": find_tracking_url(email.body or "", tracking), "carrier": carrier or carrier_for(tracking),
            "shipping_status": status, "estimated_delivery": None}


def header_skip(store, quiet):
    """For mail.fetch_emails: whether an email can be left undownloaded from its headers alone (BotTrack's own
    mail, or a sender that only ever sends ads with no order wording in the subject). Emails you labelled by
    hand are always downloaded. Runs on the download thread, so it reads nothing from the database itself."""
    hand = {r[0] for r in store.db.execute(
        "SELECT message_id FROM training_examples WHERE corrected IS NOT NULL AND message_id IS NOT NULL")}
    hand |= {r[0] for r in store.db.execute("SELECT message_id FROM inbox_labels")}
    quiet = set(quiet)  # a copy: the sync adds to its own while this thread reads

    def skip(message_id, sender, subject):
        if not message_id or message_id in hand:
            return False
        return bottrack_own(subject) or (sender_address(sender) in quiet and not TRANSACTIONAL.search(subject or "")
                                         and not BILLING.search(subject or ""))
    return skip


def ahead(items, n=3):
    """Run the generator `items` in the background, keeping up to n results ready, so the next email downloads
    while the model reads this one. Errors come out where they happened; closing it stops the download."""
    import queue
    import threading
    box, done, END = queue.Queue(maxsize=n), threading.Event(), object()

    def work():
        try:
            for item in items:
                while not done.is_set():
                    try:
                        box.put((item, None), timeout=0.5)
                        break
                    except queue.Full:
                        continue
                if done.is_set():
                    break
        except BaseException as e:  # handed to the reader
            box.put((END, e))
            return
        finally:
            if done.is_set():
                items.close()
        box.put((END, None))

    thread = threading.Thread(target=work, daemon=True, name="email-download")
    thread.start()
    try:
        while True:
            item, error = box.get()
            if item is END:
                if error is not None:
                    raise error
                return
            yield item
    finally:
        done.set()
        while thread.is_alive():  # make room so the worker can see it should stop
            try:
                box.get_nowait()
            except queue.Empty:
                pass
            thread.join(0.1)


def hand_answer(db, message_id):
    """What you said this email is, when you corrected it (an Inbox label or a status fix), newest first. Read again
    after a fresh start, it's saved as you said, not as the AI guesses."""
    row = db.execute("SELECT corrected FROM training_examples WHERE message_id = ? AND corrected IS NOT NULL"
                     " ORDER BY created_at DESC, id DESC LIMIT 1", (message_id,)).fetchone()
    if row:
        try:
            answer = json.loads(row[0])
        except (TypeError, ValueError):
            answer = None
        if isinstance(answer, dict) and answer.get("kind"):
            return answer
    row = db.execute("SELECT label FROM inbox_labels WHERE message_id = ?", (message_id,)).fetchone()
    if row:
        from .inbox import LABELS
        target = LABELS.get(row[0], (None, {}))[1]
        if target.get("kind") == "other":
            return dict(target)
    return None


# Left out of the log line for each email, so logs sent to the developer never carry names or addresses.
PRIVATE = ("kind", "items", "shipping_address", "shipping_name", "recipient_email", "account")


class Book(dict):
    """What your bookkeeping sheet taught: {(store domain, subject shape): label}, and in .orders every order it
    keeps by number (booktrain.book_orders), with its real total and status."""
    orders = {}
    senders = {}


def book_labels(db):
    """Book: the subject rules ("order", "shipped", "cancelled", "partial", "refunded" or "other") and the orders
    your bookkeeping sheet taught (Training > Learn from a sheet)."""
    from . import booktrain
    booktrain.ensure(db)
    book = Book({(r["sender_domain"], r["shape"]): r["label"]
                 for r in db.execute("SELECT sender_domain, shape, label FROM book_rules")})
    book.orders = booktrain.book_orders(db)
    book.senders = {r[0]: r[1] for r in db.execute("SELECT sender_domain, category FROM book_senders")}
    return book


def book_label(email, book):
    """What emails like this one are: your bookkeeping sheet's rule for its store and subject when it taught
    one, else the built-in store templates (mailrules), else None."""
    from . import mailrules
    if book:
        from .booktrain import domain, shape
        mine = book.get((domain(email.sender), shape(email.subject)))
        if mine:
            return mine
    return mailrules.label(email)


def process(email, store, llm, config, counts, log, examples=(), platforms=(), quiet=(), words=(), book=None):
    """Read one email and save what it is. words: your resale product words. book: what your bookkeeping sheet
    taught (book_labels). Returns the result, or None when the email was skipped or failed."""
    if bottrack_own(email.subject):  # BotTrack's own mail, like a friend's logs: never their orders in yours
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        return
    seller = bool(platforms_named(email, platforms))  # a selling app's payout or trade-in reads differently
    hand = hand_answer(store.db, email.message_id) if email.message_id else None
    label = None if hand else book_label(email, book)
    category = None
    if not hand and getattr(book, "senders", None):
        from .booktrain import domain, sender_says
        category = book.senders.get(domain(email.sender))
        if sender_says(category) == "skip" and not seller and not (resale_hits(email, words) and purchase_proof(email)):
            store.record_email(email, "other")  # your bookkeeping sheet files this store's mail as personal or ignored
            counts["other"] += 1
            logger.debug("not an order (your bookkeeping sheet files this store as %s): %s | %s", category,
                         email.sender, email.subject[:80])
            return {"kind": "other"}
    if label == "other" and not seller and not (resale_hits(email, words) and purchase_proof(email)):
        store.record_email(email, "other")  # your bookkeeping sheet says emails like this aren't orders
        counts["other"] += 1
        logger.debug("not an order (your bookkeeping sheet): %s | %s", email.sender, email.subject[:80])
        return {"kind": "other"}
    if seller and MONEY.search(f"{email.subject}\n{email.body[:20000]}"):
        quiet = ()
    elif not looks_like_purchase(email) and not hand:
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        logger.debug("skipped (no price or tracking): %s | %s", email.sender, email.subject[:80])
        return
    if not seller and not hand and (food := food_kind(email)) and not resale_hits(email, words):  # dinner or groceries
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        logger.info("skipped (%s order): %s | %s", food, email.sender, email.subject[:80])
        return
    if not seller and not hand and not purchase_proof(email) and not botting_signals(email) \
            and not BILLING.search(email.subject or "") \
            and not ENDING.search(f"{email.subject}\n{(email.body or '')[:3000]}"):
        # No order number, receipt, payment, tracking or cancel: an order read from it is thrown away as an ad
        # anyway (extract), and nothing in it says botting tool or bill, so the model's 20-odd seconds buy nothing.
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        logger.debug("skipped (no proof of purchase): %s | %s", email.sender, email.subject[:80])
        return
    if not hand and not seller:
        update, by_ending = ending_update(email, store)
        if update:
            store.save(email, update)
            counts["order"] += 1
            logger.info("order update by its last 4 digits, without the model: %s | %s", email.sender,
                        email.subject[:80])
            return update
        if by_ending:  # its order isn't read yet (newest mail comes first): left for the next sync to join
            counts["waiting"] = counts.get("waiting", 0) + 1
            logger.debug("waiting for the order it names by its last 4 digits: %s | %s", email.sender,
                         email.subject[:80])
            return
    if not hand and not seller and (update := shipping_update(email, store, label)):  # news about an order you have
        store.save(email, update)
        counts["order"] += 1
        logger.info("order shipping update without the model: %s | %s -> %s", email.sender, email.subject[:80],
                    update["shipping_status"])
        return update
    if hand and hand.get("kind") == "other":  # you said it isn't an order: no need to ask the model
        store.record_email(email, "other")
        counts["other"] += 1
        logger.debug("not an order (your label): %s | %s", email.sender, email.subject[:80])
        return hand
    if not hand and isinstance(quiet, set) and ("run", *ad_key(email.sender, email.subject)) in quiet \
            and one_off(email):
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        logger.debug("skipped (the same ad was read earlier in this sync): %s | %s", email.sender, email.subject[:80])
        return
    if not hand and not (resale_hits(email, words) and purchase_proof(email)) and (
            (sender_address(email.sender) in quiet and not TRANSACTIONAL.search(email.subject or ""))
            or (ad_key(email.sender, email.subject) in quiet and not purchase_proof(email))):
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        logger.debug("skipped (sender only sends ads): %s | %s", email.sender, email.subject[:80])
        return
    started = time.monotonic()
    try:
        shown = examples(email) if callable(examples) else examples  # the examples closest to this email
        hint = examples.hint(email) if hasattr(examples, "hint") else ""  # what other users taught about this store
        if category and sender_says(category):  # how your bookkeeping sheet files this store's mail
            hint += (f"\n\n(Your bookkeeping files this store's emails as: {category}. Use it for the kind, unless "
                     "the email clearly says otherwise.)")
        result = extract(llm, email, config.max_body_chars, shown, platforms, words, hint, label)
    except LLMError as e:
        if "Could not reach" in str(e):
            raise
        store.record_email(email, "error", str(e)[:500])
        counts["error"] += 1
        counts["streak"] = counts.get("streak", 0) + 1
        log(f"  ! {email.subject[:70]}: {e}", file=sys.stderr)
        if counts["streak"] >= ERROR_STREAK:  # the engine is failing on everything; stop instead of grinding on
            raise LLMError(f"The local model failed on {ERROR_STREAK} emails in a row; stopping this sync. Last: {e}")
        return
    counts.pop("streak", None)
    if not hand and not seller and result.get("kind") == "order" and food_items_only(result) \
            and not resale_hits(email, words):  # every item is food: dinner or groceries the wording didn't show
        store.record_email(email, "skipped")
        counts["skipped"] += 1
        logger.info("skipped (food items only): %s | %s", email.sender, email.subject[:80])
        return
    if not hand and getattr(book, "orders", None):  # the sheet knows this order: its total and status are the truth
        from .booktrain import use_truth
        result, _ = use_truth(dict(result), book.orders)
    if hand:  # your correction wins over what the model says now
        from .extract import normalize
        if hand.get("kind") != result.get("kind"):
            result = normalize(hand, email)
        else:
            result = dict(result)
            for k in ("shipping_status", "category", "platform", "sale_price", "fees", "payout"):
                if hand.get(k) is not None:
                    result[k] = hand[k]
    if result.get("kind") == "other" and not hand and isinstance(quiet, set) and one_off(email):
        # The same ad again (one per Hide My Email alias) skips the model for the rest of this sync, not only
        # from the next one on.
        quiet.add(("run", *ad_key(email.sender, email.subject)))
    store.save(email, result)
    counts[result["kind"]] = counts.get(result["kind"], 0) + 1
    logger.info("%s in %.1fs: %s | %s -> %s", result["kind"], time.monotonic() - started, email.sender,
                email.subject[:80], {k: v for k, v in result.items() if k not in PRIVATE})
    if result["kind"] != "other":
        label = result.get("retailer") or result.get("vendor") or result.get("platform")
        log(f"  {result['kind']:<16} {label or '?'}: {email.subject[:60]}")
    return result


def run_sync(config, store, emails=None, llm=None, log=print, progress=None, stop=None):
    """Sync every configured inbox one after another. `emails` replaces Gmail in tests.
    progress(text) is called as work advances, for the dashboard. stop() returning True ends the sync
    after the email being read; every email read so far is kept, so the next sync carries on from there."""
    llm = llm or llm_for(config)
    progress = progress or (lambda text: None)
    stop = stop or (lambda: False)
    cli_log = log

    def log(message, file=None):
        # Everything shown on the command line also goes to logs/app.log.
        (logger.warning if file is sys.stderr else logger.info)(message.strip())
        cli_log(message, file=file) if file else cli_log(message)

    logger.info("sync started: %d inbox(es), model %s, %s", len(config.accounts), config.llm_model,
                "whole mailbox" if config.full_history else f"days={config.days_back or 'auto'}")
    counts = {"order": 0, "botting_expense": 0, "other": 0, "skipped": 0, "error": 0, "failed_inboxes": []}
    platforms = sales.platforms(store.db)
    moved = sales.move_misread(store.db, platforms)  # "you sold it" emails saved as orders before
    if moved:
        log(f"  {len(moved)} order(s) were really sales; moved to Sales")
    config.search_query = sales.with_terms(config.search_query, sales.custom_platforms(store.db))
    seen = store.seen_ids()
    examples = packs.picker(store, few_shot(store)) if config.use_examples else []
    quiet = quiet_senders(store.db)
    words = resale.words(store.db)
    book = book_labels(store.db)
    if quiet:
        logger.info("%d sender(s) only send ads; their ads skip the model", len(quiet))
    if examples:
        logger.info("%d training example(s) to pick from (yours and shared)", len(examples))

    if emails is not None:
        for email in emails:
            if email.message_id not in seen:
                process(email, store, llm, config, counts, log, examples, platforms, quiet, words, book)
        counts.pop("streak", None)
        return counts

    if not config.accounts:
        raise RuntimeError("No inboxes configured. Set GMAIL_ACCOUNTS or GMAIL_ADDRESS in .env (see README).")

    for n, (address, password) in enumerate(config.accounts, 1):
        if stop():
            break
        started = datetime.now(timezone.utc).isoformat()
        days = search_days(config, store.account_state(address))
        span = "whole mailbox" if days is None else f"last {days} days"
        log(f"[{n}/{len(config.accounts)}] {address}: {span}")
        total = {"n": 0}
        where = f"Inbox {n} of {len(config.accounts)} ({address})"
        progress(f"{where}: signing in ({span})...")

        def on_total(count, address=address, where=where):
            total["n"] = count
            log(f"  {count} new emails to check")
            progress(f"{where}: {count:,} new emails to check")

        progress(f"Inbox {n} of {len(config.accounts)} ({address}): finding new emails ({span})...")
        try:
            emails = fetch_emails(config, address, password, days, seen, on_total,
                                  skip_head=header_skip(store, quiet),
                                  on_step=lambda text, where=where: progress(f"{where}: {text}"))
            for i, email in enumerate(ahead(emails), 1):
                if stop():
                    break
                progress(f"{where}: email {i:,} of {total['n']:,}")
                if email.message_id in seen:
                    continue
                if email.header_only:  # its headers were enough: never downloaded
                    store.record_email(email, "skipped")
                    counts["skipped"] += 1
                    seen.add(email.message_id)
                    continue
                process(email, store, llm, config, counts, log, examples, platforms, quiet, words, book)
                seen.add(email.message_id)
        except LLMError:
            raise
        except Exception as e:  # a bad password or network drop on one inbox shouldn't stop the others
            counts["failed_inboxes"].append(address)
            log(f"  ! {address}: {e}", file=sys.stderr)
            continue
        if stop():  # stopped part way, so this inbox's range isn't done
            counts["stopped"] = True
            break
        # A capped run (MAX_EMAILS) hasn't finished the range, so don't record it as synced.
        if not (config.max_emails and total["n"] >= config.max_emails):
            store.mark_synced(address, started, full=days is None)
    if moved and not stop():  # the AI re-reads them as sales (payout, fees) and learns from it
        from .inbox import label_emails
        for sale, mails in moved:
            label_emails(config, store, llm, mails, "sale", sale)
    counts.pop("streak", None)
    logger.info("sync %s: %s", "stopped" if counts.get("stopped") else "finished", summary(counts))
    return counts


def quick_check(config, store, llm=None, newest=0, stop=None, fetch=None):
    """Read the last day of email in every inbox (only the newest `newest` when set), so new orders, shipping and
    cancels show up within minutes instead of waiting for the next full sync. Emails already read are skipped by Message-ID before anything
    is downloaded. fetch replaces Gmail in tests. Returns the counts, like run_sync."""
    stop = stop or (lambda: False)
    fetch = fetch or newest_emails
    counts = {"order": 0, "botting_expense": 0, "other": 0, "skipped": 0, "error": 0, "failed_inboxes": []}
    picked = {}
    config.search_query = sales.with_terms(config.search_query, sales.custom_platforms(store.db))

    def known(ids):
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        # An email the model failed on is tried again at most every RETRY_AFTER minutes, not on every check:
        # a reply that keeps failing would otherwise hold the model for minutes each time.
        since = (datetime.now(timezone.utc) - timedelta(minutes=RETRY_AFTER)).isoformat()
        return {r[0] for r in store.db.execute(
            "SELECT message_id FROM emails WHERE (error IS NULL OR processed_at > ?) AND message_id IN (%s)"
            % marks, [since, *ids])}

    def log(message, file=None):
        (logger.warning if file is sys.stderr else logger.debug)(message.strip())

    for address, password in config.accounts:
        if stop():
            break
        try:
            for email in fetch(config, address, password, newest, known):
                if stop():
                    break
                if not picked:  # only worth building once there's something new to read
                    llm = llm or llm_for(config)
                    picked.update(platforms=sales.platforms(store.db), quiet=quiet_senders(store.db),
                                  words=resale.words(store.db), book=book_labels(store.db),
                                  examples=packs.picker(store, few_shot(store)) if config.use_examples else [])
                process(email, store, llm, config, counts, log, picked["examples"], picked["platforms"],
                        picked["quiet"], picked["words"], picked["book"])
        except LLMError:
            raise
        except Exception as e:
            counts["failed_inboxes"].append(address)
            logger.warning("quick check of %s failed: %s", address, e)
    counts.pop("streak", None)
    if picked:
        logger.info("quick check: %s", summary(counts))
    return counts


def sale_query(platforms):
    """A Gmail search for every email naming a selling platform."""
    words = [f'"{p}"' if " " in p else p for p in platforms]
    if "Tradepost" in platforms:
        words.append('"trade post"')
    return f"({' OR '.join(dict.fromkeys(words))} OR buylist OR \"trade-in\") -in:trash"


def find_sales(config, store, llm=None, days=365, stop=None, progress=None, fetch=None):
    """Go back over a year of mail from selling platforms (Tradepost, StockX, eBay...) and read again every one
    not already saved as a sale, order or expense, so payouts the sync skipped or called "not relevant" are found.
    Returns the counts, like run_sync."""
    import dataclasses
    stop, progress, fetch = stop or (lambda: False), progress or (lambda text: None), fetch or fetch_emails
    platforms = sales.platforms(store.db)
    search = dataclasses.replace(config, search_query=sale_query(platforms))
    counts = {"order": 0, "botting_expense": 0, "sale": 0, "other": 0, "skipped": 0, "error": 0, "failed_inboxes": []}
    done = {r[0] for r in store.db.execute(
        "SELECT message_id FROM emails WHERE kind IN ('order', 'botting_expense', 'sale') AND error IS NULL")}
    done |= {r[0] for r in store.db.execute("SELECT message_id FROM sales")}
    llm = llm or llm_for(config)
    examples = packs.picker(store, few_shot(store)) if config.use_examples else []
    words = resale.words(store.db)

    def log(message, file=None):
        (logger.warning if file is sys.stderr else logger.info)(message.strip())

    for n, (address, password) in enumerate(config.accounts, 1):
        if stop():
            break
        try:
            for i, email in enumerate(fetch(search, address, password, days, done), 1):
                if stop():
                    break
                progress(f"Looking for sales in inbox {n} of {len(config.accounts)}: email {i}")
                if email.message_id in done:
                    continue
                process(email, store, llm, config, counts, log, examples, platforms, words=words)
                done.add(email.message_id)
        except LLMError:
            raise
        except Exception as e:
            counts["failed_inboxes"].append(address)
            logger.warning("finding sales in %s failed: %s", address, e)
    counts.pop("streak", None)
    logger.info("find sales: %s", summary(counts))
    return counts


def find_resale(config, store, llm=None, days=365, stop=None, progress=None, fetch=None):
    """Go back over a year of mail naming your resale words (Pokémon, One Piece, NeeDoh...) and read again every
    email not already saved as an order or sale, so receipts from Sam's Club, Aldi or a store visit that were
    skipped, called "not relevant" or filed as supplies become orders. Emails you labelled by hand are left alone.
    Returns the counts, like run_sync."""
    import dataclasses
    stop, progress, fetch = stop or (lambda: False), progress or (lambda text: None), fetch or fetch_emails
    words = resale.words(store.db)
    counts = {"order": 0, "botting_expense": 0, "sale": 0, "other": 0, "skipped": 0, "error": 0, "failed_inboxes": []}
    query = resale.gmail_query(words)
    if not query:
        resale.mark_checked(store.db, words)
        return counts
    search = dataclasses.replace(config, search_query=query)
    done = {r[0] for r in store.db.execute(
        "SELECT message_id FROM emails WHERE kind IN ('order', 'sale', 'not_an_order') AND error IS NULL")}
    done |= {r[0] for r in store.db.execute("SELECT message_id FROM inbox_labels")}
    llm = llm or llm_for(config)
    examples = packs.picker(store, few_shot(store)) if config.use_examples else []
    platforms = sales.platforms(store.db)

    def log(message, file=None):
        (logger.warning if file is sys.stderr else logger.info)(message.strip())

    finished = True
    for n, (address, password) in enumerate(config.accounts, 1):
        if stop():
            finished = False
            break
        try:
            for i, email in enumerate(fetch(search, address, password, days, done), 1):
                if stop():
                    finished = False
                    break
                progress(f"Re-checking receipts with resale items in inbox {n} of {len(config.accounts)}: email {i}")
                if email.message_id in done:
                    continue
                if not purchase_proof(email):  # an ad or newsletter naming them: not worth the model's time
                    counts["skipped"] += 1
                    done.add(email.message_id)
                    continue
                process(email, store, llm, config, counts, log, examples, platforms, words=words)
                done.add(email.message_id)
        except LLMError:
            raise
        except Exception as e:
            finished = False
            counts["failed_inboxes"].append(address)
            logger.warning("re-checking resale receipts in %s failed: %s", address, e)
    if finished:
        resale.mark_checked(store.db, words)
    counts.pop("streak", None)
    logger.info("resale re-check: %s", summary(counts))
    return counts


def clean_ad_orders(config, store, stop=None, opener=None):
    """Orders saved from ads before purchase proof was needed (a comic shop's newsletter listing Pokémon packs with
    prices): each order read from email only, with no tracking, has its emails opened again, and when none of them
    shows an order number, receipt or payment it leaves Orders (Training > Resale products lists them, with Put
    back). Runs until it has been through every order saved before; orders saved since passed the check when
    they were read. Returns how many were taken out."""
    from .inbox import open_email
    if resale.state(store.db, "ads_cleaned"):
        return 0
    stop, opener = stop or (lambda: False), opener or (lambda a, m: open_email(config, a, m))
    out, stopped = 0, False
    for o in resale.ad_candidates(store.db, limit=5000):
        if stop():
            stopped = True
            break
        ids = json.loads(o["message_ids"] or "[]")
        rows = {r["message_id"]: dict(r) for r in store.db.execute(
            "SELECT message_id, account, subject FROM emails WHERE message_id IN (%s)" % ",".join("?" * len(ids)), ids)}
        proof, missing, subject = False, False, ""
        for mid in ids:
            row = rows.get(mid)
            try:
                email = opener(row["account"], mid) if row and row["account"] else None
            except Exception as e:
                logger.warning("couldn't re-open an order email to check it's not an ad: %s", e)
                email = None
            if email is None:
                missing = True  # can't tell; leave it
                break
            subject = subject or email.subject or ""
            if purchase_proof(email):
                proof = True
                break
        if missing:
            continue
        if proof:
            resale.mark_ad_checked(store.db, o["id"])
        else:
            resale.take_out_ad(store.db, o, subject)
            out += 1
    if not stopped:
        resale.state(store.db, "ads_cleaned", datetime.now(timezone.utc).isoformat())
    if out:
        logger.info("%d order(s) were ads and left Orders", out)
    return out


def clean_food_orders(config, store, stop=None, opener=None):
    """Food, restaurant and grocery orders saved before BotTrack left them out: each order whose store, items or
    subject sound like food has its emails opened again, and when they read as a food or grocery order
    (extract.food_kind) and name none of your resale words, it leaves Orders. Training > Resale products lists
    them with Put back. Runs once, until it has been through every order. Returns how many were taken out."""
    from .inbox import open_email
    if resale.state(store.db, FOOD_CLEANED):
        return 0
    stop, opener = stop or (lambda: False), opener or (lambda a, m: open_email(config, a, m))
    words = resale.words(store.db)
    out, stopped = 0, False
    for o in resale.food_candidates(store.db):
        if stop():
            stopped = True
            break
        ids = json.loads(o["message_ids"] or "[]")
        rows = {r["message_id"]: dict(r) for r in store.db.execute(
            "SELECT message_id, account FROM emails WHERE message_id IN (%s)" % ",".join("?" * len(ids)), ids)}
        why, subject = None, ""
        for mid in ids:
            row = rows.get(mid)
            try:
                email = opener(row["account"], mid) if row and row["account"] else None
            except Exception as e:
                logger.warning("couldn't re-open an order email to check it's not a food order: %s", e)
                email = None
            kind = (food_kind(email) or ("food" if food_items_only({"items": json.loads(o.get("items") or "[]"),
                                                              "tracking_number": o.get("tracking_number")}) else None)) \
                if email is not None and not resale_hits(email, words) else None
            if not kind:  # can't tell, or a real order: leave it
                why = None
                break
            why, subject = why or kind, subject or email.subject or ""
        if why:
            resale.take_out_ad(store.db, o, subject, why=why)
            out += 1
    if not stopped:
        resale.state(store.db, FOOD_CLEANED, datetime.now(timezone.utc).isoformat())
    if out:
        logger.info("%d food or grocery order(s) left Orders", out)
    return out


# Raise the number when the check learns something new, so saved orders are gone through again (v2: groceries).
FOOD_CLEANED = "food_cleaned_v3"  # v3: orders whose items are all food


def summary(counts):
    """One line for the dashboard and the log."""
    text = (f"{counts['order']} order emails, {counts['botting_expense']} botting receipts, "
            + (f"{counts['sale']} sales, " if counts.get("sale") else "") +
            f"{counts['other']} not relevant, {counts['skipped']} skipped without the model, "
            + (f"{counts['waiting']} waiting for their order, " if counts.get("waiting") else "") +
            f"{counts['error']} errors")
    if counts["failed_inboxes"]:
        text += f". Could not sync: {', '.join(counts['failed_inboxes'])}"
    return text + "."
