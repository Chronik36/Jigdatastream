"""Built-in store templates: every copy sorts the big stores' order emails without a sheet. Made-up values only."""
from jigstream import accountkeys, db, mailrules, sync
from jigstream.config import Config
from jigstream.mail import Email
from jigstream.orderstore import Store


def mail(subject, sender="Target <orders@oe.target.com>", body="", mid=None):
    return Email(mid or f"<{subject}@x>", sender, subject, "2026-12-22T10:00:00+00:00", body, "me@gmail.com")


def test_store_subjects_get_the_same_answers_a_bookkeeping_sheet_gives():
    cases = {
        ("Thanks for shopping with us! Here's your order #:102000000000001.", "Target <orders@oe.target.com>"): "order",
        ("Sorry, we had to cancel order #102000000000001", "Target <orders@oe.target.com>"): "cancelled",
        ("You've successfully canceled an item from your order ending in 0001", "Target <orders@oe.target.com>"): "partial",
        ("Your order arrives today! Order #102000000000001", "Target <orders@oe.target.com>"): "shipped",
        ("Ordered: 2 items", "Amazon.com <auto-confirm@amazon.com>"): "order",
        ("Shipped: 1 item", "Amazon.com <shipment-tracking@amazon.com>"): "shipped",
        ("Delivery estimate update for your Amazon.com order #113-0000000-0000001", "x <a@amazon.com>"): "shipped",
        ("Refund on order 113-0000000-0000001", "Amazon <return@amazon.com>"): "refunded",
        ("Thanks for your order", "Walmart <help@walmart.com>"): "order",
        ("Target Circle Week is here", "Target <news@oe.target.com>"): None,  # an ad: left to the usual checks
        ("Thanks for your order", "Some Shop <hi@shop.example>"): None,  # not a store with templates
    }
    for (subject, sender), want in cases.items():
        assert mailrules.label(mail(subject, sender)) == want, subject


def test_templates_work_without_a_sheet_and_a_sheets_rule_still_wins():
    store = Store(db.connect(":memory:"))
    asked = []

    class LLM:
        def chat_json(self, system, user, **kw):
            asked.append(user)
            return {"kind": "order", "retailer": "Target", "order_number": "102000000000001", "total": 43.29,
                    "items": [{"name": "Plush Toy", "quantity": 1, "price": 39.99}], "shipping_status": "ordered"}

    confirm = mail("Thanks for shopping with us! Here's your order #:102000000000001.",
                   body="Order #102000000000001\nPlush Toy $39.99\nOrder total $43.29")
    today = mail("Your order arrives today! Order #102000000000001", body="Plush Toy $39.99")
    sync.run_sync(Config(), store, emails=[confirm, today], llm=LLM(), log=lambda *a, **k: None)
    assert len(asked) == 1  # the arrival notice joined the order without the AI, and gave no price
    (order,) = store.orders()
    assert order["total"] == 43.29 and order["shipping_status"] == "delivered"
    from jigstream.booktrain import shape
    book = sync.Book({("target.com", shape(today.subject)): "other"})
    assert sync.book_label(today, book) == "other"


def test_learn_from_a_sheet_is_only_offered_on_the_owners_copy(tmp_path, monkeypatch):
    from jigstream.app import create_app
    c = create_app(str(tmp_path / "t.db")).test_client()
    monkeypatch.setattr(accountkeys, "is_owner", lambda: False)
    assert c.get("/training/sheet").status_code == 302
    assert b"Learn from a sheet" not in c.get("/training").data
    monkeypatch.setattr(accountkeys, "is_owner", lambda: True)
    assert c.get("/training/sheet").status_code == 200
    assert b"Learn from a sheet" in c.get("/training").data
