from jigstream import db, profilebook
from jigstream.app import create_app
from jigstream.extract import normalize
from jigstream.mail import Email, parse_message
from jigstream.orderstore import Store
from jigstream.profilematch import norm_email


def profile(c, name, first, last, email, a1, zip_="78701", a2="", city="Austin"):
    form = {"name": name, "first_name": first, "last_name": last, "email": email, "bill_address1": a1,
            "bill_address2": a2, "bill_city": city, "bill_state": "TX", "bill_zip": zip_, "bill_country": "US",
            "same": "on"}
    assert profilebook.save_profile(c, form)[1] is None


def order(store, number, address, name=None, to=None, retailer="Target", status="ordered", account="inbox@gmail.com"):
    e = Email(f"<{number}@x>", f"{retailer} <orders@x.com>", f"Order {number}", "2026-10-01T10:00:00+00:00",
              "Total $50.00", account, to or "")
    r = normalize({"kind": "order", "retailer": retailer, "order_number": number, "shipping_address": address,
                   "shipping_name": name, "shipping_status": status}, e)
    store.save(e, r)
    return store.db.execute("SELECT id FROM tracked_orders WHERE order_number=?", (number,)).fetchone()[0]


def test_to_header_is_read():
    raw = b"Message-ID: <1@x>\r\nFrom: shop@x.com\r\nTo: Jacob <j.smith@gmail.com>\r\nSubject: hi\r\n\r\nbody"
    assert parse_message(raw).to == "j.smith@gmail.com"


def test_norm_email_ignores_gmail_dots_and_tags():
    assert norm_email("Jacob <J.Smith+nike@gmail.com>") == "jsmith@gmail.com"
    assert norm_email("a.b@outlook.com") == "a.b@outlook.com"


def test_orders_are_not_matched_to_profiles(tmp_path):
    """Profiles are only entered, edited, imported and exported now: no Profile orders page, no Profile column."""
    path = str(tmp_path / "m.db")
    c = db.connect(path)
    store = Store(c)
    profile(c, "Ana B", "Ana", "Lopez", "anab@x.com", "5 Oak Dr")
    order(store, "D1", "Ana Lopez, 5 Oak Dr, Austin TX 78701", retailer="Walmart", status="delivered")
    client = create_app(path).test_client()
    page = client.get("/orders?day=all").get_data(as_text=True)
    assert "Walmart" in page and "Ana B" not in page and "<th>Profile</th>" not in page
    assert client.get("/profile-orders").status_code == 404
    assert "Profile orders" not in client.get("/profiles").get_data(as_text=True)
    # Entering and editing a profile still works.
    form = {k: v or "" for k, v in dict(c.execute("SELECT * FROM profiles WHERE name='Ana B'").fetchone()).items()}
    form["name"] = "Ana C"
    assert profilebook.save_profile(c, form, "Ana B")[1] is None
    assert c.execute("SELECT COUNT(*) FROM profiles WHERE name='Ana C'").fetchone()[0] == 1
