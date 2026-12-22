"""Start fresh: clear what was read from email, keep hand work, tidy what BotTrack learned, put fixes back.
All values are made up."""
import json

from jigstream import db, fresh
from jigstream.config import Config
from jigstream.orderstore import Store
from jigstream.sync import ad_key, quiet_senders, run_sync
from tests.test_orders import FakeLLM, mail

QUIET = lambda *a, **k: None  # noqa: E731


def synced():
    store = Store(db.connect(":memory:"))
    emails = [mail("Order confirmed", body="Order number C001. Order total: $130.00"),
              mail("Whop receipt", sender="Whop <no-reply@whop.com>", body="Receipt. You paid $50.00"),
              mail("Weekly deals", body="Big sale on everything, prices from $10.00")]
    llm = FakeLLM({
        "Order confirmed": {"kind": "order", "retailer": "Nike", "order_number": "C001", "total": 130,
                            "shipping_status": "ordered"},
        "Whop receipt": {"kind": "botting_expense", "vendor": "Whop", "expense_category": "cook_group", "total": 50},
        "Weekly deals": {"kind": "other"},
    })
    run_sync(Config(), store, emails=emails, llm=llm, log=QUIET)
    return store, emails, llm


def test_clear_keeps_hand_work_and_puts_fixes_back():
    store, emails, llm = synced()
    con = store.db
    order = store.orders()[0]
    store.set_status_manually(order["id"], "delivered")
    con.execute("UPDATE tracked_orders SET total = 99.5, total_manual = 1 WHERE id = ?", (order["id"],))
    hand = store.add_order({"retailer": "Corner shop", "total": 12})
    con.commit()
    assert len(store.orders()) == 2

    summary = fresh.clear(con)
    assert summary["orders"] == 1 and summary["expenses"] == 1 and summary["carried"] == 1
    assert [o["id"] for o in store.orders()] == [hand]  # typed in by hand: stays
    assert store.expenses() == []
    assert con.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
    assert con.execute("SELECT order_id FROM labels").fetchone()[0] is None  # no link to an id used again

    run_sync(Config(), store, emails=emails, llm=llm, log=QUIET)
    back = [o for o in store.orders() if o["order_number"] == "C001"][0]
    assert back["shipping_status"] == "delivered" and back["status_manual"] == 1
    assert back["total"] == 99.5 and back["total_manual"] == 1
    assert con.execute("SELECT COUNT(*) FROM fresh_carry").fetchone()[0] == 0
    assert len(store.expenses()) == 1


def test_your_label_wins_when_read_again():
    store, emails, llm = synced()
    con = store.db
    # You said the Whop receipt isn't an order or expense (made-up example).
    con.execute("INSERT INTO inbox_labels VALUES (?,?,?,?,?,?,?,?)",
                ("<Whop receipt@x>", "me@gmail.com", "Whop", "Whop receipt", "", "other", "saved", "2026-12-01"))
    con.commit()
    fresh.clear(con)
    run_sync(Config(), store, emails=emails, llm=llm, log=QUIET)
    assert store.expenses() == []
    assert con.execute("SELECT kind FROM emails WHERE message_id = '<Whop receipt@x>'").fetchone()[0] == "other"


def test_forget_training_too():
    store, _, _ = synced()
    store.set_status_manually(store.orders()[0]["id"], "delivered")
    s = fresh.clear(store.db, forget_training=True)
    assert s["forgot"] >= 1
    assert store.db.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM fresh_carry").fetchone()[0] == 0


def _example(con, mid, subject, body, answer, at):
    prompt = f"From: Target <orders@target.com>\nSubject: {subject}\nDate: 2026-11-01\n\n{body}"
    con.execute("INSERT INTO training_examples (message_id, sender, subject, prompt, corrected, status, created_at)"
                " VALUES (?,?,?,?,?,?,?)", (mid, "Target <orders@target.com>", subject, prompt, json.dumps(answer),
                                            answer.get("shipping_status"), at))


def test_audit_finds_outdated_and_conflicting_lessons():
    store = Store(db.connect(":memory:"))
    con = store.db
    item = "You've successfully canceled an item from your order ending in 1234. The rest of your order is on its way."
    _example(con, "<a@x>", "An item was canceled", item, {"kind": "order", "shipping_status": "cancelled"}, "2026-11-01")
    _example(con, "<b@x>", "Order 555 shipped", "Your order 555 has shipped. Order total $40.00",
             {"kind": "order", "shipping_status": "ordered"}, "2026-11-01")
    _example(con, "<b@x>", "Order 555 shipped", "Your order 555 has shipped. Order total $40.00",
             {"kind": "order", "shipping_status": "in_transit"}, "2026-11-05")
    _example(con, "<c@x>", "Order 777 placed", "Thanks for your order 777. Order total $25.00",
             {"kind": "order", "shipping_status": "ordered"}, "2026-11-02")
    con.commit()
    found = {(f["table"], f["id"]): f["why"] for f in fresh.audit(con)}
    ids = {r["message_id"]: r["id"] for r in con.execute("SELECT id, message_id FROM training_examples ORDER BY id")}
    assert "item-only cancel" in found[("training_examples", 1)]
    assert "newer answer wins" in found[("training_examples", 2)]  # the older of the two for <b@x>
    assert ("training_examples", 3) not in found and ("training_examples", ids["<c@x>"]) not in found
    assert fresh.prune(con, fresh.audit(con)) == 2


def test_same_ad_through_many_forwarding_addresses_goes_quiet():
    store = Store(db.connect(":memory:"))
    for n in range(3):
        store.record_email(mail("Save 10% on a qualifying purchase", sender=f"Shop <alias{n}@icloud.com>",
                                mid=f"<ad{n}@x>"), "other")
    quiet = quiet_senders(store.db)
    assert ad_key("Shop <alias9@icloud.com>", "Save 10% on a qualifying purchase") in quiet
    assert "alias0@icloud.com" not in quiet  # each alias alone was seen once


def test_not_my_order_leaves_and_stays_out():
    from jigstream import others
    store, emails, llm = synced()
    con = store.db
    order = store.orders()[0]
    others.set_order(con, order["id"], others.SOMEONE)
    assert [o for o in store.orders() if o["order_number"] == "C001"] == []
    # A later email about the same order, and the same email read again after a fresh start: both stay out.
    shipped = mail("Your order shipped", body="Order number C001 has shipped. Order total: $130.00")
    llm.replies["Your order shipped"] = {"kind": "order", "retailer": "Nike", "order_number": "C001",
                                         "shipping_status": "shipped"}
    fresh.clear(con)
    run_sync(Config(), store, emails=emails + [shipped], llm=llm, log=QUIET)
    assert [o for o in store.orders() if o["order_number"] == "C001"] == []
    gone = others.removed(con)
    assert len(gone) == 1
    oid = others.put_back(con, gone[0]["id"])
    back = store.order(oid)
    assert back["order_number"] == "C001" and not back["for_other"]


def test_orders_to_someone_elses_account_go_out_as_they_arrive():
    from jigstream import others
    store = Store(db.connect(":memory:"))
    others.add_rule(store.db, "email", "friend@example.com", "Sam")
    e = mail("Order placed", body="Order number D002. Order total: $20.00", account="friend@example.com")
    llm = FakeLLM({"Order placed": {"kind": "order", "retailer": "Shop", "order_number": "D002", "total": 20,
                                    "recipient_email": "friend@example.com", "shipping_status": "ordered"}})
    run_sync(Config(), store, emails=[e], llm=llm, log=QUIET)
    assert store.orders() == []
    assert others.removed(store.db)[0]["who"] == "Sam"


def test_page_shows_the_plan_and_needs_the_typed_confirm(tmp_path, monkeypatch):
    from jigstream.app import create_app
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BACKUP_PASSWORD", raising=False)
    app = create_app(str(tmp_path / "f.db"))
    c = app.test_client()
    c.environ_base["REMOTE_ADDR"] = "127.0.0.1"
    page = c.get("/fresh").get_data(as_text=True)
    assert "Back up, clear and read again" in page and "Tidy what BotTrack learned" in page
    c.post("/fresh/start", data={"confirm": "nope", "password": "made-up-pw-123"})
    assert not fresh.state["running"]
    assert "Start fresh" in c.get("/setup").get_data(as_text=True)
