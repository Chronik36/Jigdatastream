import pytest

from jigstream import bank, books, db, wallet
from jigstream.app import create_app


@pytest.fixture(autouse=True)
def key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTTRACK_CARD_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setattr(wallet, "_key", None)


def test_books_page_and_deposit_flow(tmp_path):
    path = str(tmp_path / "b.db")
    client = create_app(path).test_client()
    c = bank.ensure(db.connect(path))
    c.execute("INSERT INTO bank_accounts (id, name) VALUES (1, 'Checking')")
    for uid, day, desc, amt in [("1", "2026-03-01", "MOBILE DEPOSIT", -1200.00), ("2", "2026-03-02", "ATM CASH DEPOSIT", -250.0)]:
        c.execute("INSERT INTO bank_transactions (uid, account_id, date, description, amount, pending) VALUES (?,1,?,?,?,0)",
                  (uid, day, desc, amt))
    c.commit()
    page = client.get("/books").get_data(as_text=True)
    assert "MOBILE DEPOSIT" in page and "owner contribution" in page and "cash sale candidate" in page
    tx = c.execute("SELECT id FROM bank_transactions WHERE uid = '1'").fetchone()[0]
    client.post(f"/books/deposit/{tx}", data={"as": "contribution"})
    assert books.equity_totals(db.connect(path))["contribution"] == 1200.00
    page = client.get("/books").get_data(as_text=True)
    assert "/books/deposit/%d" % tx not in page  # gone from the deposits to decide
    client.post("/books/lot", data={"item": "Sample Booster Box", "qty": "6", "unit_cost": "$50.00"})
    client.post("/books/equity", data={"kind": "draw", "amount": "1,500", "note": "household"})
    page = client.get("/books").get_data(as_text=True)
    assert "$300.00" in page and "$1,500.00" in page


def test_bank_page_shows_the_books_suggestion(tmp_path):
    path = str(tmp_path / "b.db")
    client = create_app(path).test_client()
    c = bank.ensure(db.connect(path))
    c.execute("INSERT INTO bank_accounts (id, name) VALUES (1, 'Checking')")
    c.execute("INSERT INTO bank_transactions (uid, account_id, date, description, amount, pending) VALUES ('1',1,'2026-03-01','MOBILE DEPOSIT',-200,0)")
    c.commit()
    bank.auto_match(c)
    page = client.get("/bank").get_data(as_text=True)
    assert "Looks like your own money" in page and "/books#b-deposits" in page


def test_quick_add_cash_sale_and_charge(tmp_path):
    from jigstream import sales
    path = str(tmp_path / "b.db")
    client = create_app(path).test_client()
    assert "Save sale" in client.get("/books/quick").get_data(as_text=True)
    client.post("/books/quick/sale", data={"amount": "$45", "paid_with": "Venmo", "buyer_new": "Pat"})
    client.post("/books/quick/sale", data={"amount": "20", "buyer": "Pat"})
    c = db.connect(path)
    got = [(s["platform"], s["money_in"], s["source"]) for s in sales.rows(c)]
    assert sorted(got) == [("Cash", 20.0, "in_person"), ("Venmo", 45.0, "in_person")]
    assert books.recent_buyers(c) == ["Pat"]
    assert ">Pat<" in client.get("/books/quick").get_data(as_text=True)  # a repeat buyer is one tap now
    client.post("/books/quick/charge", data={"amount": "12.50", "vendor": "ProxyCo", "category": "proxy"})
    e = c.execute("SELECT vendor, category, amount FROM expenses").fetchone()
    assert tuple(e) == ("ProxyCo", "proxy", 12.5)
    assert "ProxyCo" in client.get("/books/quick?mode=charge").get_data(as_text=True)
