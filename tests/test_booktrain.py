"""Learning from a bookkeeping sheet. Every value here is made up."""
import io
import json
import zipfile
from xml.sax.saxutils import escape

from jigstream import booktrain, db
from jigstream.extract import normalize
from jigstream.mail import Email
from jigstream.orderstore import Store

STORE = "Shop <orders@oe1.example-store.com>"
RELAY = "Shop <orders_at_oe_example-store_com_abc123xyz_def456uvw@icloud.com>"


def sheet_rows():
    rows = [["Date", "Type", "Order number", "Total", "From", "Subject", "Body (first 3000 chars)"]]
    for i in range(4):
        n = f"5550000000{i:04d}"
        rows.append(["1/2/2026", "Placed", n, "10.00", STORE, f"Thanks for shopping! Here's your order #:{n}.", ""])
        rows.append(["1/3/2026", "Cancel", n, "", STORE, f"Sorry, we had to cancel order #{n}.", ""])
    rows.append(["1/4/2026", "Partial cancel", "55500000000009", "", RELAY,
                 "You've successfully canceled an item from your order ending in 0009.", ""])
    return rows


def csv_bytes(rows):
    out = io.StringIO()
    import csv
    csv.writer(out).writerows(rows)
    return out.getvalue().encode()


def xlsx_bytes(tabs):
    """A minimal .xlsx with inline strings, like a spreadsheet download."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        sheets, rels = [], []
        for i, (name, rows) in enumerate(tabs.items(), 1):
            sheets.append(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>')
            rels.append(f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml" '
                        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>')
            xml_rows = []
            for r, row in enumerate(rows, 1):
                cells = "".join(f'<c r="{chr(65 + c)}{r}" t="inlineStr"><is><t>{escape(v)}</t></is></c>'
                                for c, v in enumerate(row) if v)
                xml_rows.append(f'<row r="{r}">{cells}</row>')
            z.writestr(f"xl/worksheets/sheet{i}.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/'
                       f'spreadsheetml/2006/main"><sheetData>{"".join(xml_rows)}</sheetData></worksheet>')
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   f'<sheets>{"".join(sheets)}</sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
                   f'2006/relationships">{"".join(rels)}</Relationships>')
    return buf.getvalue()


def test_reads_xlsx_and_csv_the_same():
    tabs = booktrain.read_file(xlsx_bytes({"Raw": sheet_rows()}))
    assert tabs["Raw"][1][1] == "Placed"
    a = booktrain.emails_and_cancels(tabs)
    b = booktrain.emails_and_cancels(booktrain.read_file(csv_bytes(sheet_rows()), "raw.csv"))
    assert a == b
    emails, cancelled = a
    assert len(emails) == 9 and len(cancelled) == 4
    assert "55500000000009" not in cancelled  # a partial cancel never cancels the order


def test_cancel_list_tab_and_labels():
    tabs = {"Cancelled": [["Type", "Order number or last 4", "Email date"],
                          ["Full cancel", "55500000001111", "2026-01-01"], ["Partial cancel", "1111", "2026-01-01"]],
            "Orders": [["Order number", "Status"], ["55500000002222", "Active"]]}
    emails, cancelled = booktrain.emails_and_cancels(tabs)
    assert emails == [] and cancelled == {"55500000001111"}
    assert booktrain.label_of("Placed") == "order" and booktrain.label_of("Full cancel") == "cancelled"
    assert booktrain.label_of("Partial cancel") == "partial" and booktrain.label_of("Active") is None


def test_shape_and_domain():
    assert booktrain.shape("Sorry, we had to cancel order #12345.") == "sorry, we had to cancel order #<n>."
    assert booktrain.domain(STORE) == "example-store.com"
    assert booktrain.domain(RELAY) == "example-store.com"  # Hide My Email relay -> the store behind it
    assert booktrain.domain("x <a@shop.co.uk>") == "shop.co.uk"


def test_learn_needs_one_label_seen_enough():
    emails, _ = booktrain.emails_and_cancels({"Raw": sheet_rows()})
    rules = {(r["shape"], r["label"]) for r in booktrain.learn(emails)}
    assert ("sorry, we had to cancel order #<n>.", "cancelled") in rules
    assert ("thanks for shopping! here's your order #:<n>.", "order") in rules
    assert not any(label == "partial" for _, label in rules)  # seen once only


def test_check_reports_agreement():
    emails, _ = booktrain.emails_and_cancels({"Raw": sheet_rows()})
    rows, t = booktrain.check(emails)
    assert t["cancels"] == 4 and t["cancels_caught"] == 4 and t["false_cancels"] == 0
    # "canceled an item" keeps the order, as the sheet's partial cancel does.
    assert t["disagree"] == 0


def mail(mid, subject, date, sender=STORE):
    return Email(mid, sender, subject, date, "", account="me@gmail.com", to="buyer@x.com")


def test_saved_sheet_cancels_orders(tmp_path):
    store = Store(db.connect(tmp_path / "t.db"))
    for mid, n in (("<1>", "55500000001111"), ("<2>", "55500000002222"), ("<3>", "55500000003333")):
        e = mail(mid, f"Order {n} placed", "2026-01-02T10:00:00+00:00")
        store.save(e, normalize({"kind": "order", "retailer": "Shop", "order_number": n,
                                 "shipping_status": "ordered"}, e))
    # An email with a subject only the sheet knows is a cancel, linked to order 2222.
    store.db.execute("UPDATE tracked_orders SET message_ids = ? WHERE order_number = '55500000002222'",
                     (json.dumps(["<2>", "<9>"]),))
    store.db.execute("INSERT INTO emails (message_id, sender, subject) VALUES (?, ?, ?)",
                     ("<9>", STORE, "Update 77 on order 55500000002222: no longer coming"))
    rules = [{"sender_domain": "example-store.com", "shape": "update <n> on order <n>: no longer coming",
              "label": "cancelled", "seen": 5}]
    marked = booktrain.save(store.db, rules, {"55500000001111"})
    rows = {r["order_number"]: dict(r) for r in store.db.execute("SELECT * FROM tracked_orders")}
    assert marked == 2
    assert rows["55500000001111"]["shipping_status"] == "cancelled"
    assert booktrain.SOURCE in json.loads(rows["55500000001111"]["cancel_why"])
    assert rows["55500000002222"]["shipping_status"] == "cancelled"
    assert rows["55500000003333"]["shipping_status"] != "cancelled"
    booktrain.forget(store.db)
    assert booktrain.cancelled_numbers(store.db) == set()


def test_page_reads_upload_without_saving(tmp_path, monkeypatch):
    from jigstream import accountkeys
    from jigstream.app import create_app
    monkeypatch.setattr(accountkeys, "is_owner", lambda: True)
    c = create_app(str(tmp_path / "t.db")).test_client()
    assert c.get("/training/sheet").status_code == 200
    r = c.post("/training/sheet", data={"sheet": (io.BytesIO(xlsx_bytes({"Raw": sheet_rows()})), "book.xlsx")},
               content_type="multipart/form-data")
    assert r.status_code == 200 and b"Caught by BotTrack" in r.data
    con = db.connect(tmp_path / "t.db")
    booktrain.ensure(con)
    assert con.execute("SELECT COUNT(*) FROM book_rules").fetchone()[0] == 0  # not ticked: check only

