"""The Bank page: statement file imports, Plaid linking, and matching charges to orders and receipts."""
import logging
import os
import threading

from datetime import date

from flask import Blueprint, Response, flash, jsonify, redirect, render_template, request, url_for

from . import download_type
from . import bank, books, db, financials, plaid
from .extract import EXPENSE_CATEGORIES

logger = logging.getLogger("jigstream.bankpages")
pages = Blueprint("bank", __name__)
SHOW = ["all", "unmatched", "matched", "split", "ignored", "refunds"]
SHOW_LABELS = {"all": "All", "unmatched": "To sort", "matched": "Matched", "split": "Split",
               "ignored": "Not business", "refunds": "Money back"}


def register(app, db_path=None):
    def con():
        return bank.ensure(plaid.ensure(db.connect(db_path)))

    app.config["BANK_DB"] = con
    app.register_blueprint(pages)

    @app.context_processor
    def bank_helpers():
        def bank_paid(kind):
            """{id: charge} for the orders or receipts a card charge was matched to."""
            return {r["match_id"]: r for r in con().execute(
                "SELECT t.match_id, t.date, t.amount, a.name AS account_name FROM bank_transactions t"
                " LEFT JOIN bank_accounts a ON a.id = t.account_id WHERE t.match_kind = ?", (kind,))}
        def fin_unsorted():
            """Charges nothing explains yet: the number on the Financials > Charges tab."""
            try:
                return bank.stats(con())["unmatched"]
            except Exception:
                return 0
        return {"bank_paid": bank_paid, "fin_unsorted": fin_unsorted}

    # The Mac app and run.py call start_sync every few hours; linked banks sync on the same beat.
    email_sync = app.start_sync

    def start_sync(full=False):
        started = email_sync(full)
        try:
            c = con()
            if plaid.due(c, float(os.environ.get("PLAID_SYNC_HOURS", 6))):
                threading.Thread(target=plaid.run, args=(c,), daemon=True).start()
        except Exception:
            logger.exception("scheduled bank sync failed to start")
        return started

    app.start_sync = start_sync

    def sync_banks_now():  # Sync everything: linked banks now, not only when they're due
        c = con()
        if plaid.state["running"] or not plaid.keys(c) or not plaid.items(c):
            return False
        threading.Thread(target=plaid.run, args=(c,), daemon=True).start()
        return True

    app.config.setdefault("SYNC_ALL", []).append(("linked banks", sync_banks_now))


def _con():
    from flask import current_app
    return current_app.config["BANK_DB"]()


def _back():
    return redirect(request.form.get("back") or request.referrer or url_for("bank.bank_page"))


@pages.get("/bank")
def bank_page():
    c = _con()
    show = request.args.get("show", "all")
    show = show if show in SHOW or show in ("orders", "receipts") else "all"  # the last two from the cards
    account = request.args.get("account", type=int)
    rows = bank.transactions(c, show, account)
    parts = financials.parts_for(c, [t["id"] for t in rows if t["match_kind"] == "split"])
    learned = financials.lessons(c)
    return render_template("bank.html", rows=rows, parts=parts, stats=bank.stats(c), show=show, tab="charges",
                           shows=SHOW, show_labels=SHOW_LABELS, account=account, removed=financials.removed(c),
                           learned=learned, hints=financials.suggestions(c, rows) if learned else {}, accounts=bank.accounts(c), plaid=plaid.settings(c),
                           items=plaid.items(c), plaid_state=plaid.state, categories=EXPENSE_CATEGORIES, book_labels=books.GUESS_LABELS)


@pages.get("/bank/export.csv")
def bank_export():
    """Download the transactions on the Bank page as a CSV: the tab, account and search you have open."""
    c = _con()
    show = request.args.get("show", "all")
    show = show if show in SHOW or show in ("orders", "receipts") else "all"
    account = request.args.get("account", type=int)
    text = bank.export_csv(c, show, account, request.args.get("q", ""))
    name = "bank-and-card-transactions"
    if account:
        acct = c.execute("SELECT name FROM bank_accounts WHERE id = ?", (account,)).fetchone()
        if acct and acct["name"]:
            name += "-" + "".join(ch if ch.isalnum() else "-" for ch in acct["name"].lower()).strip("-")[:40]
    if show != "all":
        name += "-" + show
    logger.info("bank transactions exported to CSV (%s, %s rows)", show, text.count("\n") - 1)
    return Response("\ufeff" + text, mimetype=download_type("text/csv"), headers={  # the BOM makes Excel read it as UTF-8
        "Content-Disposition": f'attachment; filename="{name}-{date.today().isoformat()}.csv"'})


@pages.post("/bank/import")
def bank_import():
    c = _con()
    files = [f for f in request.files.getlist("files") if f.filename]
    if not files:
        flash("Choose one or more statement files (CSV, OFX or QFX) first.")
        return redirect(url_for("bank.bank_page"))
    notes = []
    for f in files:
        try:
            name, added, skipped, matched = bank.import_file(
                c, f.filename, f.read(), request.form.get("account", ""), request.form.get("charges", "auto"))
            notes.append(f"{f.filename}: {added} new into {name}" + (f", {skipped} already there" if skipped else "")
                         + f", {matched} matched")
        except bank.ImportProblem as e:
            notes.append(f"{f.filename}: {e}")
            logger.warning("statement import of %s failed: %s", f.filename, e)
        except Exception as e:
            logger.exception("statement import of %s failed", f.filename)
            notes.append(f"{f.filename}: couldn't read it ({e.__class__.__name__}; see Logs)")
    flash(". ".join(notes) + ".")
    return redirect(url_for("bank.bank_page"))


@pages.post("/bank/rematch")
def bank_rematch():
    n = bank.auto_match(_con())
    flash(f"Matched {n} more charge(s)." if n else "No new matches. Unmatched charges may not have an email "
          "receipt yet; sync your inboxes or match them by hand.")
    return _back()


@pages.get("/bank/<int:tx_id>/candidates")
def bank_candidates(tx_id):
    c = _con()
    tx = c.execute("SELECT * FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    if not tx:
        return jsonify({"error": "not found"}), 404
    q = request.args.get("q", "").strip()
    if q:
        found = bank.search_targets(c, q)
    else:
        found = [{"kind": k, "id": r["id"], "name": r.get("retailer") or r.get("vendor"),
                  "ref": r.get("order_number") or r.get("description"), "day": r["day"], "amount": r["amount"],
                  "named": named} for k, r, named, _ in bank.candidates(c, tx, include_claimed=True)]
    return jsonify({"description": tx["description"], "amount": tx["amount"], "date": tx["date"], "options": found,
                    "match_kind": tx["match_kind"], "match_id": tx["match_id"], "match_how": tx["match_how"],
                    "parts": financials.parts(c, tx_id), "nearby": financials.nearby(c, tx_id)})


@pages.post("/bank/<int:tx_id>/split")
def bank_split(tx_id):
    """Split one charge into parts: business expenses, products for resale and money that wasn't business."""
    c = _con()
    body = request.get_json(silent=True) or {}
    try:
        saved = financials.split(c, tx_id, body.get("parts") or [])
    except financials.SplitProblem as e:
        return jsonify({"error": str(e)}), 400
    financials.learn(c, tx_id, "split", financials._split_detail(saved))
    bank.auto_match(c)
    flash(f"Split into {len(saved)} parts.")
    return jsonify({"ok": True, "parts": len(saved)})


@pages.post("/bank/<int:tx_id>/unsplit")
def bank_unsplit(tx_id):
    c = _con()
    if financials.unsplit(c, tx_id):
        bank.auto_match(c)
        flash("Back to one charge.")
    return _back()


@pages.post("/bank/<int:tx_id>/remove")
def bank_remove(tx_id):
    """Remove a charge entirely: gone from every list and total, and skipped if the same statement or bank sync
    sends it again."""
    t = financials.remove_charge(_con(), tx_id)
    if t:
        flash(f"Removed {t['description']} for good.")
    return _back()


@pages.post("/bank/bulk")
def bank_bulk():
    """The ticked charges: mark them not business, put them back to automatic matching, or remove them for good."""
    c = _con()
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
    action = request.form.get("action")
    for tx_id in ids:
        if action == "ignore":
            bank.set_match(c, tx_id, None, how="ignored")
            financials.learn(c, tx_id, "ignored")
        elif action == "auto":
            financials.unsplit(c, tx_id, commit=False)
            c.execute("UPDATE bank_transactions SET match_kind = NULL, match_id = NULL, match_how = NULL WHERE id = ?",
                      (tx_id,))
        elif action == "remove":
            financials.remove_charge(c, tx_id)
    c.commit()
    if action == "auto":
        bank.auto_match(c)
    if ids and action in ("ignore", "auto", "remove"):
        flash(f"{len(ids)} charge(s): " + {"ignore": "marked not business.", "auto": "matching automatically again.",
                                           "remove": "removed for good."}[action])
        logger.info("bank bulk %s on %s charge(s)", action, len(ids))
    return _back()


@pages.post("/bank/<int:tx_id>/like-before")
def bank_like_before(tx_id):
    """Sort this charge the way you sorted its store last time."""
    c = _con()
    try:
        lesson = financials.apply_lesson(c, tx_id)
    except financials.SplitProblem as e:
        flash(str(e))
        return _back()
    if lesson:
        flash(f"Sorted like before: {lesson['label']}.")
    return _back()


@pages.post("/bank/like-before/all")
def bank_like_before_all():
    """Every charge waiting to be sorted whose store you sorted before, sorted the same way."""
    c = _con()
    rows = bank.transactions(c, "unmatched", limit=None)
    done = 0
    for tx_id in financials.suggestions(c, rows):
        try:
            done += bool(financials.apply_lesson(c, tx_id))
        except financials.SplitProblem:
            continue
    bank.auto_match(c)
    flash(f"Sorted {done} charge(s) the way you did before." if done else "Nothing to sort like before.")
    logger.info("bank: %s charge(s) sorted like before", done)
    return _back()


@pages.post("/financials/learned/forget")
def learned_forget():
    financials.forget(_con(), request.form.get("store", ""))
    flash("Forgotten. Charges from that store won't get a suggestion until you sort one again.")
    return _back()


@pages.post("/financials/removed/back")
def removed_back():
    """Undo a "Remove entirely": the next sync, import or fresh start may bring it in again."""
    kind, key = request.form.get("kind", ""), request.form.get("key", "")
    if kind in ("expense", "charge") and key:
        financials.bring_back(_con(), kind, key)
        flash("It can come back with the next sync or import." if kind == "expense"
              else "It comes back the next time that statement is imported or the bank syncs.")
    return _back()


@pages.post("/bank/<int:tx_id>/match")
def bank_match(tx_id):
    c = _con()
    action = request.form.get("action")
    if action == "match":
        kind, _, target = request.form.get("target", "").partition(":")
        if kind in ("order", "expense") and target.isdigit():
            bank.set_match(c, tx_id, kind, int(target))
            financials.learn(c, tx_id, "match")  # matched: nothing to suggest for this store next time
            logger.info("bank charge %s matched to %s %s by hand", tx_id, kind, target)
    elif action == "unmatch":
        bank.set_match(c, tx_id, None)
    elif action == "ignore":
        bank.set_match(c, tx_id, None, how="ignored")
        financials.learn(c, tx_id, "ignored")
    elif action == "auto":
        bank.reset_match(c, tx_id)
    elif action == "expense":
        category = request.form.get("category")
        category = category if category in EXPENSE_CATEGORIES else "other"
        vendor = request.form.get("vendor", "").strip()
        bank.add_as_expense(c, tx_id, vendor, category)
        financials.learn(c, tx_id, "expense", {"vendor": vendor, "category": category})
        flash("Added to your botting expenses.")
    return _back()


@pages.post("/bank/accounts/<int:account_id>/botting")
def bank_account_botting(account_id):
    c = _con()
    c.execute("UPDATE bank_accounts SET all_botting = CASE WHEN all_botting = 1 THEN NULL ELSE 1 END WHERE id = ?",
              (account_id,))
    c.commit()
    on = c.execute("SELECT all_botting, name FROM bank_accounts WHERE id = ?", (account_id,)).fetchone()
    if on:
        flash(f"{on['name']}: " + ("every charge counts as botting spend." if on["all_botting"] else "back to receipts only."))
    return _back()


@pages.post("/bank/accounts/<int:account_id>/delete")
def bank_account_delete(account_id):
    c = _con()
    row = c.execute("SELECT name, source FROM bank_accounts WHERE id = ?", (account_id,)).fetchone()
    if row and row["source"] == "plaid":
        flash("That account syncs through Plaid. Unlink the bank instead.")
    elif row:
        bank.delete_account(c, account_id)
        logger.info("bank account %s removed with its transactions", account_id)
        flash(f"Removed {row['name']} and its transactions.")
    return redirect(url_for("bank.bank_page"))


# ---------- Plaid ----------

@pages.get("/bank/plaid")
def plaid_page():
    c = _con()
    return render_template("plaid.html", plaid=plaid.settings(c), items=plaid.items(c), plaid_state=plaid.state)


@pages.get("/bank/plaid/status")
def plaid_status():
    """Lets the BotTrack window notice a bank linked or reconnected in your web browser."""
    linked = plaid.items(_con())
    changed = "|".join(f"{i['item_id']}:{i['last_synced_at'] or ''}:{i['error'] or ''}" for i in linked)
    return jsonify({"changed": changed, "running": plaid.state["running"]})


@pages.post("/bank/plaid/keys")
def plaid_keys():
    c = _con()
    if request.form.get("action") == "remove":
        plaid.remove_keys(c)
        logger.info("Plaid keys removed")
        flash("Plaid keys removed. Transactions already synced stay here.")
        return redirect(url_for("bank.plaid_page"))
    client_id, secret = request.form.get("client_id", "").strip(), request.form.get("secret", "").strip()
    env = request.form.get("env", "sandbox")
    if not client_id or not secret:
        flash("Paste both the client_id and the secret.")
        return redirect(url_for("bank.plaid_page"))
    try:
        plaid.check_keys(client_id, secret, env if env in plaid.HOSTS else "sandbox")
    except plaid.PlaidError as e:
        logger.warning("Plaid rejected the keys: %s", e)
        flash(f"Plaid didn't accept those keys: {e}")
        return redirect(url_for("bank.plaid_page"))
    plaid.save_keys(c, client_id, secret, env)
    logger.info("Plaid keys saved (%s)", env)
    flash("Plaid keys work. Now press Link a bank.")
    return redirect(url_for("bank.plaid_page"))


@pages.post("/bank/plaid/link-token")
def plaid_link_token():
    try:
        return jsonify({"link_token": plaid.link_token(_con(), request.form.get("item") or None)})
    except plaid.PlaidError as e:
        logger.warning("Plaid link token failed: %s", e)
        return jsonify({"error": str(e)}), 400


@pages.post("/bank/plaid/exchange")
def plaid_exchange():
    data = request.get_json(silent=True) or {}
    c = _con()
    try:
        plaid.exchange(c, data.get("public_token", ""), (data.get("institution") or "").strip()[:80])
    except plaid.PlaidError as e:
        logger.warning("Plaid link failed: %s", e)
        return jsonify({"error": str(e)}), 400
    threading.Thread(target=plaid.run, args=(_con(),), daemon=True).start()  # the first pull can take a while
    return jsonify({"ok": True})


@pages.post("/bank/plaid/sync")
def plaid_sync():
    c = _con()
    if not plaid.items(c):
        flash("Link a bank first.")
    elif plaid.run(c) is None:
        flash("A bank sync is already running.")
    else:
        flash(plaid.state["last"])
    return _back()


@pages.post("/bank/plaid/items/<item_id>/remove")
def plaid_remove(item_id):
    plaid.remove_item(_con(), item_id, keep_transactions=request.form.get("transactions") != "delete")
    flash("Bank unlinked.")
    return redirect(url_for("bank.plaid_page"))
