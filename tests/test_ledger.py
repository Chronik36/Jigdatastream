from datetime import date

import pytest

from jigstream import bank, db, ledger, wallet
from jigstream.app import create_app

STATEMENT = """Date,Description,Amount
10/03/2026,NIKE.COM 800-806-6453 OR,130.00
10/05/2026,IPROYAL PROXIES,45.00
10/08/2026,WHOP*RESTOCK ROOM,46.38
10/09/2026,SQ *CAPSOLVER,25.00
10/20/2026,TRADER JOES #123,62.18
"""


@pytest.fixture(autouse=True)
def key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTTRACK_CARD_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setattr(wallet, "_key", None)


def expense(c, mid, vendor, amount, day, category="proxy", description=None):
    c.execute("INSERT INTO expenses (message_id, vendor, category, description, amount, date, account)"
              " VALUES (?,?,?,?,?,?, 'me@gmail.com')", (mid, vendor, category, description, amount, day))


@pytest.fixture
def con(tmp_path):
    c = ledger.ensure(db.connect(str(tmp_path / "l.db")))
    c.execute("INSERT INTO tracked_orders (merge_key, retailer, order_number, order_date, total, shipping_status)"
              " VALUES ('nike:1','Nike','C001','2026-10-02',130.0,'shipped')")
    expense(c, "m1", "IPRoyal", 45, "2026-10-05")
    expense(c, "m2", "Restock Room", 45, "2026-10-07", "cook_group")  # card charged 46.38 (fx fee)
    expense(c, "m3", "Kodai", 75, "2026-10-12", "bot")  # no charge anywhere
    expense(c, "m4", "AYCD", 200, "2026-09-01", "bot")  # before the statement starts
    c.commit()
    bank.import_file(c, "amex.csv", STATEMENT.encode(), "Amex Gold", "positive")
    return c


def states(c):
    return {(r["kind"], r["name"]): r["state"] for r in ledger.rows(c)}


def test_every_receipt_and_charge_gets_a_state(con):
    s = states(con)
    assert s[("expense", "IPRoyal")] == "matched"
    assert s[("order", "Nike")] == "matched"
    assert s[("expense", "Restock Room")] == "close"  # one row for the receipt and its charge
    assert s[("expense", "Kodai")] == "receipt_only"
    assert s[("expense", "AYCD")] == "no_statement"
    assert s[("charge", "SQ *CAPSOLVER")] == "charge_only"
    assert s[("charge", "TRADER JOES #123")] == "charge_only"
    assert ledger.counts(ledger.rows(con)) == {"matched": 2, "close": 1, "receipt_only": 1, "no_statement": 1,
                                               "charge_only": 2, "all": 7}


def test_close_amounts_need_the_store_name_and_stay_within_a_few_dollars():
    assert ledger.is_close(45, 46.38)
    assert ledger.is_close(200, 211)  # 6% of 200 is 12
    assert not ledger.is_close(45, 49)
    assert not ledger.is_close(45, 45.0)  # exact amounts are the normal matcher's job


def test_confirming_or_rejecting_a_close_amount(con):
    tx = con.execute("SELECT id FROM bank_transactions WHERE description LIKE 'WHOP%'").fetchone()[0]
    eid = con.execute("SELECT id FROM expenses WHERE vendor = 'Restock Room'").fetchone()[0]
    ledger.reject_close(con, tx, "expense", eid)
    s = states(con)
    assert s[("expense", "Restock Room")] == "receipt_only" and s[("charge", "WHOP*RESTOCK ROOM")] == "charge_only"
    con.execute("DELETE FROM ledger_rejects")
    ledger.confirm_close(con, tx, "expense", eid)
    assert states(con)[("expense", "Restock Room")] == "matched"
    assert bank.auto_match(con) == 0  # a later import never undoes it


def test_paid_another_way(con):
    eid = con.execute("SELECT id FROM expenses WHERE vendor = 'Kodai'").fetchone()[0]
    ledger.set_paid_with(con, eid, "PayPal balance")
    row = next(r for r in ledger.rows(con) if r["name"] == "Kodai")
    assert row["state"] == "other_way" and row["expense"]["paid_with"] == "PayPal balance"
    ledger.set_paid_with(con, eid, "")
    assert states(con)[("expense", "Kodai")] == "receipt_only"


def test_ignored_charges_leave_the_ledger(con):
    tx = con.execute("SELECT id FROM bank_transactions WHERE description LIKE 'TRADER%'").fetchone()[0]
    bank.set_match(con, tx, None, how="ignored")
    assert ("charge", "TRADER JOES #123") not in states(con)


def test_month_chart_is_drawn_to_scale(con):
    chart = ledger.month_chart(con, n=3, today=date(2026, 10, 22))
    assert [b["label"] for b in chart["bars"]] == ["Aug", "Sep", "Oct"]
    oct_ = chart["bars"][-1]
    assert oct_["total"] == 165  # 45 + 45 + 75
    top = chart["grid"][-1]["v"]
    assert top == 200 and chart["bars"][1]["total"] == 200  # Sep: AYCD
    plot_h = chart["base"] - chart["grid"][-1]["y"]
    assert abs(sum(s["h"] for s in oct_["segs"]) - 165 / top * plot_h) < 0.5


def test_last_months_cross_the_year():
    assert ledger.last_months(3, date(2026, 2, 1)) == ["2025-12", "2026-01", "2026-02"]


def test_pages_and_hand_edits(tmp_path, con):
    path = str(tmp_path / "l.db")
    client = create_app(path).test_client()
    page = client.get("/expenses").get_data(as_text=True)
    assert "Spend by month" in page and "Needs a look" in page
    page = client.get("/expenses/ledger").get_data(as_text=True)
    assert "Restock Room" in page and "Close amount" in page and "SQ *CAPSOLVER" in page
    page = client.get("/expenses/ledger?show=receipt_only").get_data(as_text=True)
    assert "Kodai" in page and "IPRoyal" not in page

    client.post("/expenses/new", data={"vendor": "Capsolver", "amount": "$25.00", "category": "captcha",
                                       "date": "2026-10-09", "description": "Credits"})
    c = db.connect(path)
    eid = c.execute("SELECT id FROM expenses WHERE vendor = 'Capsolver'").fetchone()[0]
    assert c.execute("SELECT amount, category FROM expenses WHERE id = ?", (eid,)).fetchone()[:] == (25.0, "captcha")
    client.post(f"/expenses/{eid}/edit", data={"vendor": "Capsolver", "amount": "30", "category": "captcha",
                                               "date": "2026-10-09"})
    assert c.execute("SELECT amount FROM expenses WHERE id = ?", (eid,)).fetchone()[0] == 30.0

    kodai = c.execute("SELECT id FROM expenses WHERE vendor = 'Kodai'").fetchone()[0]
    client.post(f"/expenses/{kodai}/paid", data={"method": "__other__", "other": "Venmo"})
    assert c.execute("SELECT paid_with FROM expenses WHERE id = ?", (kodai,)).fetchone()[0] == "Venmo"

    ipr = c.execute("SELECT id FROM expenses WHERE vendor = 'IPRoyal'").fetchone()[0]
    client.post(f"/expenses/{ipr}/delete")
    assert c.execute("SELECT match_kind FROM bank_transactions WHERE description = 'IPROYAL PROXIES'").fetchone()[0] is None


def test_expenses_page_with_blank_amounts(tmp_path):
    from jigstream import db as jdb
    from datetime import date
    client = create_app(str(tmp_path / "k.db")).test_client()
    client.get("/expenses")
    c = jdb.connect(str(tmp_path / "k.db"))
    for vendor, category, amount in (("Whop", "software", None), ("Oxylabs", "proxies", 10.0)):
        c.execute("INSERT INTO expenses (vendor, category, amount, date) VALUES (?, ?, ?, ?)",
                  (vendor, category, amount, date.today().isoformat()))
    c.commit()
    assert client.get("/expenses").status_code == 200


def test_a_receipt_with_no_amount_takes_it_from_its_card_charge(tmp_path):
    c = ledger.ensure(db.connect(str(tmp_path / "f.db")))
    expense(c, "m5", "CapSolver", None, "2026-10-08", "captcha")  # the email had no total BotTrack could read
    expense(c, "m6", "Kodai", None, "2026-10-12", "bot")  # no Kodai charge: stays blank
    c.commit()
    bank.import_file(c, "amex.csv", STATEMENT.encode(), "Amex Gold", "positive")
    amounts = {r["vendor"]: r["amount"] for r in c.execute("SELECT vendor, amount FROM expenses")}
    assert amounts == {"CapSolver": 25.0, "Kodai": None}
    assert states(c)[("expense", "CapSolver")] == "matched"


def test_mark_as_expense_or_not_from_the_ledger(con, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = create_app(str(tmp_path / "l.db")).test_client()
    page = client.get("/expenses/ledger").get_data(as_text=True)
    assert "openMatch(" in page and "/not-expense" in page
    tx = con.execute("SELECT id FROM bank_transactions WHERE description = 'SQ *CAPSOLVER'").fetchone()[0]
    client.post(f"/bank/{tx}/match", data={"action": "expense", "vendor": "SQ *CAPSOLVER", "category": "captcha"})
    assert states(con)[("expense", "SQ *CAPSOLVER")] == "matched"
    eid = con.execute("SELECT id FROM expenses WHERE vendor = 'IPRoyal'").fetchone()[0]
    client.post(f"/expenses/{eid}/not-expense")
    s = states(con)
    assert ("expense", "IPRoyal") not in s and s[("charge", "IPROYAL PROXIES")] == "charge_only"


def test_refunds_come_off_and_botting_cards_count(con, tmp_path, monkeypatch):
    from jigstream import overview
    rows = "Date,Description,Amount\n10/20/2026,IPROYAL PROXIES REFUND,-45.00\n10/21/2026,PAYMENT THANK YOU,-500.00\n"
    bank.import_file(con, "amex2.csv", rows.encode(), "Amex Gold", "positive")
    assert con.execute("SELECT refunded FROM expenses WHERE vendor = 'IPRoyal'").fetchone()[0] == 45
    s = overview.summary(con, "2026")
    assert sum(c["total"] for c in s["categories"] if c["category"] == "proxy") == 0
    acct = con.execute("SELECT id FROM bank_accounts").fetchone()[0]
    monkeypatch.chdir(tmp_path)
    client = create_app(str(tmp_path / "l.db")).test_client()
    client.post(f"/bank/accounts/{acct}/botting")
    # Capsolver 25 + Trader Joes 62.18 have no receipt; the card payment isn't spend.
    assert bank.botting_card_spend(con, 2026) == 87.18
    page = client.get("/spend?year=2026").get_data(as_text=True)
    assert "Biggest orders" in page and "$87.18" in page and "IPRoyal" in page
    eid = con.execute("SELECT id FROM expenses WHERE vendor = 'Kodai'").fetchone()[0]
    client.post(f"/expenses/{eid}/refunded")
    assert con.execute("SELECT refunded FROM expenses WHERE id = ?", (eid,)).fetchone()[0] == 75


def _close_matches_every_pair(c):
    """The old way, every charge against every receipt and order, to check the date-window lookup against."""
    from jigstream import financials
    claimed = {(r[0], r[1]) for r in c.execute(
        "SELECT match_kind, match_id FROM bank_transactions WHERE match_kind IS NOT NULL")} | financials.claims(c)
    targets = [("expense", dict(r)) for r in c.execute(
        "SELECT id, vendor AS name, description AS ref, date AS day, amount, category FROM expenses"
        " WHERE amount > 0 AND date IS NOT NULL")]
    targets += [("order", dict(r)) for r in c.execute(
        "SELECT id, retailer AS name, order_number AS ref, COALESCE(order_date, substr(last_email_date, 1, 10)) AS day,"
        " total AS amount FROM tracked_orders WHERE total > 0"
        " AND COALESCE(shipping_status, '') NOT IN ('cancelled', 'not_an_order')")]
    targets = [(k, t) for k, t in targets if (k, t["id"]) not in claimed and bank._day(t["day"])]
    found = []
    for tx in c.execute("SELECT * FROM bank_transactions WHERE match_kind IS NULL AND amount > 0 AND pending = 0"):
        when = bank._day(tx["date"])
        for kind, t in targets:
            days = (when - bank._day(t["day"])).days
            if (-bank.DAYS_BEFORE <= days <= bank.DAYS_AFTER and ledger.is_close(tx["amount"], t["amount"])
                    and bank.names_agree(tx["description"], t["name"])):
                found.append((abs(days), abs(tx["amount"] - t["amount"]), tx["id"], kind, t))
    out, used = {}, set()
    for _, _, tx_id, kind, t in sorted(found, key=lambda f: f[:2]):
        if tx_id not in out and (kind, t["id"]) not in used:
            out[tx_id] = (kind, t)
            used.add((kind, t["id"]))
    return out


def test_close_matches_only_look_near_each_charges_date_and_pick_the_same(tmp_path):
    import random
    rnd = random.Random(7)
    c = ledger.ensure(db.connect(str(tmp_path / "many.db")))
    c.execute("INSERT INTO bank_accounts (name) VALUES ('Card')")
    stores = ["Nike", "Target", "Walmart", "Kodai", "Whop"]
    for i in range(400):
        day = date(2026, rnd.randint(1, 3), rnd.randint(1, 28)).isoformat()
        store = rnd.choice(stores)
        if i % 2:
            expense(c, f"x{i}", store, rnd.choice([40, 45, 50]), day)
        else:
            c.execute("INSERT INTO tracked_orders (merge_key, retailer, order_number, order_date, total, shipping_status)"
                      " VALUES (?,?,?,?,?, 'shipped')", (f"o{i}", store, str(i), day, rnd.choice([40, 45, 50])))
        c.execute("INSERT INTO bank_transactions (uid, account_id, date, description, amount) VALUES (?, 1, ?, ?, ?)",
                  (f"t{i}", date(2026, rnd.randint(1, 3), rnd.randint(1, 28)).isoformat(), store.upper() + " 123",
                   rnd.choice([41.5, 46.38, 52, 45])))
    got = ledger.close_matches(c)
    assert got and {k: (kind, t["id"]) for k, (kind, t) in got.items()} == \
        {k: (kind, t["id"]) for k, (kind, t) in _close_matches_every_pair(c).items()}
