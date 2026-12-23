"""The Books page: owner money in and out, what you still hold (orders, at cost), and deposits that need a decision."""
from datetime import date

from flask import Blueprint, current_app, flash, redirect, render_template, request

from . import bank, books, db, sales

pages = Blueprint("books", __name__)


def _con():
    c = db.connect(current_app.config["DB_PATH"])
    bank.ensure(c)
    return books.setup(sales.ensure(c))


def _amount(name):
    raw = (request.form.get(name) or "").replace("$", "").replace(",", "").strip()
    try:
        return float(raw)
    except ValueError:
        return None


def deposits_to_review(c, limit=60):
    """Deposits on your statements that nothing has explained yet, each with what it most likely is."""
    out = []
    for t in c.execute("SELECT * FROM bank_transactions WHERE amount < 0 AND match_kind IS NULL"
                       " AND COALESCE(match_how, '') != 'ignored' ORDER BY date DESC LIMIT ?", (limit,)):
        out.append(dict(t, amount_in=round(-t["amount"], 2), guess=t["book_guess"] or books.classify_deposit(t["description"], -t["amount"])))
    return out


def cash_gaps(c):
    """Cash deposits no in-person sale explains (see books.unexplained_cash)."""
    dep = [(t["date"][:10], round(-t["amount"], 2)) for t in c.execute(
        "SELECT * FROM bank_transactions WHERE amount < 0 AND date IS NOT NULL")
        if books.classify_deposit(t["description"], -t["amount"]) == "cash_sale_candidate"]
    sold = [(s["date"][:10], sales.money_in(dict(s))) for s in c.execute(
        "SELECT * FROM sales WHERE source = 'in_person' AND date IS NOT NULL")]
    return books.unexplained_cash(dep, sold, tolerance=40)


@pages.get("/books")
def books_page():
    c = _con()
    return render_template("books.html", tab="books", eq=books.equity_totals(c), lots=books.inventory(c),
                           entries=[dict(r) for r in c.execute("SELECT * FROM book_equity ORDER BY date DESC, id DESC LIMIT 100")],
                           deposits=deposits_to_review(c), gaps=cash_gaps(c), today=date.today().isoformat(), kinds=books.KINDS)


@pages.post("/books/equity")
def add_equity():
    amount = _amount("amount")
    kind = request.form.get("kind")
    if amount is None or kind not in books.KINDS:
        flash("Enter an amount and what kind of entry it is.")
        return redirect("/books")
    books.add_equity(_con(), request.form.get("date") or date.today().isoformat(), kind, amount,
                     note=(request.form.get("note") or "").strip())
    flash("Saved.")
    return redirect("/books")


@pages.post("/books/lot")
def add_lot():
    qty, cost = request.form.get("qty", type=int), _amount("unit_cost")
    item = (request.form.get("item") or "").strip()
    if not item or not qty or cost is None:
        flash("Enter the item, how many, and what each cost (with tax).")
        return redirect("/books")
    books.add_lot(_con(), item, qty, cost, request.form.get("date") or None, store=(request.form.get("store") or "").strip() or "Inventory")
    flash("Added it as an order. Sales take their cost from it, first bought first sold.")
    return redirect("/books")


@pages.post("/books/deposit/<int:tx_id>")
def decide_deposit(tx_id):
    """One click on a deposit: it was my own money (contribution), or it's not a sale (just hide it)."""
    c = _con()
    t = c.execute("SELECT * FROM bank_transactions WHERE id = ? AND amount < 0", (tx_id,)).fetchone()
    if not t:
        return redirect("/books")
    if request.form.get("as") == "contribution":
        books.add_equity(c, t["date"][:10], "contribution", -t["amount"], note=t["description"], tx_id=tx_id)
    bank.set_match(c, tx_id, None, None, "ignored")
    flash("Marked. It won't be offered as a sale.")
    return redirect("/books")


# ---------- Quick add: a cash sale or a charge in a few taps, made for the phone ----------

QUICK_CATEGORIES = [("proxy", "Proxies"), ("bot", "Bots"), ("cook_group", "Cook group"), ("server", "Servers"),
                    ("shipping", "Shipping"), ("supplies", "Supplies"), ("other", "Other")]


@pages.get("/books/quick")
def quick_page():
    from .expensepages import STORES
    c = _con()
    vendors = [r[0] for r in c.execute("SELECT vendor FROM expenses WHERE vendor IS NOT NULL AND vendor != ''"
                                       " GROUP BY vendor ORDER BY MAX(date) DESC LIMIT 12")]
    return render_template("books_quick.html", tab="quick", buyers=books.recent_buyers(c), paid_with=books.PAID_WITH,
                           categories=QUICK_CATEGORIES, vendors=vendors, stores=STORES, today=date.today().isoformat(),
                           mode=request.args.get("mode", "sale"))


@pages.post("/books/quick/sale")
def quick_sale():
    amount = _amount("amount")
    if amount is None or amount <= 0:
        flash("Enter what they paid.")
        return redirect("/books/quick")
    paid = request.form.get("paid_with") if request.form.get("paid_with") in books.PAID_WITH else "Cash"
    buyer = (request.form.get("buyer_new") or request.form.get("buyer") or "").strip()
    c = _con()
    sid = sales.add(c, {"platform": paid, "item": (request.form.get("item") or "").strip() or None,
                        "sale_price": amount, "fees": 0, "payout": amount,
                        "date": request.form.get("date") or date.today().isoformat()}, "in_person")
    books.note_sale(c, sid, buyer, paid)
    current_app.logger.info("quick cash sale added")
    flash(f"Saved a {amount:,.2f} {paid.lower()} sale" + (f" to {buyer}." if buyer else "."))
    return redirect("/books/quick")


@pages.post("/books/quick/charge")
def quick_charge():
    from .orderstore import Store
    amount, vendor = _amount("amount"), (request.form.get("vendor") or "").strip()
    if amount is None or not vendor:
        flash("Enter who you paid and how much.")
        return redirect("/books/quick?mode=charge")
    cat = request.form.get("category")
    c = _con()
    Store(c).add_expense({"vendor": vendor, "category": cat if cat in dict(QUICK_CATEGORIES) else "other",
                          "description": (request.form.get("note") or "").strip(), "amount": amount, "currency": "USD",
                          "date": request.form.get("date") or date.today().isoformat(), "billing_period": None})
    bank.auto_match(c)
    current_app.logger.info("quick charge added")
    flash(f"Saved {vendor}.")
    return redirect("/books/quick?mode=charge")


@pages.post("/books/import")
def import_workbook():
    """Your hand-kept bookkeeping workbook: read in memory on this Mac, never saved. First a check of what's
    new, then (with "Bring them in" ticked) the same file adds it."""
    from . import bookimport
    f = request.files.get("sheet")
    if not f or not f.filename:
        flash("Pick your bookkeeping workbook first (.xlsx, or one tab as .csv).")
        return redirect("/books#b-import")
    try:
        p = bookimport.plan(bookimport.read_file(f.read(), f.filename))
    except bookimport.BadFile as e:
        flash(str(e))
        return redirect("/books#b-import")
    if not p["tabs"]:
        flash("No tab in that file looks like inventory, in-person sales or sales by channel. See the note on Books for the columns it needs.")
        return redirect("/books#b-import")
    save = bool(request.form.get("save"))
    got = bookimport.bring_in(_con(), p, save=save)
    new = got["lots"] + got["in_person"] + got["channel"]
    head = "Brought in" if save else ("New in this file" if new else "Nothing new in this file")
    flash(f"{head}: {got['lots']} inventory lot(s), {got['in_person']} in-person sale(s), {got['channel']} channel sale(s)."
          f" {got['already']} already here. {p['waiting']} sale(s) waiting for payout left out."
          + ("" if save or not new else " Tick \"Bring them in\" and choose the file again to add them."))
    return redirect("/books#b-import")


@pages.get("/books/export.xlsx")
def export_xlsx():
    from flask import Response
    from . import bookexport
    year = request.args.get("year", type=int)
    data = bookexport.build(_con(), year)
    name = f"bookkeeping-{year or 'all'}.xlsx"
    return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename={name}", "Cache-Control": "no-store"})
