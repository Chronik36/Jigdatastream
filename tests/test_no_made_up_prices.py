"""A price is only ever one the email shows; shipping notices give none; what the bookkeeping sheet taught is used
while reading (made-up values only)."""
import json

from jigstream import booktrain, db, pricecheck, sync
from jigstream.config import Config
from jigstream.extract import normalize, shipping_notice
from jigstream.mail import Email
from jigstream.orderstore import Store


def email(subject, body, sender="Target <orders@oe.target.com>", mid=None):
    return Email(mid or f"<{subject}@x>", sender, subject, "2026-12-22T10:00:00+00:00", body, "me@gmail.com")


ARRIVED = """An item has arrived from order #102000000000001!
Plush Toy
Qty: 1
$39.99
Track package"""


class Counting:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def chat_json(self, system, user, **kw):
        self.asked.append(user)
        return dict(self.answer)


def test_delivery_notice_never_gets_an_items_price_as_its_total():
    e = email("An item has arrived from order #102000000000001!", ARRIVED)
    assert shipping_notice(e)
    r = normalize({"kind": "order", "retailer": "Target", "order_number": "102000000000001", "total": 39.99,
                   "items": [{"name": "Plush Toy", "price": 39.99}], "shipping_status": "delivered"}, e)
    assert r["total"] is None and r["items"][0]["price"] == 39.99  # the item's price is real, the total isn't
    r = normalize({"kind": "order", "retailer": "Target", "order_number": "102000000000001"}, e)
    assert r["total"] is None  # not guessed from the only price either
    # A shipment's Total is that box's share (Amazon splits orders), so only the confirmation gives the total.
    shipped = email("Shipped 1 item: Toys", "Order # 113-0000000-0000001\nTotal 12.18 USD")
    assert normalize({"kind": "order", "retailer": "Amazon", "total": 12.18}, shipped)["total"] is None


def test_amounts_written_like_amazon_does():
    from jigstream.extract import find_total
    assert find_total("Order # 113-0000000-0000001\nGrand Total: 41.9 USD") == 41.9
    assert find_total("Grand Total: 122.39999999999999 USD") == 122.4


def test_confirmation_keeps_its_total_and_unshown_prices_are_dropped():
    e = email("Thanks for your order", "Order #QZ55555\nPlush Toy $39.99\nOrder total $43.29")
    assert not shipping_notice(e)
    r = normalize({"kind": "order", "retailer": "Target", "total": 43.29,
                   "items": [{"name": "Plush Toy", "price": 12.0}]}, e)
    assert r["total"] == 43.29 and r["items"][0]["price"] is None


def test_listings_and_payments_you_sent_are_not_sales():
    listed = email("Your item has been listed and is backed by Authenticity Guarantee", "Listed for $400.00",
                   sender="eBay <ebay@ebay.com>")
    assert normalize({"kind": "sale", "platform": "eBay", "sale_price": 400}, listed)["kind"] == "other"
    zelle = email("Confirmed: Your payment to A Person is complete", "You sent $195.00", sender="Bank <alerts@bank.example>")
    assert normalize({"kind": "sale", "platform": "Zelle", "payout": 195}, zelle)["kind"] == "other"
    sold = email("You made the sale for Plush Toy", "Sold for $50.00", sender="eBay <ebay@ebay.com>")
    r = normalize({"kind": "sale", "platform": "eBay", "sale_price": 50, "payout": 99}, sold)
    assert r["kind"] == "sale" and r["sale_price"] == 50 and r["payout"] is None


def test_plan_expiry_notice_is_not_an_expense():
    e = email("Your plan expires in 24 hours", "Ultra plan $160.00", sender="Proxyco <hi@proxy.example>")
    assert normalize({"kind": "botting_expense", "vendor": "Proxyco", "total": 160}, e)["kind"] == "other"


def teach(store, domain, subject_shape, label):
    booktrain.ensure(store.db)
    store.db.execute("INSERT INTO book_rules (sender_domain, shape, label, seen) VALUES (?,?,?,5)",
                     (domain, subject_shape, label))
    store.db.commit()


def test_bookkeeping_sheet_labels_are_used_while_reading():
    store = Store(db.connect(":memory:"))
    teach(store, "target.com", booktrain.shape("Target Circle Week deals"), "other")
    teach(store, "target.com", booktrain.shape("Items from order #1 are on the move"), "shipped")
    llm = Counting({"kind": "order", "retailer": "Target", "order_number": "102000000000002", "total": 43.29,
                    "items": [{"name": "Plush Toy", "quantity": 1, "price": 39.99}], "shipping_status": "ordered"})
    confirm = email("Thanks for your order", "Order #102000000000002\nPlush Toy $39.99\nOrder total $43.29")
    ad = email("Target Circle Week deals", "Order online today. Receipt perks $5.00 off")
    moving = email("Items from order #102000000000002 are on the move", "Order #102000000000002 Plush Toy $39.99")
    sync.run_sync(Config(), store, emails=[confirm, ad, moving], llm=llm, log=lambda *a, **k: None)
    assert len(llm.asked) == 1  # the ad and the shipping notice never reached the model
    (order,) = store.orders()
    assert order["shipping_status"] == "shipped" and order["total"] == 43.29
    kinds = dict(store.db.execute("SELECT subject, kind FROM emails").fetchall())
    assert kinds["Target Circle Week deals"] == "other"


def test_one_time_cleanup_takes_out_made_up_money_but_not_hand_fixes():
    store = Store(db.connect(":memory:"))
    notice = email("An item has arrived from order #102000000000003!", ARRIVED, mid="<n1>")
    store.save(notice, {"kind": "order", "retailer": "Target", "order_number": "102000000000003", "order_date": None,
                        "items": [], "total": 39.99, "currency": "USD", "shipping_address": None,
                        "shipping_name": None, "recipient_email": None, "tracking_number": None,
                        "tracking_url": None, "carrier": None, "shipping_status": "delivered",
                        "estimated_delivery": None})
    fixed = email("An item has arrived from order #102000000000004!", ARRIVED, mid="<n2>")
    store.save(fixed, {"kind": "order", "retailer": "Target", "order_number": "102000000000004", "order_date": None,
                       "items": [], "total": 39.99, "currency": "USD", "shipping_address": None,
                       "shipping_name": None, "recipient_email": None, "tracking_number": None,
                       "tracking_url": None, "carrier": None, "shipping_status": "delivered",
                       "estimated_delivery": None})
    hand = next(o for o in store.orders() if o["order_number"] == "102000000000004")
    pricecheck.set_price(store, "order", hand["id"], 41.0)
    listed = email("Your item has been listed", "Listed for $400.00", sender="eBay <ebay@ebay.com>", mid="<l1>")
    store.save(listed, {"kind": "sale", "platform": "eBay", "item": None, "size": None, "sale_price": 400.0,
                        "fees": None, "payout": 400.0, "currency": "USD", "date": "2026-12-22", "order_number": None})
    assert pricecheck.clean_made_up(store.db) == 2
    totals = {o["order_number"]: o["total"] for o in store.orders()}
    assert totals == {"102000000000003": None, "102000000000004": 41.0}
    assert store.db.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0
    assert pricecheck.clean_made_up(store.db) == 0  # once


SHEET = {
    "Retailer Orders": [
        ["Retailer", "Order number", "Email date", "Type", "Email kind", "Total", "Card last 4", "Items", "Status",
         "Owner revision (type here)"],
        ["Shop", "QZ-100001", "2026-10-01", "Purchase", "order", "$43.29", "0000", "Plush Toy x2", "Active", ""],
        ["Shop", "QZ-100002", "2026-10-01", "Purchase", "order", "$20.00", "", "Mini Plush x1", "Active", ""],
        ["Shop", "QZ-100002", "2026-10-03", "Refund", "refund", "$20.00", "", "", "Refund", ""],
        ["Shop", "QZ-100003", "2026-10-01", "Purchase", "order", "$10.00", "", "", "Duplicate", ""],
        ["Shop", "QZ-100004", "2026-10-01", "Purchase", "order", "$15.00", "", "Pin x1", "Active", "cancelled"],
    ],
    "Mercari Sales": [["Order number", "Total"], ["QZ-900001", "$99.00"]],  # sales, not your orders
}


def test_the_sheets_orders_are_read_with_their_real_totals_and_status():
    orders = booktrain.orders_of(SHEET)
    assert orders["QZ100001"]["total"] == 43.29 and orders["QZ100001"]["status"] is None
    assert orders["QZ100002"]["status"] == "refunded"
    assert orders["QZ100004"]["status"] == "cancelled"  # the owner's revision wins
    assert "QZ100003" not in orders and "QZ900001" not in orders
    assert booktrain.items_of("Plush Toy x2; Pin (qty inferred from total)") == [
        {"name": "Plush Toy", "quantity": 2, "price": None}, {"name": "Pin", "quantity": 1, "price": None}]


def test_reading_an_email_takes_the_sheets_total_and_saved_orders_are_set_to_it():
    store = Store(db.connect(":memory:"))
    booktrain.save(store.db, [], set(), booktrain.orders_of(SHEET))
    llm = Counting({"kind": "order", "retailer": "Shop", "order_number": "QZ-100001", "total": 21.0,
                    "items": [], "shipping_status": "ordered"})
    confirm = email("Thanks for your order", "Order #QZ-100001 Plush Toy $21.00\nTotal $21.00",
                    sender="Shop <orders@shop.example>")
    sync.run_sync(Config(), store, emails=[confirm], llm=llm, log=lambda *a, **k: None)
    (order,) = store.orders()
    assert order["total"] == 43.29 and order["items"][0]["name"] == "Plush Toy"
    # An order saved before the sheet was read, with a wrong total, is set to the sheet's; a typed price stays.
    store.db.execute("UPDATE tracked_orders SET total = 5 WHERE id = ?", (order["id"],))
    assert booktrain.apply_orders(store.db) == 1
    assert store.orders()[0]["total"] == 43.29
    pricecheck.set_price(store, "order", order["id"], 40.0)
    assert booktrain.apply_orders(store.db) == 0 and store.orders()[0]["total"] == 40.0
    c = booktrain.compare(store.db)
    assert (c["sheet"], c["found"], c["other_total"]) == (3, 1, 1)
    assert {m["order_number"] for m in c["missing"]} == {"QZ100002", "QZ100004"}


def test_an_email_that_names_its_order_by_the_last_4_digits_joins_that_order_without_a_price():
    store = Store(db.connect(":memory:"))
    llm = Counting({"kind": "order", "retailer": "Target", "order_number": "102000000007484", "total": 43.29,
                    "items": [{"name": "Plush Toy", "quantity": 2, "price": 19.99}], "shipping_status": "ordered"})
    confirm = email("Thanks for shopping with us! Here's your order #:102000000007484",
                    "Order #102000000007484\nPlush Toy x2 $39.98\nOrder total $43.29")
    partial = email("You've successfully canceled an item from your order ending in 7484",
                    "Plush Toy Qty 1 $19.99 was canceled. The rest of your order is on its way.")
    later = email("Your order ending in 7484 has a new delivery date", "Now arriving Dec 30. $19.99")
    stray = email("You've successfully canceled an item from your order ending in 9999", "Pin $5.00")
    # Newest first, as a whole-mailbox sync reads: the stray one names an order not read yet, so it waits.
    counts = sync.run_sync(Config(), store, emails=[stray, confirm, partial, later], llm=llm,
                           log=lambda *a, **k: None)
    assert len(llm.asked) == 1  # only the confirmation reached the model
    (order,) = store.orders()
    assert order["total"] == 43.29 and order["shipping_status"] == "ordered"  # an item cancel keeps it active
    assert len(order["message_ids"]) == 3
    assert counts.get("waiting") == 1
    assert not store.db.execute("SELECT 1 FROM emails WHERE subject LIKE '%9999'").fetchall()  # read again later


def test_cancel_and_delay_emails_never_give_a_price():
    for subject in ("Sorry, we had to cancel order #102000000000003", "Your order is delayed",
                    "Your order ending in 1234 has a new delivery date"):
        assert shipping_notice(email(subject, "")), subject
    assert not shipping_notice(email("Thanks for shopping with us! Here's your order #:102000000000003", ""))
    r = normalize({"kind": "order", "order_number": "102000000000003", "total": 19.99, "shipping_status": "cancelled"},
                  email("Sorry, we had to cancel order #102000000000003", "Plush Toy $19.99"))
    assert r["total"] is None


SENDERS = {"Sender Summary": [
    ["Sender domain", "Guess", "Emails", "Total of amounts found", "My proposed category (change if wrong)",
     "Owner revision"],
    ["foodplace.example", "", "40", "$300", "Personal (food)", ""],
    ["proxyshop.example", "", "12", "$90", "REVIEW", "Business expense (proxies)"],
    ["toyshop.example", "", "8", "$200", "Product purchase (toys)", ""],
    ["relay.example", "", "3", "", "Product purchase (toys)", ""],
    ["relay.example", "", "3", "", "Personal (food)", ""],
    ["unsure.example", "", "3", "", "REVIEW", ""],
]}


def test_sender_summary_categories_skip_personal_mail_and_guide_the_model():
    senders = booktrain.senders_of(SENDERS)
    assert senders == {"foodplace.example": "Personal (food)", "proxyshop.example": "Business expense (proxies)",
                       "toyshop.example": "Product purchase (toys)"}  # clashing and REVIEW rows say nothing
    store = Store(db.connect(":memory:"))
    booktrain.save(store.db, [], set(), {}, senders)
    llm = Counting({"kind": "order", "retailer": "Toy Shop", "order_number": "TS-5001", "total": 25.0,
                    "items": [], "shipping_status": "ordered"})
    food = email("Your order receipt", "Order #FP-1 Burger $12.00 Total $12.00", sender="Food <hi@foodplace.example>",
                 mid="<food@x>")
    toy = email("Your order receipt", "Order #TS-5001 Robot $25.00 Total $25.00", sender="Toys <hi@toyshop.example>")
    sync.run_sync(Config(), store, emails=[food, toy], llm=llm, log=lambda *a, **k: None)
    assert len(llm.asked) == 1 and "Product purchase (toys)" in llm.asked[0]
    kinds = dict(store.db.execute("SELECT sender, kind FROM emails").fetchall())
    assert kinds["Food <hi@foodplace.example>"] == "other"


def test_score_reads_the_sheets_own_emails_against_its_orders():
    tabs = dict(SHEET)
    tabs["Target Raw Emails"] = [
        ["Date", "Type", "Order number", "Total", "From", "Subject", "Message id", "Body first 3000 chars"],
        ["2026-10-01", "Placed", "QZ-100001", "$43.29", "Shop <orders@shop.example>", "Your order QZ-100001",
         "m1", "Order #QZ-100001\nPlush Toy x2 $39.98\nSubtotal $39.98\nTax $3.31\nOrder total $43.29"],
        ["2026-10-02", "Cancel", "QZ-100004", "", "Shop <orders@shop.example>", "Sorry, we had to cancel order #QZ-100004",
         "m2", "We had to cancel order #QZ-100004. Pin $15.00"],
        ["2026-10-02", "Placed", "QZ-555555", "", "Shop <orders@shop.example>", "Your order QZ-555555",
         "m3", "Order #QZ-555555 Total $1.00"],  # not on an order tab: not scored
    ]
    s = booktrain.score(tabs)
    assert s["emails"] == 2
    assert s["fields"]["order number"] == [2, 2] and s["fields"]["total"] == [2, 2]
    assert s["fields"]["status"] == [2, 2]


def test_sheet_page_shows_how_the_rules_read_the_sheets_emails(tmp_path, monkeypatch):
    import io

    from jigstream import accountkeys
    monkeypatch.setattr(accountkeys, "is_owner", lambda: True)
    from jigstream.app import create_app
    from tests.test_booktrain import xlsx_bytes
    tabs = {"Retailer Orders": SHEET["Retailer Orders"], "Target Raw Emails": [
        ["Date", "Type", "Order number", "Total", "From", "Subject", "Message id", "Body first 3000 chars"],
        ["2026-10-01", "Placed", "QZ-100001", "$43.29", "Shop <orders@shop.example>", "Your order QZ-100001",
         "m1", "Order #QZ-100001\nPlush Toy x2 $39.98\nOrder total $43.29"]]}
    c = create_app(str(tmp_path / "t.db")).test_client()
    r = c.post("/training/sheet", data={"sheet": (io.BytesIO(xlsx_bytes(tabs)), "book.xlsx")},
               content_type="multipart/form-data")
    assert r.status_code == 200 and b"How BotTrack reads your sheet" in r.data and b"1 of 1" in r.data
