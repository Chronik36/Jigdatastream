"""The Books page: owner money in and out, inventory lots with their cost, and deposits that need a decision."""
from datetime import date

from flask import Blueprint, current_app, flash, redirect, render_template, request

from . import bank, books, db, sales

pages = Blueprint("books", __name__)


def _con():
    c = db.connect(current_app.config["DB_PATH"])
    bank.ensure(c)
    return books.ensure(sales.ensure(c))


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
    return render_template("books.html", eq=books.equity_totals(c), lots=books.inventory(c),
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
    books.add_lot(_con(), item, qty, cost, request.form.get("date") or None, (request.form.get("note") or "").strip())
    flash("Added the lot.")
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


@pages.get("/books/export.xlsx")
def export_xlsx():
    from flask import Response
    from . import bookexport
    year = request.args.get("year", type=int)
    data = bookexport.build(_con(), year)
    name = f"bookkeeping-{year or 'all'}.xlsx"
    return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename={name}", "Cache-Control": "no-store"})
