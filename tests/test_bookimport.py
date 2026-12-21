import io

import pytest

from jigstream import bookexport, bookimport, books, db, sales, wallet
from jigstream.app import create_app


@pytest.fixture(autouse=True)
def key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTTRACK_CARD_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setattr(wallet, "_key", None)


def workbook():
    """A made-up workbook shaped like a hand-kept one."""
    return bookexport.workbook_bytes([
        ("Inventory", [["Item", "Quantity", "Unit cost paid (after tax)", "Status"],
                       ["Sample Booster Box", "4", "$50.00", "On hand"], ["Sample Tin", "2", "$12.50", "On hand"],
                       ["Total", "", "", ""]], None, 1),
        ("In-Person Sales", [["Date", "Buyer or place", "Items sold", "Sale total", "How it was paid"],
                             ["2026-03-02", "Pat (repeat buyer). Met at the shop", "2 boxes", "$300", "Cash"],
                             ["2026-03-09", "Sam", "1 tin", "40", "Venmo"]], None, 1),
        ("eBay Transactions", [["Date", "Type", "Order number", "Item", "Qty", "Gross sales and shipping", "eBay fees", "Net amount"],
                               ["2026-04-01", "Order", "00-00000-00001", "Sample Card", "1", "$100.00", "-$13.25", "$86.75"],
                               ["2026-04-03", "Payout", "", "Payout", "", "", "", "$86.75"]], None, 1),
        ("Vinted Sales", [["Item", "Sale price", "Fees and shipping", "Net payout", "Status", "Sold date"],
                          ["Sample Plush", "$30.00", "$0.00", "$30.00", "Payment successful, not shipped", ""]], None, 1),
        ("Notes", [["Anything"], ["else"]], None, 1),
    ])


def test_plan_reads_tabs_by_their_columns():
    p = bookimport.plan(bookimport.read_file(workbook(), "books.xlsx"))
    assert [(r["item"], r["qty"], r["unit_cost"]) for r in p["lots"]] == [("Sample Booster Box", 4, 50.0), ("Sample Tin", 2, 12.5)]
    assert [(r["buyer"], r["paid_with"], r["amount"]) for r in p["in_person"]] == [("Pat", "Cash", 300.0), ("Sam", "Venmo", 40.0)]
    assert [(r["platform"], r["payout"], r["fees"], r["order_number"]) for r in p["channel"]] == [("eBay", 86.75, 13.25, "00-00000-00001")]
    assert p["waiting"] == 1 and "Notes" not in p["tabs"]


def test_check_then_bring_in_then_skip_repeats(tmp_path):
    c = db.connect(str(tmp_path / "b.db"))
    p = bookimport.plan(bookimport.read_file(workbook(), "books.xlsx"))
    assert bookimport.bring_in(c, p) == {"lots": 2, "in_person": 2, "channel": 1, "already": 0}
    assert books.inventory(bookimport.ensure(c)) == [] and sales.rows(c) == []  # a check adds nothing
    bookimport.bring_in(c, p, save=True)
    assert len(books.inventory(c)) == 2 and len(sales.rows(c)) == 3
    assert set(books.recent_buyers(c)) == {"Pat", "Sam"}
    assert bookimport.bring_in(c, p, save=True)["already"] == 5 and len(sales.rows(c)) == 3


def test_a_sale_already_read_from_email_is_not_added_twice(tmp_path):
    c = bookimport.ensure(db.connect(str(tmp_path / "b.db")))
    sales.add(c, {"platform": "eBay", "item": "Sample Card", "payout": 86.75, "date": "2026-04-01", "order_number": "00-00000-00001"})
    got = bookimport.bring_in(c, bookimport.plan(bookimport.read_file(workbook(), "books.xlsx")), save=True)
    assert got["channel"] == 0 and len([s for s in sales.rows(c) if s["platform"] == "eBay"]) == 1


def test_upload_route(tmp_path):
    path = str(tmp_path / "b.db")
    client = create_app(path).test_client()
    r = client.post("/books/import", data={"sheet": (io.BytesIO(workbook()), "books.xlsx")}, content_type="multipart/form-data",
                    follow_redirects=True)
    assert "New in this file: 2 inventory lot(s), 2 in-person sale(s), 1 channel sale(s)" in r.get_data(as_text=True)
    client.post("/books/import", data={"sheet": (io.BytesIO(workbook()), "books.xlsx"), "save": "1"}, content_type="multipart/form-data")
    assert len(books.inventory(db.connect(path))) == 2
    assert "Bring in your bookkeeping workbook" in client.get("/books").get_data(as_text=True)


def test_inventory_rows_already_ordered_or_sold_are_not_added(tmp_path):
    c = bookimport.ensure(db.connect(str(tmp_path / "b.db")))
    books.add_lot(c, "Sample Booster Box", 4, 50.00, "2026-03-01")  # already an order (say, read from email)
    data = bookexport.workbook_bytes([("Inventory", [["Item", "Quantity", "Unit cost", "Status"],
                                                     ["Sample Booster Box", "4", "$50.00", "On hand"],
                                                     ["Sample Tin", "2", "$12.50", "Sold"]], None, 1)])
    p = bookimport.plan(bookimport.read_file(data, "books.xlsx"))
    assert len(p["lots"]) == 1  # the sold row is left out
    assert bookimport.bring_in(c, p, save=True) == {"lots": 0, "in_person": 0, "channel": 0, "already": 1}
