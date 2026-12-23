"""Financials: splitting one charge into parts, removing charges and expenses for good, and the merged tab."""
import pytest

from jigstream import bank, db, financials, ledger, wallet
from jigstream.app import create_app

STATEMENT = """Date,Description,Amount
11/03/2026,TARGET 00012345,100.00
11/05/2026,IPROYAL PROXIES,45.00
11/09/2026,TRADER JOES #123,62.18
"""


@pytest.fixture(autouse=True)
def key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTTRACK_CARD_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setattr(wallet, "_key", None)


@pytest.fixture
def con(tmp_path):
    c = ledger.ensure(db.connect(str(tmp_path / "f.db")))
    c.execute("INSERT INTO tracked_orders (merge_key, retailer, order_number, order_date, total, shipping_status)"
              " VALUES ('target:9','Target','9001','2026-11-03',40.0,'shipped')")
    c.execute("INSERT INTO expenses (message_id, vendor, category, amount, date, account)"
              " VALUES ('m1','IPRoyal','proxy',45,'2026-11-05','me@example.com')")
    c.commit()
    bank.import_file(c, "card.csv", STATEMENT.encode(), "Test Card", "positive")
    return c


def tx(c, desc):
    return c.execute("SELECT * FROM bank_transactions WHERE description = ?", (desc,)).fetchone()


def test_split_a_charge_into_product_expense_and_personal(con):
    t = tx(con, "TARGET 00012345")
    order = con.execute("SELECT id FROM tracked_orders WHERE order_number = '9001'").fetchone()[0]
    parts = financials.split(con, t["id"], [
        {"amount": "40", "kind": "product", "order_id": order},
        {"amount": "30.00", "kind": "product", "note": "Booster box"},
        {"amount": "20", "kind": "expense", "category": "supplies", "note": "Shipping boxes"},
        {"amount": "$10", "kind": "personal", "note": "Snacks"}])
    assert [p["kind"] for p in parts] == ["product", "product", "expense", "personal"]
    assert tx(con, "TARGET 00012345")["match_kind"] == "split"
    new_order = parts[1]["order_id"]
    assert con.execute("SELECT total FROM tracked_orders WHERE id = ?", (new_order,)).fetchone()[0] == 30
    e = con.execute("SELECT * FROM expenses WHERE id = ?", (parts[2]["expense_id"],)).fetchone()
    assert (e["amount"], e["category"], e["description"]) == (20, "supplies", "Shipping boxes")
    # the parts count as paid: the receipt is matched on the ledger, and nothing else takes the order
    states = {(r["kind"], r["name"]): r["state"] for r in ledger.rows(con)}
    assert states[("expense", "TARGET 00012345")] == "matched"
    assert ("order", order) in financials.claims(con)
    assert bank.stats(con)["split"] == 1 and bank.stats(con)["unmatched"] == 1  # Trader Joe's only
    # undo: the new order and expense go, the picked order stays
    financials.unsplit(con, t["id"])
    assert con.execute("SELECT COUNT(*) FROM tracked_orders WHERE id = ?", (new_order,)).fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM tracked_orders WHERE id = ?", (order,)).fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM expenses WHERE message_id LIKE 'split:%'").fetchone()[0] == 0
    assert tx(con, "TARGET 00012345")["match_kind"] is None


def test_split_must_add_up(con):
    t = tx(con, "TARGET 00012345")
    with pytest.raises(financials.SplitProblem, match="add up"):
        financials.split(con, t["id"], [{"amount": 50, "kind": "product"}, {"amount": 40, "kind": "personal"}])
    with pytest.raises(financials.SplitProblem, match="two parts"):
        financials.split(con, t["id"], [{"amount": 100, "kind": "product"}])


def test_remove_a_charge_for_good(con):
    t = tx(con, "TRADER JOES #123")
    financials.remove_charge(con, t["id"])
    assert tx(con, "TRADER JOES #123") is None
    bank.import_file(con, "card.csv", STATEMENT.encode(), "Test Card", "positive")  # same statement again
    assert tx(con, "TRADER JOES #123") is None
    financials.bring_back(con, "charge", t["uid"])
    bank.import_file(con, "card.csv", STATEMENT.encode(), "Test Card", "positive")
    assert tx(con, "TRADER JOES #123") is not None


def test_remove_an_expense_for_good(con):
    eid = con.execute("SELECT id FROM expenses WHERE vendor = 'IPRoyal'").fetchone()[0]
    assert tx(con, "IPROYAL PROXIES")["match_kind"] == "expense"
    financials.remove_expense(con, eid)
    assert con.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 0
    assert tx(con, "IPROYAL PROXIES")["match_kind"] is None  # back to a charge to sort
    assert financials.is_removed(con, "expense", "m1")


def test_financials_pages(con, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = create_app(str(tmp_path / "f.db")).test_client()
    page = client.get("/financials").get_data(as_text=True)
    assert 'href="/financials"' in page and ">Financials<" in page
    assert '<span class="lbl">Bank</span>' not in page and '<span class="lbl">Books</span>' not in page  # one entry, not three
    t = tx(con, "TARGET 00012345")
    r = client.post(f"/bank/{t['id']}/split", json={"parts": [{"amount": 60, "kind": "product", "note": "Cards"},
                                                             {"amount": 40, "kind": "personal"}]})
    assert r.get_json()["ok"]
    charges = client.get("/bank?show=split").get_data(as_text=True)
    assert "Cards" in charges and "not business" in charges
    for path in ("/bank", "/expenses/ledger", "/expenses/review", "/expenses/profit", "/books", "/books/quick"):
        body = client.get(path).get_data(as_text=True)
        assert 'class="xtabs"' in body, path
    j = client.get(f"/bank/{t['id']}/candidates").get_json()
    assert j["match_kind"] == "split" and len(j["parts"]) == 2
    client.post("/bank/bulk", data={"ids": [str(tx(con, "TRADER JOES #123")["id"])], "action": "remove"})
    assert tx(con, "TRADER JOES #123") is None
