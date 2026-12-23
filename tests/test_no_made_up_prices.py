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
    labelled = email("Your package has shipped", ARRIVED + "\nOrder total: $43.29")
    assert normalize({"kind": "order", "retailer": "Target", "total": 43.29}, labelled)["total"] == 43.29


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
