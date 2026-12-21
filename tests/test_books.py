import sqlite3

from jigstream import books


def con():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    return books.ensure(c)


def test_deposits_are_not_sales_by_default():
    assert books.classify_deposit("MOBILE DEPOSIT", 1200.00) == "owner_contribution"
    assert books.classify_deposit("ATM CASH DEPOSIT", 250) == "cash_sale_candidate"
    assert books.classify_deposit("Payment Thank You AMEX", 500) == "transfer"
    assert books.classify_deposit("ACME PAYOUT", 75.50) == "review"


def test_outflows():
    assert books.classify_outflow("Zelle payment to Pat Example", 120, family_names=["pat"]) == "owner_draw"
    assert books.classify_outflow("Zelle payment to Sam Sample", 40, family_names=["pat"]) == "review"
    assert books.classify_outflow("TARGET CARD PAYMENT", 50) == "transfer"


def test_venmo_fees():
    assert books.venmo_total(100) == 103.0 and books.venmo_fee(100) == 3.0
    assert books.venmo_total(250) == 257.5
    assert books.venmo_base(103) == 100.0
    assert books.venmo_fee(200, "cashout") == 3.5


def test_business_share_of_vehicle_costs():
    assert books.business_share(500, 0.25) == 125.0


def test_equity_totals():
    c = con()
    books.add_equity(c, "2026-03-01", "contribution", 1000)
    books.add_equity(c, "2026-04-01", "contribution", 500)
    books.add_equity(c, "2026-05-01", "draw", 1200)
    t = books.equity_totals(c)
    assert t["contribution"] == 1500 and t["capital"] == 300


def test_lots_are_orders_and_sales_take_cost_first_bought_first_sold(tmp_path):
    from jigstream import db, sales
    c = books.setup(sales.ensure(db.connect(str(tmp_path / "b.db"))))
    old = books.add_lot(c, "Sample Booster Box", 2, 50.00, "2026-03-01", store="Sample Store")
    new = books.add_lot(c, "Sample Booster Box", 1, 55.00, "2026-04-01")
    assert c.execute("SELECT account, total FROM tracked_orders WHERE id = ?", (old,)).fetchone()[:] == ("in person", 100.0)
    for d in ("2026-04-10", "2026-04-11", "2026-04-12"):
        sales.add(c, {"platform": "Cash", "item": "Sample Booster Box", "payout": 90, "date": d}, "in_person")
    got = [(s["order_id"], s["cost"]) for s in sorted(sales.rows(c), key=lambda s: s["date"])]
    assert got == [(old, 50.0), (old, 50.0), (new, 55.0)]  # the older lot is used up first
    assert books.inventory(c) == []


def test_inventory_is_what_orders_still_hold(tmp_path):
    from jigstream import db, sales
    c = books.setup(sales.ensure(db.connect(str(tmp_path / "b.db"))))
    books.add_lot(c, "Sample Booster Box", 6, 50.00, "2026-03-01")
    sales.add(c, {"platform": "Cash", "item": "Sample Booster Box", "payout": 90, "date": "2026-03-05"}, "in_person")
    [row] = books.inventory(c)
    assert (row["bought"], row["left"], row["unit_cost"], row["value"]) == (6, 5, 50.0, 250.0)


def test_old_lots_move_to_orders_once(tmp_path):
    from jigstream import db, sales
    c = books.ensure(sales.ensure(db.connect(str(tmp_path / "b.db"))))
    c.execute("INSERT INTO book_lots (item, qty, unit_cost, bought, note) VALUES ('Sample Tin', 3, 10, '2026-02-01', '')")
    c.commit()
    books.setup(c)
    books.setup(c)
    assert c.execute("SELECT COUNT(*) FROM tracked_orders").fetchone()[0] == 1
    assert books.inventory(c)[0]["left"] == 3


def test_unexplained_cash_deposits():
    sales = [("2026-03-02", 200.0), ("2026-03-02", 300.0), ("2026-04-10", 150.0)]
    deposits = [("2026-03-02", 520.0), ("2026-04-10", 150.0), ("2026-03-20", 60.0), ("2026-04-05", 400.0)]
    left = books.unexplained_cash(deposits, sales, tolerance=40)  # a typed sale can be a rough amount
    assert sorted(left) == [("2026-03-20", 60.0), ("2026-04-05", 400.0)]


def test_deposits_get_suggestions_on_import_but_stay_open(tmp_path):
    from jigstream import bank, db
    c = books.ensure(bank.ensure(db.connect(str(tmp_path / "b.db"))))
    c.execute("INSERT INTO bank_accounts (id, name) VALUES (1, 'Checking')")
    for uid, desc, amt in [("1", "MOBILE DEPOSIT", -200.0), ("2", "ATM CASH DEPOSIT", -80.0), ("3", "ACME STORE", 25.0)]:
        c.execute("INSERT INTO bank_transactions (uid, account_id, date, description, amount, pending) VALUES (?,1,'2026-03-01',?,?,0)",
                  (uid, desc, amt))
    bank.auto_match(c)
    got = {r["uid"]: (r["book_guess"], r["match_kind"], r["match_how"]) for r in c.execute("SELECT * FROM bank_transactions")}
    assert got["1"] == ("owner_contribution", None, None) and got["2"] == ("cash_sale_candidate", None, None)
    assert got["3"][0] is None  # charges are not labelled
    assert books.equity_totals(c)["contribution"] == 0  # a suggestion books nothing
