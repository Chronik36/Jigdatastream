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


def test_store_key():
    assert financials.store_key("TARGET 00012345") == financials.store_key("TARGET.COM") == "target"
    assert financials.store_key("SQ *CAPSOLVER") == "capsolver"
    assert financials.store_key("WHOP*NOTIFY") == "whop notify"


def test_learns_what_you_decide_and_suggests_it(con, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = create_app(str(tmp_path / "f.db")).test_client()
    joes, target = tx(con, "TRADER JOES #123"), tx(con, "TARGET 00012345")
    client.post(f"/bank/{joes['id']}/match", data={"action": "ignore"})
    client.post(f"/bank/{target['id']}/split", json={"parts": [
        {"amount": 60, "kind": "product", "note": "Cards"}, {"amount": 40, "kind": "personal", "note": "Snacks"}]})
    rows = ("Date,Description,Amount\n12/01/2026,TRADER JOES #456,30.00\n12/02/2026,TARGET.COM,50.00\n"
            "12/03/2026,TARGET 00099999,100.00\n")
    bank.import_file(con, "card2.csv", rows.encode(), "Test Card", "positive")
    page = client.get("/bank?show=unmatched").get_data(as_text=True)
    assert "Last time: Not business" in page and "Last time: Split" in page and "look like ones you sorted before" in page
    client.post("/bank/like-before/all")
    assert tx(con, "TRADER JOES #456")["match_how"] == "ignored"
    half = financials.parts(con, tx(con, "TARGET.COM")["id"])
    assert [(p["kind"], p["amount"], p["note"]) for p in half] == [("product", 30, "Cards"), ("personal", 20, "Snacks")]
    same = financials.parts(con, tx(con, "TARGET 00099999")["id"])
    assert [p["amount"] for p in same] == [60, 40]
    # a hand match means "nothing to suggest" for that store, and Forget drops a store
    assert {l["store"] for l in financials.lessons(con)} == {"trader joes", "target"}
    proxy = tx(con, "IPROYAL PROXIES")
    expense_id = proxy["match_id"]
    client.post(f"/bank/{proxy['id']}/match", data={"action": "ignore"})
    assert "iproyal proxies" in {l["store"] for l in financials.lessons(con)}
    client.post(f"/bank/{proxy['id']}/match", data={"action": "match", "target": f"expense:{expense_id}"})
    assert "iproyal proxies" not in {l["store"] for l in financials.lessons(con)}
    client.post("/financials/learned/forget", data={"store": "target"})
    assert {l["store"] for l in financials.lessons(con)} == {"trader joes"}


def test_scaled_split_keeps_every_cent():
    parts = [{"kind": "product", "amount": 33.33}, {"kind": "personal", "amount": 66.67}]
    out = financials._scaled(parts, 10.01, 100)
    assert round(sum(p["amount"] for p in out), 2) == 10.01
