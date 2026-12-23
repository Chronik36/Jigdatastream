"""Food and restaurant orders stay out of Orders. Every value here is made up."""
import unittest

from jigstream import db, inbox, resale
from jigstream.config import Config
from jigstream.extract import food_kind, food_order
from jigstream.mail import Email
from jigstream.orderstore import Store
from jigstream.sync import clean_food_orders, run_sync

DELIVERY = """Order confirmed
Your order from Sample Burger Shack is being prepared.
1x Double Cheeseburger   $9.49
1x Large Fries           $3.99
1x Lemonade              $2.49
Delivery fee $2.99
Dasher tip $4.00
Total $22.96
Visa ending in 0000"""
RESTAURANT = """Thanks for your order!
Your food will be ready for pickup at 6:30 PM.
2 Chicken Tacos  $8.00
Total $8.64"""
TAKEOUT = """Receipt for your takeout order from Example Noodle House
Ramen  $14.00
Dumplings  $7.00
Order #A1B2  Total $23.10"""
RETAIL = """Thanks for your order! Order #1234567
Mixing Bowls Set   $19.99
Kitchen Towels     $8.99
Coffee Maker       $39.99
Total $68.97
Shipping to Test Person, 1 Example St"""
SHIPPED = """Your order has shipped. Tracking 1Z999AA10123456784
Chicken Tacos plush, Pizza slice plush. Your courier tip was $0.00"""
STORE_RUN = """Your order from Example Store via a delivery app is on its way
Pokemon TCG Booster Bundle  $26.99
Burger buns  $3.00  Pizza rolls $5.00
Driver tip $3.00
Total $35.00"""

GROCERY = """Your grocery order is complete
Your shopper picked 5 items. 1 item was substituted.
Whole Milk 1 gal  $3.99
Large Eggs 12ct   $4.29
Bananas 2.1 lb @ $0.59/lb  $1.24
Sliced Cheese     $3.49
Total $14.51"""
RECEIPT = """Example Market e-receipt
Thank you for shopping with us today
BREAD 2.99  BUTTER 4.49  CEREAL 3.99  YOGURT 1.29  CHIPS 3.49
TOTAL 16.25"""


def mail(subject, body, mid=None):
    return Email(mid or f"<{subject}@x>", "Example <orders@example.test>", subject, "2026-11-20T18:00:00+00:00",
                 body, "me@example.test")


ORDER = {"kind": "order", "retailer": "Sample Burger Shack", "order_number": None, "order_date": None,
         "items": [{"name": "Double Cheeseburger", "price": 9.49}], "total": 22.96, "currency": "USD",
         "shipping_address": None, "shipping_name": None, "recipient_email": None, "tracking_number": None,
         "tracking_url": None, "carrier": None, "shipping_status": "ordered", "estimated_delivery": None}


class Never:
    def chat_json(self, *a, **k):
        raise AssertionError("food orders never reach the model")


class DetectTests(unittest.TestCase):
    def test_food_orders(self):
        for body in (DELIVERY, RESTAURANT, TAKEOUT):
            self.assertTrue(food_order(mail("Your order", body)), body[:30])

    def test_not_food(self):
        self.assertFalse(food_order(mail("Order confirmation", RETAIL)))  # kitchen things are not dinner
        self.assertFalse(food_order(mail("Shipped", SHIPPED)))  # carrier tracking: a parcel

    def test_grocery_orders(self):
        self.assertEqual(food_kind(mail("Your order", GROCERY)), "grocery")
        self.assertEqual(food_kind(mail("Receipt", RECEIPT)), "grocery")
        self.assertEqual(food_kind(mail("Your order", DELIVERY)), "food")
        self.assertIsNone(food_kind(mail("Order confirmation", RETAIL)))
        self.assertIsNone(food_kind(mail("Shipped", SHIPPED)))

    def test_label_teaches_food(self):
        self.assertIn("food", inbox.NOT_ORDER)
        self.assertIn("grocery", inbox.NOT_ORDER)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(db.connect(":memory:"))

    def test_sync_skips_food_but_keeps_resale_runs(self):
        class Llm:
            def __init__(self):
                self.calls = 0

            def chat_json(self, *a, **k):
                self.calls += 1
                return dict(ORDER, retailer="Example Store", items=[{"name": "Pokemon TCG Booster Bundle",
                                                                     "price": 26.99}], total=35.0)
        llm = Llm()
        run_sync(Config(), self.store, emails=[mail("Order confirmed", DELIVERY), mail("On its way", STORE_RUN)],
                 llm=llm)
        self.assertEqual(llm.calls, 1)  # only the resale run went to the model
        kinds = dict(self.store.db.execute("SELECT subject, kind FROM emails").fetchall())
        self.assertEqual(kinds["Order confirmed"], "skipped")

    def test_clean_existing_food_orders_once_and_put_back(self):
        food, real = mail("Order confirmed", DELIVERY), mail("Order confirmation", RETAIL)
        self.store.save(food, ORDER)
        self.store.save(real, dict(ORDER, retailer="Example Home", items=[{"name": "Mixing Bowls Set"}],
                                   total=68.97, order_number="1234567"))
        by_id = {food.message_id: food, real.message_id: real}
        self.assertEqual(clean_food_orders(Config(), self.store, opener=lambda a, m: by_id[m]), 1)
        self.assertEqual([o["retailer"] for o in self.store.orders()], ["Example Home"])
        taken = resale.ad_orders(self.store.db)
        self.assertEqual((taken[0]["retailer"], taken[0]["why"]), ("Sample Burger Shack", "food"))
        self.assertEqual(clean_food_orders(Config(), self.store, opener=lambda a, m: by_id[m]), 0)  # once
        self.assertTrue(resale.put_back(self.store.db, taken[0]["id"]))
        self.assertEqual(len(self.store.orders()), 2)
        resale.state(self.store.db, "food_cleaned_v2", "")  # a later, wider check never takes it out again
        self.store.db.execute("DELETE FROM resale_state WHERE key = 'food_cleaned_v2'")
        self.assertEqual(clean_food_orders(Config(), self.store, opener=lambda a, m: by_id[m]), 0)
        self.assertEqual(len(self.store.orders()), 2)

    def test_clean_takes_out_groceries(self):
        g = mail("Your order", GROCERY)
        self.store.save(g, dict(ORDER, retailer="Example Market", items=[{"name": "Whole Milk"}], total=14.51))
        self.assertEqual(clean_food_orders(Config(), self.store, opener=lambda a, m: g), 1)
        self.assertEqual(resale.ad_orders(self.store.db)[0]["why"], "grocery")
        self.assertEqual(self.store.orders(), [])


if __name__ == "__main__":
    unittest.main()


def test_orders_whose_items_are_all_food_stay_out():
    from jigstream.extract import food_items_only
    assert food_items_only({"items": [{"name": "Double Cheeseburger"}, {"name": "Large Fries"}, {"name": "Medium Coke"}]})
    assert not food_items_only({"items": [{"name": "Double Cheeseburger"}, {"name": "Made Up Trading Card Box"}]})
    assert not food_items_only({"items": [{"name": "Chicken Sandwich"}], "tracking_number": "1Z999AA10123456784"})
    assert not food_items_only({"items": []})


def test_restaurant_pickup_wording_with_food_items():
    from jigstream.extract import food_order
    from tests.test_orders import mail
    assert food_order(mail("Your order is ready for pickup", body="2 Spicy Chicken Sandwich, 1 Fries. Total $14.20"))
    assert not food_order(mail("Your order is ready for pickup", body="1 Made Up Booster Box. Total $54.20"))


def test_retail_items_with_food_words_stay_orders():
    from jigstream.extract import food_items_only
    for name in ("Disney Frozen Doll", "Pizza Oven", "Coffee Maker", "Made Up Chicken Plush", "Burger Squishmallow"):
        assert not food_items_only({"items": [{"name": name}]}), name
