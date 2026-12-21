import io
import zipfile

import pytest

from jigstream import bank, bookexport, booktrain, books, db, sales, wallet
from jigstream.app import create_app


@pytest.fixture(autouse=True)
def key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTTRACK_CARD_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setattr(wallet, "_key", None)


def seeded(path):
    c = bank.ensure(db.connect(path))
    sales.ensure(c)
    books.ensure(c)
    sales.add(c, {"platform": "ebay", "item": "Sample Vinyl", "sale_price": 120, "fees": 15, "payout": 105, "date": "2026-05-10", "cost": 80}, "manual")
    sales.add(c, {"platform": "cash", "item": "2 boxes", "sale_price": 300, "payout": 300, "date": "2026-06-01", "cost": 250}, "in_person")
    c.execute("INSERT INTO expenses (message_id, vendor, category, amount, date) VALUES ('1','ProxyCo','proxy',40,'2026-05-03')")
    c.execute("INSERT INTO bank_accounts (id, name, mask) VALUES (1,'Checking','1234')")
    c.execute("INSERT INTO bank_transactions (uid, account_id, date, description, amount, pending) VALUES ('1',1,'2026-03-01','MOBILE DEPOSIT',-1200.00,0)")
    c.commit()
    books.add_equity(c, "2026-03-01", "contribution", 1200.00, note="paycheck")
    books.add_equity(c, "2026-05-01", "draw", 500, note="household")
    books.add_lot(c, "Sample Booster Box", 6, 50.00, "2026-03-01")
    return c


def test_workbook_opens_and_has_the_tabs(tmp_path):
    data = bookexport.build(seeded(str(tmp_path / "b.db")))
    tabs = booktrain.read_xlsx(data)  # BotTrack's own reader: the file is well formed
    assert list(tabs) == ["Monthly P&L", "Sales", "Purchases", "Expenses", "Bank", "Owner money", "Inventory lots", "To review", "Notes"]
    assert any("Sample Vinyl" in r and "105.0" in r for r in tabs["Sales"])
    assert any("Your capital" in r for r in tabs["Owner money"])
    assert any("MOBILE DEPOSIT" in r for r in tabs["To review"])
    z = zipfile.ZipFile(io.BytesIO(data))
    assert "<f>SUM(F2:F3)</f>" in z.read("xl/worksheets/sheet2.xml").decode()  # totals are real formulas
    assert "<f>SUMPRODUCT(" in z.read("xl/worksheets/sheet1.xml").decode()


def test_year_filter_and_route(tmp_path):
    path = str(tmp_path / "b.db")
    seeded(path)
    client = create_app(path).test_client()
    r = client.get("/books/export.xlsx?year=2026")
    assert r.status_code == 200 and r.mimetype.endswith("spreadsheetml.sheet")
    assert zipfile.is_zipfile(io.BytesIO(r.data))
    empty = booktrain.read_xlsx(client.get("/books/export.xlsx?year=2020").data)
    assert len(empty["Sales"]) == 2  # header + total row only
