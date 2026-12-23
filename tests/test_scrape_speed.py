"""Fewer emails reach the model, and the ones that do get the rules' findings (made-up values only)."""
import threading
import time
from unittest import mock

from jigstream import db, extract as X, mail as M, sync
from jigstream.config import Config
from jigstream.mail import Email
from jigstream.orderstore import Store


def email(subject, body, sender="Target <alias1@icloud.com>", mid=None):
    return Email(mid or f"<{subject}-{sender}@x>", sender, subject, "2026-12-01T10:00:00+00:00", body, "me@gmail.com")


class Counting:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def chat_json(self, system, user, **kw):
        self.asked.append(user)
        return dict(self.answer) if isinstance(self.answer, dict) else self.answer(user)


AD = "Save 10% on a qualifying purchase for joining. Total savings up to $25.00. Unsubscribe"


def test_same_ad_through_many_aliases_reads_once_per_sync():
    store = Store(db.connect(":memory:"))
    # An ad that happens to look like a receipt ("receipt" wording) reaches the model once, then never again.
    body = "Your digital receipt perks: $5.00 off. Unsubscribe"
    ads = [email("Save 10% today", body, sender=f"Target <alias{i}@icloud.com>") for i in range(5)]
    llm = Counting({"kind": "other"})
    counts = sync.run_sync(Config(), store, emails=ads, llm=llm, log=lambda *a, **k: None)
    assert len(llm.asked) == 1
    assert counts["other"] == 1 and counts["skipped"] == 4
    # Copies that name an order number are each read: they aren't the same email.
    llm.asked.clear()
    orders = [email("Save 10% today", body + f" Order #QZ{i}2345", sender=f"Target <b{i}@icloud.com>")
              for i in range(2)]
    sync.run_sync(Config(), store, emails=orders, llm=llm, log=lambda *a, **k: None)
    assert len(llm.asked) == 2


def test_no_proof_of_purchase_skips_the_model():
    store = Store(db.connect(":memory:"))
    llm = Counting({"kind": "other"})
    counts = sync.run_sync(Config(), store, emails=[email("Deals inside", AD)], llm=llm, log=lambda *a, **k: None)
    assert llm.asked == [] and counts["skipped"] == 1
    # A renewal bill with no receipt wording still goes.
    renewal = email("Your plan renewed", "Monthly plan $30.00 charged", sender="Proxyco <billing@proxy.example>")
    sync.run_sync(Config(), store, emails=[renewal], llm=llm, log=lambda *a, **k: None)
    assert len(llm.asked) == 1


def test_shipping_notice_for_a_known_order_skips_the_model():
    store = Store(db.connect(":memory:"))
    first = email("Order confirmed", "Order #QZ12345 Thanks for your order. Total $40.00",
                  sender="Shop <orders@shop.example>")
    llm = Counting({"kind": "order", "retailer": "Shop", "order_number": "QZ12345", "total": 40,
                    "items": [{"name": "Plush", "quantity": 1, "price": 40}], "shipping_status": "ordered"})
    sync.run_sync(Config(), store, emails=[first], llm=llm, log=lambda *a, **k: None)
    shipped = email("Your order has shipped", "Order #QZ12345 is on its way. UPS tracking 1Z999AA10123456784",
                    sender="Shop <ship@shop.example>")
    sync.run_sync(Config(), store, emails=[shipped], llm=llm, log=lambda *a, **k: None)
    assert len(llm.asked) == 1
    (order,) = store.orders()
    assert order["shipping_status"] == "shipped" and order["tracking_number"] == "1Z999AA10123456784"
    assert order["items"][0]["name"] == "Plush" and order["total"] == 40


def test_shipping_notice_for_an_unknown_order_still_goes_to_the_model():
    store = Store(db.connect(":memory:"))
    shipped = email("Your order has shipped", "Order #QZ99999 is on its way. UPS tracking 1Z999AA10123456784",
                    sender="Shop <ship@shop.example>")
    assert sync.shipping_update(shipped, store) is None
    cancelled = email("Your order was cancelled", "Order #QZ99999 has been cancelled", sender="Shop <s@shop.example>")
    assert sync.shipping_update(cancelled, store) is None


def test_header_skip_leaves_quiet_senders_undownloaded_but_not_hand_labelled_ones():
    store = Store(db.connect(":memory:"))
    store.db.execute("INSERT INTO inbox_labels (message_id, label) VALUES ('<mine@x>', 'other')")
    skip = sync.header_skip(store, {"news@shop.example"})
    assert skip("<a@x>", "Shop <news@shop.example>", "New arrivals this week")
    assert not skip("<b@x>", "Shop <news@shop.example>", "Your order has shipped")
    assert not skip("<mine@x>", "Shop <news@shop.example>", "New arrivals this week")
    assert not skip("<c@x>", "Other <hi@other.example>", "New arrivals this week")
    assert skip("<d@x>", "Me <me@gmail.com>", "BotTrack logs (build 200)")


def test_ahead_reads_in_the_background_and_passes_errors_on():
    seen = []

    def slow():
        for i in range(3):
            seen.append(threading.current_thread().name)
            yield i
        raise RuntimeError("network dropped")
    got = []
    try:
        for x in sync.ahead(slow()):
            got.append(x)
    except RuntimeError as e:
        assert "network" in str(e)
    else:
        raise AssertionError("the error should reach the reader")
    assert got == [0, 1, 2] and set(seen) == {"email-download"}


def test_ahead_stops_the_download_when_the_reader_stops():
    closed = []

    def endless():
        try:
            i = 0
            while True:
                yield i
                i += 1
        finally:
            closed.append(True)
    it = sync.ahead(endless(), n=2)
    assert next(it) == 0
    it.close()
    for _ in range(50):
        if closed:
            break
        time.sleep(0.05)
    assert closed


def test_fetch_emails_reads_headers_first_and_skips_bodies():
    raw = {b"1": ("<ad@x>", "Shop <news@shop.example>", "Weekend sale"),
           b"2": ("<ord@x>", "Shop <orders@shop.example>", "Order confirmed")}

    class Imap:
        def __init__(self, *a, **k):
            self.bodies = []

        def login(self, a, p):
            return "OK", []

        def list(self):
            return "OK", []

        def select(self, folder, readonly=True):
            self.spam = "Spam" in folder
            return "OK", []

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"" if self.spam else b"1 2"]
            uids, what = args
            if "HEADER.FIELDS" in what:
                data = []
                for u in uids.split(b","):
                    mid, frm, subj = raw[u]
                    head = f"Message-ID: {mid}\r\nFrom: {frm}\r\nSubject: {subj}\r\n\r\n".encode()
                    data += [(b"%s (UID %s BODY[HEADER] {40}" % (u, u), head), b")"]
                return "OK", data
            self.bodies.append(uids)
            mid, frm, subj = raw[uids]
            return "OK", [(b"1 (BODY[] {9}", f"Message-ID: {mid}\r\nFrom: {frm}\r\nSubject: {subj}\r\n\r\n"
                                              f"Order #QZ1 total $5.00\r\n".encode())]

        def logout(self):
            pass
    imap = {}
    with mock.patch.object(M.imaplib, "IMAP4_SSL", lambda host, timeout=None: imap.setdefault("i", Imap())):
        got = list(M.fetch_emails(Config(), "me@gmail.com", "pw", days=30,
                                  skip_head=lambda mid, frm, subj: "news@" in frm))
    by_id = {e.message_id: e for e in got}
    assert by_id["<ad@x>"].header_only and by_id["<ad@x>"].body == ""
    assert not by_id["<ord@x>"].header_only and "QZ1" in by_id["<ord@x>"].body
    assert imap["i"].bodies == [b"2"]


def test_a_big_mailbox_gives_its_first_email_without_reading_every_header_first():
    """A whole-mailbox backfill of 100,000 emails used to read every header before the first email (half an hour
    with the dashboard stuck); now headers come 100 at a time, and the steps before the first email are shown."""
    n = 1000

    class Imap:
        def __init__(self, *a, **k):
            self.header_fetches = 0

        def login(self, a, p):
            return "OK", []

        def list(self):
            return "OK", []

        def select(self, folder, readonly=True):
            self.spam = "Spam" in folder
            return "OK", []

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"" if self.spam else b" ".join(str(i).encode() for i in range(1, n + 1))]
            uids, what = args
            data = []
            for u in uids.split(b","):
                head = f"Message-ID: <m{u.decode()}@x>\r\nFrom: Shop <news@shop.example>\r\nSubject: Sale\r\n\r\n"
                if "SUBJECT" in what:
                    self.header_fetches += 1
                data += [(b"%s (UID %s BODY[HEADER] {40}" % (u, u), head.encode()), b")"]
            return "OK", data

        def logout(self):
            pass
    imap, steps = {}, []
    with mock.patch.object(M.imaplib, "IMAP4_SSL", lambda host, timeout=None: imap.setdefault("i", Imap())):
        it = M.fetch_emails(Config(), "me@gmail.com", "pw", days=None, skip_head=lambda *a: True,
                            on_step=steps.append)
        first = next(it)
        assert first.header_only
        assert imap["i"].header_fetches == M.CHUNK  # only the first chunk, not all 1,000
        assert any(s.startswith("Searching") for s in steps)
        assert any("checked" in s for s in steps)
        assert len([first] + list(it)) == n
    assert imap["i"].header_fetches == n


def test_sync_shows_what_its_doing_before_the_first_email(tmp_path, monkeypatch):
    seen = []

    def fake_fetch(config, address, password, days, skip_ids, on_total, skip_head=None, on_step=None):
        on_step("Finding new emails in [Gmail]/All Mail: 0 of 100,000 checked")
        on_total(0)
        return iter(())
    monkeypatch.setattr(sync, "fetch_emails", fake_fetch)
    config = Config()
    config.accounts = [("me@gmail.com", "pw")]
    sync.run_sync(config, Store(db.connect(str(tmp_path / "t.db"))), llm=Counting({}), log=lambda *a, **k: None,
                  progress=seen.append)
    assert seen[0].startswith("Inbox 1 of 1 (me@gmail.com): signing in")
    assert "Inbox 1 of 1 (me@gmail.com): Finding new emails in [Gmail]/All Mail: 0 of 100,000 checked" in seen
    assert "Inbox 1 of 1 (me@gmail.com): 0 new emails to check" in seen


RECEIPT = """Thanks for your order!
Order number: QZ-778899
Plush Toy 1 $20.00
Subtotal $20.00
Shipping $5.00
Tax $1.65
Total $26.65"""


def test_rule_hints_go_into_the_prompt():
    llm = Counting({"kind": "order", "retailer": "Shop", "order_number": "QZ-778899", "total": 26.65,
                    "items": [{"name": "Plush Toy", "quantity": 1, "price": 20}]})
    X.extract(llm, email("Order confirmed", RECEIPT, sender="Shop <orders@shop.example>"))
    assert len(llm.asked) == 1
    assert "order number QZ-778899" in llm.asked[0] and "total 26.65" in llm.asked[0]


def test_disagreeing_with_the_rules_gets_one_more_look():
    answers = iter([{"kind": "order", "retailer": "Shop", "order_number": "QZ-778899", "total": 20.0},
                    {"kind": "order", "retailer": "Shop", "order_number": "QZ-778899", "total": 26.65}])
    llm = Counting(lambda user: next(answers))
    result = X.extract(llm, email("Order confirmed", RECEIPT, sender="Shop <orders@shop.example>"))
    assert len(llm.asked) == 2 and "add up to 26.65" in llm.asked[1]
    assert result["total"] == 26.65
