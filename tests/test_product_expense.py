"""Product for resale in the expense category pickers, and phone forms that lost their page token."""
import os
from pathlib import Path

from jigstream import db
from jigstream.app import create_app
from jigstream.orderstore import Store

from test_mobile import app, phone, sign_in  # noqa: F401  (the phone fixture)

TEMPLATES = Path(__file__).resolve().parent.parent / "jigstream" / "templates"


def _mac(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = str(tmp_path / "p.db")
    c = create_app(path).test_client()
    c.environ_base["REMOTE_ADDR"] = "127.0.0.1"
    return path, c


def _order_count(store):
    return store.db.execute("SELECT COUNT(*) FROM tracked_orders").fetchone()[0]


def test_picking_product_moves_a_typed_expense_to_orders(tmp_path, monkeypatch):
    path, c = _mac(tmp_path, monkeypatch)
    store = Store(db.connect(path))
    eid = store.add_expense({"vendor": "Example Mart", "amount": 41.5, "category": "other", "date": "2026-11-02",
                             "description": "Sample booster box", "currency": "USD"})
    r = c.post(f"/expenses/{eid}/edit", data={"vendor": "Example Mart", "amount": "41.50", "category": "product",
                                              "date": "2026-11-02", "description": "Sample booster box",
                                              "back": "/expenses"})
    assert r.status_code == 302
    assert store.expense(eid) is None  # out of Expenses, so out of every expense total and budget
    o = store.db.execute("SELECT retailer, total, order_date, items FROM tracked_orders").fetchone()
    assert (o["retailer"], o["total"], o["order_date"]) == ("Example Mart", 41.5, "2026-11-02")
    assert "Sample booster box" in o["items"]


def test_adding_a_product_makes_an_order_not_an_expense(tmp_path, monkeypatch):
    path, c = _mac(tmp_path, monkeypatch)
    store = Store(db.connect(path))
    c.post("/expenses/new", data={"vendor": "Demo Store", "amount": "12", "category": "product", "back": "/expenses"})
    assert store.expenses() == [] and _order_count(store) == 1


def test_product_on_the_review_tabs(tmp_path, monkeypatch):
    path, c = _mac(tmp_path, monkeypatch)
    store = Store(db.connect(path))
    a = store.add_expense({"vendor": "Shop A", "amount": 5.0, "category": "other", "date": "2026-11-01"})
    b = store.add_expense({"vendor": "Shop B", "amount": 6.0, "category": "other", "date": "2026-11-01"})
    assert c.post(f"/expenses/{a}/review", data={"vendor": "Shop A", "amount": "5", "category": "product"}).status_code == 302
    assert c.post(f"/review/expense/{b}/category", data={"category": "product", "back": "/review"}).status_code == 302
    assert store.expenses() == [] and _order_count(store) == 2
    assert 'value="product"' in c.get("/expenses").get_data(as_text=True)  # the Add / Edit dialog offers it


def test_phone_forms_get_the_token_even_beside_a_field_named_method():
    js = (TEMPLATES / "phone.html").read_text()
    assert "getAttribute('method')" in js and "form.method ||" not in js


def test_an_out_of_date_phone_form_goes_back_with_a_note(app):  # noqa: F811
    c = phone(app)
    sign_in(c)
    c.get("/expenses")
    r = c.post("/expenses/new", data={"vendor": "X", "amount": "5"},
               headers={"Sec-Fetch-Mode": "navigate", "Referer": "http://localhost/expenses/ledger?x=1"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/expenses/ledger?x=1")
    assert "out of date" in c.get("/expenses/ledger").get_data(as_text=True)
    r = c.post("/expenses/new", data={"vendor": "X", "amount": "5"},
               headers={"Sec-Fetch-Mode": "navigate", "Referer": "https://evil.example/x"})
    assert r.headers["Location"] in ("/", "http://localhost/")
    assert c.post("/expenses/new", data={"vendor": "X", "amount": "5"}).status_code == 400  # scripts still get a 400
