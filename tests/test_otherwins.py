"""Raffle wins from any store (otherwins.py). Every address, name, store and product here is made up."""
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from jigstream import db, otherwins
from jigstream.app import create_app

PRODUCT = "MADE UP CARD GAME -THE FAKE SET- [ZZ-99] Booster Box"


def win_email(to="fake.person01@outlook.example", sender='"PREMIUM TOYS USA" <info-us@toys-shop.example>',
              subject="Congratulations! You've Been Selected for a Chance to Buy Drawing", mid="<w1@example.com>",
              date="Tue, 08 Dec 2026 21:05:00 -0500", body=None):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Date"], msg["Message-ID"] = sender, to, subject, date, mid
    msg.set_content("plain")
    msg.add_alternative(body or f"""<html><body><img src="https://example.com/logo.png" alt="PREMIUM TOYS">
<p>Dear Testy Person,</p><h1>Congratulations!</h1><p>We hope this message finds you well.</p>
<p>We're thrilled to inform you that you've been selected as a winner in our recent
<a href="https://toys-shop.example/promo/1">Chance to Buy: {PRODUCT}</a> promotion.</p>
<h2>Applicable promotion</h2><img src="https://example.com/b.png" alt="ENTER FOR A CHANCE TO BUY">
<a href="https://toys-shop.example/promo/1">Chance to Buy: {PRODUCT}</a>
<h2>Winning Results</h2><p>PURCHASE PERIOD</p><p>Dec. 8 2026 21:00 (EST) - Dec. 13 2026 23:59 (EST)</p>
<a href="https://toys-shop.example/item/1"><img src="https://example.com/p.png" alt=""></a>
<a href="https://toys-shop.example/item/1">{PRODUCT}</a>
<h2>How To Pre-Order</h2><p>STEP 1 Login Into Your Account and access the Application History.</p>
<p>*Selected potential purchasers who fail to complete their purchase between the stated date above will
automatically lose their opportunity to purchase the item.</p></body></html>""", subtype="html")
    return msg.as_bytes()


def html(text):
    return f"<html><body>{text}</body></html>"


def test_reads_a_chance_to_buy_win():
    w = otherwins.parse(win_email(), "me@gmail.example")
    assert w["verdict"] == "win" and w["verdict_by"] == "rules"
    assert w["product"] == PRODUCT
    assert w["store"] == "Premium Toys USA" and w["domain"] == "toys-shop.example"
    assert w["account"] == "fake.person01@outlook.example"
    assert datetime.fromisoformat(w["deadline"]) == datetime(2026, 12, 13, 23, 59, tzinfo=timezone(timedelta(hours=-5)))
    assert "Dec. 13 2026 23:59" in w["deadline_text"]


def test_hide_my_email_relay_gives_the_store_domain():
    w = otherwins.parse(win_email(sender='"PREMIUM TOYS USA" <info-us_at_toys-shop_example_abcd1234@icloud.com>'))
    assert w["domain"] == "toys-shop.example"


def test_each_forwarded_copy_is_its_own_win(tmp_path):
    """Seven Outlook accounts auto-forwarding the same kind of email into one Gmail: seven wins, one per account."""
    con = db.connect(tmp_path / "w.db")
    wins = [otherwins.parse(win_email(to=f"fake.person0{i}@outlook.example", mid=f"<w{i}@example.com>"), "me@gmail.example")
            for i in range(1, 8)]
    # the same email read twice (two inboxes) stays one win
    wins.append(otherwins.parse(win_email(to="fake.person01@outlook.example", mid="<w1@example.com>"), "other@gmail.example"))
    assert otherwins.save(con, wins) == 7
    groups = otherwins.grouped(otherwins.rows(con, now=datetime(2026, 12, 9, tzinfo=timezone.utc)))
    assert len(groups) == 1 and groups[0][0] == "Premium Toys USA"
    (product, ws), = groups[0][1]
    assert product == PRODUCT and len(ws) == 7 and {w["status"] for w in ws} == {"due"}


def test_inline_forward_takes_the_original_sender_and_account():
    body = html(f"""<p>---------- Forwarded message ---------<br>From: PREMIUM TOYS USA &lt;info-us@toys-shop.example&gt;<br>
Date: Tue, Dec 8, 2026 at 9:05 PM<br>Subject: Congratulations! You've Been Selected for a Chance to Buy Drawing<br>
To: &lt;fake.person05@outlook.example&gt;</p><p>you've been selected as a winner in our recent Chance to Buy: {PRODUCT} promotion.</p>""")
    w = otherwins.parse(win_email(sender="Me <me@gmail.example>", to="me@gmail.example",
                                  subject="Fwd: Congratulations! You've Been Selected for a Chance to Buy Drawing", body=body),
                        "me@gmail.example")
    assert w["account"] == "fake.person05@outlook.example" and w["domain"] == "toys-shop.example"
    assert w["product"] == PRODUCT


def test_not_wins():
    j = otherwins.judge
    assert j("Lottery results", "Unfortunately, you were not selected in this drawing.")[0] == "no"
    assert j("Thanks for entering!", "Your entry has been received for the raffle of a made up item.")[0] == "no"
    assert j("New drop", "Enter now for a chance to win a made up item! Raffle closes Friday.")[0] == "no"
    assert j("Your order shipped", "Tracking 1Z999")[0] == "no"
    assert j("You've been selected", "You've been selected for an exclusive offer on made up shoes")[0] == "no"
    assert j("Lottery results", "The results of the made up lottery are in. Log in to see them.")[0] == "unclear"
    assert j("You won!", "You won the raffle for the Made Up Sneaker. Complete your purchase by Dec 5.")[0] == "win"
    assert j("抽選結果のお知らせ", "ご当選おめでとうございます")[0] == "win"
    assert otherwins.parse(win_email(subject="Results", body=html("Unfortunately you were not selected in the drawing."))) is None


def test_target_drawings_and_bottrack_mail_are_left_out():
    assert otherwins.parse(win_email(sender='"Target" <orders_at_oe1_target_com_abc123@icloud.com>',
                                     subject="You were selected in the drawing!")) is None
    assert otherwins.parse(win_email(subject="BotTrack logs (build 1)")) is None


def test_store_names():
    s = otherwins.store_of
    assert s('"Made Up Kicks" <no-reply@kicks.example>') == "Made Up Kicks"
    assert s("noreply@mail.fakestore.example") == "Fakestore"
    assert s("\"Info\" <info@made-up-shop.example>") == "Made Up Shop"
    assert s("x@kicks.example", {"kicks.example": "Kicks Club"}) == "Kicks Club"


def test_deadlines():
    d = otherwins.deadline_of
    words, when = d("Complete your purchase by Dec 5 at 10am ET.", datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert when == datetime(2026, 12, 5, 10, 0, tzinfo=timezone(timedelta(hours=-5)))
    _, when = d("Purchase window: 2026/12/20 23:59 JST")
    assert when == datetime(2026, 12, 20, 23, 59, tzinfo=timezone(timedelta(hours=9)))
    assert d("No dates here") == ("", None)


def test_your_fixes_stay_and_teach(tmp_path):
    con = db.connect(tmp_path / "w.db")
    otherwins.save(con, [otherwins.parse(win_email(), "me@gmail.example")])
    wid = con.execute("SELECT id FROM other_wins").fetchone()[0]
    otherwins.set_store(con, wid, "Toy Club")
    otherwins.set_product(con, wid, "Made Up Box")
    otherwins.set_bought(con, wid)
    otherwins.save(con, [otherwins.parse(win_email(), "me@gmail.example")])  # a rescan
    r = con.execute("SELECT * FROM other_wins").fetchone()
    assert (r["store"], r["product"], r["bought"]) == ("Toy Club", "Made Up Box", 1)
    # the store name is used for the next email from that domain
    w2 = otherwins.parse(win_email(mid="<w9@example.com>", to="fake.person09@outlook.example"), "me@gmail.example",
                         otherwins.lessons(con))
    assert w2["store"] == "Toy Club"
    # Not a win: the same kind of email from that sender is skipped from then on
    otherwins.set_verdict(con, wid, False)
    assert otherwins.rows(con) == []
    assert otherwins.parse(win_email(mid="<w8@example.com>"), "me@gmail.example", otherwins.lessons(con)) is None


def test_unclear_goes_to_the_ai_with_examples(tmp_path):
    con = db.connect(tmp_path / "w.db")
    w = otherwins.parse(win_email(subject="Lottery results", body=html(
        "The results of the Made Up Figure lottery are in. Congratulations to everyone who took part.")))
    assert w["verdict"] == "check"

    class FakeLLM:
        asked = None

        def chat_json(self, system, user, examples=(), schema=None):
            FakeLLM.asked = (user, list(examples))
            return {"won": True, "store": "Toys", "product": "Made Up Figure"}

    otherwins.ask_ai(FakeLLM(), con, w)
    assert w["verdict"] == "win" and w["verdict_by"] == "ai" and w["product"] == "Made Up Figure"

    class Invents(FakeLLM):
        def chat_json(self, *a, **k):
            return {"won": True, "store": "", "product": "Something Not In The Email"}
    w2 = otherwins.parse(win_email(subject="Lottery results", body=html("The results of the lottery are in.")))
    otherwins.ask_ai(Invents(), con, w2)
    assert w2["product"] == ""  # the AI never supplies a name the email doesn't have


def test_matches_the_order(tmp_path):
    import json
    from jigstream.orderstore import Store
    con = db.connect(str(tmp_path / "o.db"))
    Store(con)
    con.execute("INSERT INTO tracked_orders (merge_key, retailer, order_number, order_date, items, shipping_status,"
                " recipient_email) VALUES (?,?,?,?,?,?,?)", ("toys:X1", "Premium Toys", "X1", "2026-12-10",
                json.dumps([{"name": PRODUCT, "quantity": 1}]), "ordered", "fake.person01@outlook.example"))
    otherwins.save(con, [otherwins.parse(win_email(), "me@gmail.example")])
    assert otherwins.match_orders(con) == 1
    assert otherwins.rows(con)[0]["status"] == "bought"


def test_page_and_actions(tmp_path):
    app = create_app(str(tmp_path / "p.db"))
    con = db.connect(tmp_path / "p.db")
    otherwins.save(con, [otherwins.parse(win_email(), "me@gmail.example"),
                         otherwins.parse(win_email(mid="<c1@example.com>", subject="Lottery results",
                                                   body=html("The results of the made up lottery are in.")), "me@gmail.example")])
    client = app.test_client()
    page = client.get("/raffle-wins").get_data(as_text=True)
    assert "Premium Toys USA" in page and PRODUCT in page and "To check" in page
    wid = con.execute("SELECT id FROM other_wins WHERE verdict='check'").fetchone()[0]
    assert client.post(f"/raffle-wins/{wid}/verdict", data={"won": "1"}, headers={"X-Requested-With": "x"}).status_code == 200
    assert con.execute("SELECT verdict, verdict_by FROM other_wins WHERE id=?", (wid,)).fetchone()[:] == ("win", "hand")
    client.post("/raffle-wins/store", data={"old": "Premium Toys USA", "new": "Toys"}, headers={"X-Requested-With": "x"})
    assert "Toys" in client.get("/raffle-wins").get_data(as_text=True)


def test_search_finds_page_and_wins(tmp_path):
    from jigstream import search
    con = db.connect(tmp_path / "s.db")
    otherwins.save(con, [otherwins.parse(win_email(), "me@gmail.example")])
    assert any(p["url"] == "/raffle-wins" for p in search.pages("bandai"))
    assert search.other_wins(con, ["zz-99"])[0]["url"].startswith("/raffle-wins?win=")


def test_scan_inbox_reads_and_logs_out(monkeypatch):
    raw = win_email()

    class FakeImap:
        logged_out = False
        literal = None

        def select(self, folder, readonly=True):
            return ("OK", [b"1"])

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return ("OK", [b"1"])
            return ("OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"])

        def logout(self):
            FakeImap.logged_out = True

    monkeypatch.setattr(otherwins, "connect", lambda *a, **k: FakeImap())
    monkeypatch.setattr(otherwins, "folders", lambda i, c: [("[Gmail]/All Mail", False)])
    monkeypatch.setattr(otherwins, "is_gmail", lambda i: True)
    wins = otherwins.scan_inbox({}, "me@gmail.example", "not-a-password")
    assert len(wins) == 1 and wins[0]["product"] == PRODUCT and FakeImap.logged_out
