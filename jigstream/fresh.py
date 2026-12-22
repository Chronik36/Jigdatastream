"""Start fresh: clear what BotTrack read from your email and read it all again with today's rules, keeping what you
taught it.

What's cleared: every order, expense and sale that came from an email, the list of emails already read, and each
inbox's sync position, so the next sync reads the last year (or the whole mailbox) again from scratch.

What stays: anything you typed in by hand (orders, expenses, sales), your corrections and training, inbox sign-ins
and settings, profiles, cards, proxies, accounts, bank charges, Discord checkouts, raffle wins and Books.

Your fixes come back on their own. Before clearing, each hand fix on an email order or expense (a status or price
you set, "Not mine", "address is fine", Put back, a review verdict, a charge or raffle win you linked by hand) is
kept against the emails it came from (fresh_carry). When the new sync reads one of those emails again,
Store.save puts the fix back on the new row (apply_for).

Before anything is cleared, a locked backup is saved (backup.py) under its own name, so the daily backups never
rotate it away, and Backups > Restore can bring everything back.

The same step tidies what BotTrack learned (audit/prune): corrections that break a rule you set later (an item-only
cancel taught as a cancelled order, a food or grocery order taught as an order), older corrections of an email you
corrected again, corrections without their email text, ones made from BotTrack's own emails, exact repeats,
inbox labels that never applied, and other users' shared lessons that contradict your own corrections.
"""
import json
import logging
import re
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for

from . import db

logger = logging.getLogger("jigstream.fresh")
bp = Blueprint("fresh", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS fresh_carry (message_id TEXT, grp TEXT, kind TEXT, fix TEXT, at TEXT,
    PRIMARY KEY (message_id, grp));
CREATE INDEX IF NOT EXISTS fresh_carry_grp ON fresh_carry (grp);
CREATE TABLE IF NOT EXISTS fresh_quiet (sender TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS fresh_runs (id INTEGER PRIMARY KEY, at TEXT, summary TEXT);
"""
state = {"running": False, "step": "", "last": "", "error": ""}
_lock = threading.Lock()


def ensure(con):
    return db.setup_once(con, "fresh", lambda c: c.executescript(SCHEMA))


def _now():
    return datetime.now(timezone.utc).isoformat()


def _has(con, table):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone())


def _cols(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _ids(rows):
    return ",".join(str(int(i)) for i in rows) or "NULL"


# ---------------------------------------------------------------- what would be cleared

def read_ids(con):
    """Message ids of every email BotTrack has read."""
    return {r[0] for r in con.execute("SELECT message_id FROM emails")}


def email_orders(con, read=None):
    """Orders that came from email: they list emails, all of them read by the sync, and weren't typed in by hand."""
    read = read_ids(con) if read is None else read
    out = []
    for r in con.execute("SELECT id, message_ids, account FROM tracked_orders"):
        mids = json.loads(r["message_ids"] or "[]")
        if mids and r["account"] != "added by hand" and all(m in read for m in mids):
            out.append(r["id"])
    return out


def email_rows(con, table, read=None):
    if not _has(con, table):
        return []
    read = read_ids(con) if read is None else read
    return [r[0] for r in con.execute(f"SELECT id, message_id FROM {table}") if r[1] in read]


def plan(con):
    """Counts for the page: what goes, what stays, and what the tidy-up would drop."""
    from .orderstore import Store
    Store(con)  # tables exist
    read = read_ids(con)
    orders = email_orders(con, read)
    total_orders = con.execute("SELECT COUNT(*) FROM tracked_orders").fetchone()[0]
    expenses = email_rows(con, "expenses", read)
    total_expenses = con.execute("SELECT COUNT(*) FROM expenses").fetchone()[0]
    sales_rows = email_rows(con, "sales", read)
    total_sales = con.execute("SELECT COUNT(*) FROM sales").fetchone()[0] if _has(con, "sales") else 0
    fixes = len(_carry_rows(con, orders, expenses))
    corrections = con.execute("SELECT COUNT(*) FROM training_examples WHERE corrected IS NOT NULL").fetchone()[0]
    labels = con.execute("SELECT COUNT(*) FROM inbox_labels").fetchone()[0]
    return {"emails": len(read), "orders": len(orders), "orders_kept": total_orders - len(orders),
            "expenses": len(expenses), "expenses_kept": total_expenses - len(expenses),
            "sales": len(sales_rows), "sales_kept": total_sales - len(sales_rows),
            "fixes": fixes, "corrections": corrections, "inbox_labels": labels,
            "accounts": con.execute("SELECT COUNT(*) FROM mail_accounts").fetchone()[0],
            "findings": audit(con)}


# ---------------------------------------------------------------- tidying what BotTrack learned

def _answer(text):
    try:
        out = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _email_of(ex):
    """The email a correction was made on, rebuilt from its prompt (From/Subject/Date lines, then the text)."""
    prompt = ex.get("prompt") or ""
    body = prompt.split("\n\n", 1)[1] if "\n\n" in prompt else prompt
    return SimpleNamespace(subject=ex.get("subject") or "", body=body, sender=ex.get("sender") or "", images=None,
                           message_id=ex.get("message_id"), date=ex.get("email_date"), account=None)


def _signature(answer):
    kind = answer.get("kind")
    return (kind, answer.get("shipping_status") if kind == "order" else None)


def _domain(sender):
    m = re.search(r"@([\w.-]+)", sender or "")
    return m.group(1).lower() if m else ""


def audit(con):
    """What BotTrack learned that's wrong, out of date or contradicted. Each finding: {"table", "id", "why",
    "what"} (what: the email's sender and subject, for the page). Nothing is changed here."""
    from .extract import cancel_signal, food_kind, resale_hits
    from .mail import bottrack_own
    from .rulefields import ITEM_CANCEL
    from . import resale
    words = resale.words(con)
    found, seen = [], set()

    def add(table, rid, why, row):
        if (table, rid) in seen:
            return
        seen.add((table, rid))
        found.append({"table": table, "id": rid, "why": why,
                      "what": f"{(row.get('sender') or '').split('<')[0].strip() or _domain(row.get('sender'))}: "
                              f"{(row.get('subject') or '')[:80]}"})

    examples = [dict(r) for r in con.execute(
        "SELECT * FROM training_examples WHERE corrected IS NOT NULL ORDER BY created_at DESC, id DESC")]
    newest, repeats = {}, {}
    for ex in examples:
        answer = _answer(ex["corrected"])
        email = _email_of(ex)
        text = f"{email.subject}\n{email.body[:1500]}"
        if len((ex.get("prompt") or "").strip()) < 40:
            add("training_examples", ex["id"], "no email text to learn from", ex)
            continue
        if bottrack_own(email.subject):
            add("training_examples", ex["id"], "made from one of BotTrack's own emails", ex)
            continue
        if answer.get("shipping_status") == "cancelled" and ITEM_CANCEL.search(text) and cancel_signal(email) is None:
            add("training_examples", ex["id"], "teaches an item-only cancel as a cancelled order "
                                               "(your rule: the order stays an order)", ex)
            continue
        if answer.get("kind") == "order" and food_kind(email) and not resale_hits(email, words):
            add("training_examples", ex["id"], f"teaches a {food_kind(email)} order as an order "
                                               "(your rule: food and groceries stay out)", ex)
            continue
        mid = ex.get("message_id")
        if mid:
            if mid in newest:
                if _signature(newest[mid]) != _signature(answer):
                    add("training_examples", ex["id"], "you corrected this email again later; the newer answer wins", ex)
                else:
                    add("training_examples", ex["id"], "the same correction twice", ex)
                continue
            newest[mid] = answer
        key = (_domain(ex.get("sender")), (ex.get("subject") or "").strip().lower(), json.dumps(answer, sort_keys=True))
        if key in repeats:
            add("training_examples", ex["id"], "the same correction twice", ex)
            continue
        repeats[key] = ex["id"]

    for r in con.execute("SELECT * FROM inbox_labels"):
        r = dict(r)
        st = (r.get("state") or "").lower()
        if st.startswith("failed") or st.startswith("not found"):
            add("inbox_labels", r["message_id"], "this label never applied (" + st[:40] + ")", r)

    # Other users' shared lessons that disagree with what you taught for the same store.
    if _has(con, "shared_lessons"):
        own = {}
        for ex in examples:
            if ("training_examples", ex["id"]) in seen:
                continue
            own.setdefault(_domain(ex.get("sender")), []).append(
                ((ex.get("subject") or "").lower(), _answer(ex["corrected"]).get("kind")))
        for r in con.execute("SELECT id, sender_domain, lesson FROM shared_lessons"):
            lesson = _answer(r["lesson"])
            kind, cues = (lesson.get("answer") or {}).get("kind"), lesson.get("cues") or []
            mine = own.get((r["sender_domain"] or "").lower(), [])
            if kind and any(k and k != kind and all(c.lower() in subject for c in cues) for subject, k in mine):
                add("shared_lessons", r["id"], "another user's lesson that contradicts your own correction for this store",
                    {"sender": "@" + (r["sender_domain"] or ""), "subject": " / ".join(cues)})
    return found


def prune(con, findings):
    """Drop what audit() found. Returns how many went."""
    n = 0
    for f in findings:
        if f["table"] == "training_examples":
            n += con.execute("DELETE FROM training_examples WHERE id = ?", (f["id"],)).rowcount
        elif f["table"] == "inbox_labels":
            n += con.execute("DELETE FROM inbox_labels WHERE message_id = ?", (f["id"],)).rowcount
        elif f["table"] == "shared_lessons":
            n += con.execute("DELETE FROM shared_lessons WHERE id = ?", (f["id"],)).rowcount
    return n


# ---------------------------------------------------------------- carrying hand fixes over

def _carry_rows(con, order_ids, expense_ids):
    """(message_id, group, kind, fix) for every hand fix on the orders and expenses about to be cleared."""
    out = []
    if order_ids:
        cols = _cols(con, "tracked_orders")
        kept = {r[0] for r in con.execute("SELECT order_id FROM kept_orders")} if _has(con, "kept_orders") else set()
        marks = {r[0]: r[1] for r in con.execute(
            "SELECT item_id, verdict FROM review_marks WHERE kind = 'order'")} if _has(con, "review_marks") else {}
        bank = {}
        if _has(con, "bank_transactions"):
            for r in con.execute("SELECT id, match_id FROM bank_transactions WHERE match_kind = 'order'"
                                 " AND match_how = 'manual'"):
                bank.setdefault(r[1], []).append(r[0])
        wins = {}
        if _has(con, "raffle_wins") and "order_by_hand" in _cols(con, "raffle_wins"):
            for r in con.execute("SELECT id, order_id FROM raffle_wins WHERE order_by_hand = 1 AND order_id IS NOT NULL"):
                wins.setdefault(r[1], []).append(r[0])
        sale_links = {}
        if _has(con, "sales"):
            for r in con.execute("SELECT id, order_id FROM sales WHERE link_manual = 1 AND order_id IS NOT NULL"):
                sale_links.setdefault(r[1], []).append(r[0])
        for r in con.execute(f"SELECT * FROM tracked_orders WHERE id IN ({_ids(order_ids)})"):
            r = dict(r)
            fix = {}
            if r.get("status_manual"):
                fix["status"] = r["shipping_status"]
            if r.get("total_manual"):
                fix["total"] = r["total"]
            if "for_other_manual" in cols and r.get("for_other_manual"):
                fix["for_other"] = r.get("for_other") or ""
            if r.get("address_ok"):
                fix["address_ok"] = 1
            if r["id"] in kept:
                fix["kept"] = 1
            if r["id"] in marks:
                fix["review"] = marks[r["id"]]
            if bank.get(r["id"]):
                fix["bank"] = bank[r["id"]]
            if wins.get(r["id"]):
                fix["raffle_wins"] = wins[r["id"]]
            if sale_links.get(r["id"]):
                fix["sales"] = sale_links[r["id"]]
            if fix:
                grp = uuid.uuid4().hex
                for mid in json.loads(r["message_ids"] or "[]"):
                    out.append((mid, grp, "order", fix))
    if expense_ids:
        marks = {r[0]: r[1] for r in con.execute(
            "SELECT item_id, verdict FROM review_marks WHERE kind = 'expense'")} if _has(con, "review_marks") else {}
        bank = {}
        if _has(con, "bank_transactions"):
            for r in con.execute("SELECT id, match_id FROM bank_transactions WHERE match_kind = 'expense'"
                                 " AND match_how = 'manual'"):
                bank.setdefault(r[1], []).append(r[0])
        for r in con.execute(f"SELECT * FROM expenses WHERE id IN ({_ids(expense_ids)})"):
            r = dict(r)
            fix = {}
            if r.get("amount_manual"):
                fix["amount"] = r["amount"]
            if r.get("reviewed"):  # gone through on Expenses > Review: what it is was checked by you
                fix.update(reviewed=1, vendor=r["vendor"], category=r["category"])
            if r["id"] in marks:
                fix["review"] = marks[r["id"]]
            if bank.get(r["id"]):
                fix["bank"] = bank[r["id"]]
            if fix:
                out.append((r["message_id"], uuid.uuid4().hex, "expense", fix))
    return out


def apply_for(con, message_id):
    """Put back the hand fixes kept for this email on the order or expense it was just saved as."""
    try:
        rows = con.execute("SELECT grp, kind, fix FROM fresh_carry WHERE message_id = ?", (message_id,)).fetchall()
    except Exception:  # no table yet: nothing was ever carried
        return 0
    done = 0
    for grp, kind, fix in rows:
        fix = _answer(fix)
        if kind == "order":
            row = con.execute("SELECT id FROM tracked_orders WHERE message_ids LIKE ?",
                              ("%" + json.dumps(message_id) + "%",)).fetchone()
            if not row:
                continue
            _fix_order(con, row[0], fix)
        else:
            row = con.execute("SELECT id FROM expenses WHERE message_id = ?", (message_id,)).fetchone()
            if not row:
                continue
            _fix_expense(con, row[0], fix)
        con.execute("DELETE FROM fresh_carry WHERE grp = ?", (grp,))
        done += 1
    return done


def _fix_order(con, oid, fix):
    if fix.get("status"):
        con.execute("UPDATE tracked_orders SET shipping_status = ?, status_manual = 1 WHERE id = ?", (fix["status"], oid))
    if fix.get("total") is not None:
        con.execute("UPDATE tracked_orders SET total = ?, total_manual = 1 WHERE id = ?", (fix["total"], oid))
    if "for_other" in fix:
        con.execute("UPDATE tracked_orders SET for_other = ?, for_other_manual = 1 WHERE id = ?", (fix["for_other"], oid))
    if fix.get("address_ok"):
        con.execute("UPDATE tracked_orders SET address_ok = 1 WHERE id = ?", (oid,))
    if fix.get("kept") and _has(con, "kept_orders"):
        con.execute("INSERT OR IGNORE INTO kept_orders (order_id) VALUES (?)", (oid,))
    if fix.get("review") and _has(con, "review_marks"):
        con.execute("INSERT OR REPLACE INTO review_marks (kind, item_id, verdict, at) VALUES ('order', ?, ?, ?)",
                    (oid, fix["review"], _now()))
    for tx in fix.get("bank") or []:
        con.execute("UPDATE bank_transactions SET match_kind = 'order', match_id = ?, match_how = 'manual' WHERE id = ?",
                    (oid, tx))
    for w in fix.get("raffle_wins") or []:
        con.execute("UPDATE raffle_wins SET order_id = ?, order_by_hand = 1 WHERE id = ?", (oid, w))
    for s in fix.get("sales") or []:
        con.execute("UPDATE sales SET order_id = ?, link_manual = 1 WHERE id = ?", (oid, s))


def _fix_expense(con, eid, fix):
    if fix.get("amount") is not None:
        con.execute("UPDATE expenses SET amount = ?, amount_manual = 1 WHERE id = ?", (fix["amount"], eid))
    if fix.get("reviewed"):
        con.execute("UPDATE expenses SET reviewed = 1, vendor = ?, category = ? WHERE id = ?",
                    (fix.get("vendor"), fix.get("category"), eid))
    if fix.get("review") and _has(con, "review_marks"):
        con.execute("INSERT OR REPLACE INTO review_marks (kind, item_id, verdict, at) VALUES ('expense', ?, ?, ?)",
                    (eid, fix["review"], _now()))
    for tx in fix.get("bank") or []:
        con.execute("UPDATE bank_transactions SET match_kind = 'expense', match_id = ?, match_how = 'manual' WHERE id = ?",
                    (eid, tx))


def quiet(con):
    """Senders that only sent ads before the last fresh start, so their ads keep skipping the model."""
    try:
        rows = [r[0] for r in con.execute("SELECT sender FROM fresh_quiet")]
    except Exception:
        return set()
    try:  # an ad seen through many forwarding addresses is kept as a JSON list (sync.ad_key)
        return {tuple(json.loads(r)) if r.startswith("[") else r for r in rows}
    except Exception:
        return set()


# ---------------------------------------------------------------- clearing

def let_go(con, orders=(), expenses=(), sale_rows=()):
    """Before orders, expenses or sales are deleted: everything pointing at them lets go, because their ids get
    used again by new rows. Charges go back to unmatched, raffle wins and sales to unlinked."""
    o, e, s = _ids(orders), _ids(expenses), _ids(sale_rows)
    # Rows that point at what's being cleared: ids are used again, so every link is let go.
    con.execute(f"UPDATE labels SET order_id = NULL WHERE order_id IN ({o})")
    con.execute(f"UPDATE training_examples SET order_id = NULL WHERE order_id IN ({o})")
    if _has(con, "tracking_events"):
        con.execute(f"DELETE FROM tracking_events WHERE order_id IN ({o})")
    if _has(con, "kept_orders"):
        con.execute(f"DELETE FROM kept_orders WHERE order_id IN ({o})")
    if _has(con, "review_marks"):
        con.execute(f"DELETE FROM review_marks WHERE (kind = 'order' AND item_id IN ({o}))"
                    f" OR (kind = 'expense' AND item_id IN ({e}))")
    if _has(con, "price_fixes"):
        con.execute(f"DELETE FROM price_fixes WHERE (kind = 'order' AND row_id IN ({o}))"
                    f" OR (kind = 'expense' AND row_id IN ({e}))")
    if _has(con, "ledger_rejects"):
        con.execute(f"DELETE FROM ledger_rejects WHERE (kind = 'order' AND target_id IN ({o}))"
                    f" OR (kind IN ('expense', 'expense_refund') AND target_id IN ({e}))"
                    f" OR (kind = 'sale' AND target_id IN ({s}))")
    if _has(con, "bank_transactions"):
        con.execute("UPDATE bank_transactions SET match_kind = NULL, match_id = NULL,"
                    " match_how = CASE WHEN match_how = 'ignored' THEN 'ignored' ELSE NULL END"
                    f" WHERE (match_kind = 'order' AND match_id IN ({o}))"
                    f" OR (match_kind IN ('expense', 'expense_refund') AND match_id IN ({e}))"
                    f" OR (match_kind = 'sale' AND match_id IN ({s}))")
    if _has(con, "sales"):
        con.execute(f"UPDATE sales SET order_id = NULL, link_manual = 0 WHERE order_id IN ({o})")
    for table in ("raffle_wins", "other_wins"):
        if _has(con, table):
            extra = ", order_by_hand = 0, link_checked = 0" if "order_by_hand" in _cols(con, table) else ""
            con.execute(f"UPDATE {table} SET order_id = NULL, order_status = ''{extra} WHERE order_id IN ({o})")


def clear(con, forget_training=False):
    """Clear everything read from email (see the module notes) and return a summary. forget_training: also
    forget corrections, inbox labels and imported shared lessons, and carry no hand fixes over."""
    from . import bank, resale, review, sales
    from .orderstore import Store
    from .sync import quiet_senders
    store = Store(con)
    ensure(con)
    resale.ensure(con)
    review.ensure(con)
    sales.ensure(con)
    bank.ensure(con)
    read = read_ids(con)
    orders = email_orders(con, read)
    expenses = email_rows(con, "expenses", read)
    sale_rows = email_rows(con, "sales", read)
    summary = {"orders": len(orders), "expenses": len(expenses), "sales": len(sale_rows), "emails": len(read)}

    # Read everything first: some of these set up their tables and commit, which would end the transaction.
    findings = [] if forget_training else audit(con)
    carried = [] if forget_training else _carry_rows(con, orders, expenses)
    quiet_now = quiet_senders(store.db)
    con.execute("BEGIN IMMEDIATE")
    try:
        if forget_training:
            summary["forgot"] = (con.execute("DELETE FROM training_examples").rowcount
                                 + con.execute("DELETE FROM labels").rowcount
                                 + con.execute("DELETE FROM inbox_labels").rowcount)
            if _has(con, "shared_lessons"):
                con.execute("DELETE FROM shared_lessons")
            con.execute("DELETE FROM fresh_carry")
            summary["pruned"] = 0
        else:
            summary["pruned"] = prune(con, findings)
            con.executemany("INSERT OR REPLACE INTO fresh_carry (message_id, grp, kind, fix, at) VALUES (?,?,?,?,?)",
                            [(m, g, k, json.dumps(f), _now()) for m, g, k, f in carried])
            summary["carried"] = len({g for _, g, _, _ in carried})
        con.executemany("INSERT OR IGNORE INTO fresh_quiet (sender) VALUES (?)",
                        [(q if isinstance(q, str) else json.dumps(q),) for q in quiet_now])

        let_go(con, orders, expenses, sale_rows)
        con.execute("DELETE FROM ad_orders")
        con.execute("DELETE FROM ad_checked")
        o, e, s = _ids(orders), _ids(expenses), _ids(sale_rows)
        con.execute(f"DELETE FROM tracked_orders WHERE id IN ({o})")
        con.execute(f"DELETE FROM expenses WHERE id IN ({e})")
        con.execute(f"DELETE FROM sales WHERE id IN ({s})")
        con.execute("DELETE FROM emails")
        con.execute("UPDATE mail_accounts SET last_synced_at = NULL, backfilled_at = NULL")
        for table in ("undo_log", "undo_steps"):  # Undo would bring back rows by ids that now mean something else
            if _has(con, table):
                con.execute(f"DELETE FROM {table}")
        con.execute("INSERT INTO fresh_runs (at, summary) VALUES (?, ?)", (_now(), json.dumps(summary)))
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    logger.info("started fresh: %s", summary)
    return summary


def describe(summary):
    s = summary
    text = (f"Cleared {s['orders']} orders, {s['expenses']} expenses and {s['sales']} sales read from "
            f"{s['emails']} emails.")
    if s.get("forgot") is not None:
        text += " Your corrections and training were forgotten too."
    else:
        text += (f" Kept {s.get('carried', 0)} hand fixes to put back as their emails are read again, and dropped "
                 f"{s.get('pruned', 0)} outdated or conflicting lessons.")
    return text


def last_run(con):
    ensure(con)
    row = con.execute("SELECT at, summary FROM fresh_runs ORDER BY id DESC LIMIT 1").fetchone()
    return {"at": row[0], **_answer(row[1])} if row else None


# ---------------------------------------------------------------- page

def _db_path():
    return current_app.config.get("DB_PATH") or db.DB_PATH


def run(app, db_path, password, forget_training=False, whole=False):
    """Back up, stop the sync, clear, and start reading again. Runs in the background."""
    from . import backup
    try:
        state.update(step="Stopping the sync...", error="")
        if getattr(app, "stop_sync", None):
            app.stop_sync(wait=60)
        lock = getattr(app, "mail_lock", None)
        if lock:
            lock.acquire()
        try:
            state["step"] = "Saving a backup first..."
            path = save_backup(password, db_path)
            state["step"] = "Clearing what was read from email..."
            summary = clear(db.connect(db_path), forget_training=forget_training)
        finally:
            if lock:
                lock.release()
        state["last"] = describe(summary) + f' The backup from before is "{path.name}" in your backups folder.'
        state["step"] = "Reading your email again..."
        if getattr(app, "start_sync", None):
            with app.app_context():
                app.start_sync(whole)
    except Exception as e:
        logger.exception("start fresh failed")
        state["error"] = f"Nothing was cleared: {e}" if "Clearing" not in state["step"] else f"Start fresh failed: {e}"
    finally:
        state.update(running=False, step="")


def save_backup(password, db_path):
    """A locked backup named so the daily ones never rotate it away."""
    from . import backup
    where = backup.folder()
    where.mkdir(parents=True, exist_ok=True)
    path = where / f"BotTrack before fresh start {datetime.now():%Y-%m-%d %H%M}.btbackup"
    tmp = path.with_suffix(".part")
    tmp.write_bytes(backup.lock(backup.make(db_path), password))
    tmp.replace(path)
    logger.info("backup before starting fresh: %s", path)
    return path


@bp.get("/fresh")
def page():
    from . import backup
    if not backup._local():
        return redirect("/")
    import os
    con = ensure(db.connect(_db_path()))
    return render_template("fresh.html", plan=plan(con), state=state, last=last_run(con),
                           has_password=bool(os.environ.get("BACKUP_PASSWORD")), min_password=backup.MIN_PASSWORD,
                           where=str(backup.folder()))


@bp.get("/fresh/state")
def status():
    return jsonify(state)


@bp.post("/fresh/tidy")
def tidy():
    """Only drop the outdated or conflicting lessons; nothing else changes."""
    from . import backup
    if not backup._local():
        return redirect("/")
    con = ensure(db.connect(_db_path()))
    n = prune(con, audit(con))
    flash(f"Dropped {n} outdated or conflicting lesson{'s' if n != 1 else ''}." if n else "Nothing to tidy.")
    return redirect(url_for("fresh.page"))


@bp.post("/fresh/start")
def start():
    import os
    from . import backup
    if not backup._local():
        return redirect("/")
    if request.form.get("confirm", "").strip().lower() != "start fresh":
        flash('Type "start fresh" to confirm.')
        return redirect(url_for("fresh.page"))
    password = os.environ.get("BACKUP_PASSWORD") or request.form.get("password", "")
    if len(password) < backup.MIN_PASSWORD:
        flash(f"Type a password for the backup, at least {backup.MIN_PASSWORD} characters.")
        return redirect(url_for("fresh.page"))
    with _lock:
        if state["running"]:
            flash("Starting fresh is already running.")
            return redirect(url_for("fresh.page"))
        state.update(running=True, step="Starting...", last="", error="")
    app = current_app._get_current_object()
    threading.Thread(target=run, args=(app, _db_path(), password, request.form.get("forget") == "1",
                                       request.form.get("whole") == "1"), daemon=True).start()
    return redirect(url_for("fresh.page"))
