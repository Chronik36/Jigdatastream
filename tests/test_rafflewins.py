"""Target drawing wins (rafflewins.py). Every address, name and product here is made up."""
from datetime import datetime, timezone
from email.message import EmailMessage

from jigstream import db, rafflewins
from jigstream.app import create_app


def win_email(to="fake.alias01@icloud.com", name="Testy", title="Pokémon Trading Card Game: Uno...",
              alt="", href="https://click.oe1.example.com/?u=https%3A%2F%2Fwww.target.com%2Fp%2Fpok-mon-trading-card-game-"
              "scarlet-violet-made-up-set-elite-trainer-box%2F-%2FA-12345678",
              deadline="Dec 5 at 10am CT", date="Wed, 03 Dec 2025 15:00:00 +0000", mid="<win1@example.com>",
              sender='"Target" <orders_at_oe1_target_com_abc123xyz@icloud.com>',
              subject="You were selected in the drawing!"):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Date"], msg["Message-ID"] = sender, to, subject, date, mid
    msg.set_content("plain")
    msg.add_alternative(f"""<html><body><img src="https://example.com/logo.png" alt="Target">
<p>Hi, {name}</p><p>Congrats! You were selected.</p>
<a href="{href}"><img src="https://example.com/p.jpg" alt="{alt}" width="200"></a>
<p>{title}</p><p>You have until {deadline} to complete your purchase.</p>
<a href="{href}">Shop now</a></body></html>""", subtype="html")
    return msg.as_bytes()


def test_reads_a_win_with_full_title_from_the_link():
    w = rafflewins.parse_win(win_email(title="Pokémon Trading Card Game: Scarlet &amp; Violet—Made Up..."), "me@example.com")
    assert w["account"] == "fake.alias01@icloud.com" and w["first_name"] == "Testy"
    assert w["product"] == "Pokémon Trading Card Game Scarlet Violet Made Up Set Elite Trainer Box" and w["product_full"] == 1
    assert w["tcin"] == "12345678" and w["kind"] == "ETB" and w["line"] == "Made Up Set"
    assert w["deadline_text"] == "Dec 5 at 10am CT"
    assert datetime.fromisoformat(w["deadline"]) == datetime(2025, 12, 5, 16, 0, tzinfo=timezone.utc)


def test_full_title_from_alt_text_wins():
    w = rafflewins.parse_win(win_email(title="Pokémon Trading Card Game: 30t...", href="https://example.com/x",
                                       alt="Pokémon Trading Card Game: 30th Anniversary Made Up Collection"))
    assert w["product"] == "Pokémon Trading Card Game: 30th Anniversary Made Up Collection"
    assert w["type"] == "30th Anniversary Made Up Collection"


def test_cut_short_title_is_kept_when_nothing_better():
    w = rafflewins.parse_win(win_email(href="https://example.com/x"))
    assert w["product"] == "Pokémon Trading Card Game: Uno…" and w["product_full"] == 0
    assert w["kind"] == "UNO"


def test_only_target_drawing_emails():
    assert rafflewins.parse_win(win_email(subject="Your order has shipped")) is None
    assert rafflewins.parse_win(win_email(sender="Someone <a@example.com>")) is None
    assert rafflewins.parse_win(win_email(sender='"Target" <orders_at_oe1_target_com_zz9@icloud.com>'))


def test_product_types():
    t = rafflewins.product_type
    assert t("Pokémon Trading Card Game: Scarlet & Violet—Made Up Booster Bundle") == ("Made Up", "Booster Bundle")
    assert t("Pokémon TCG: Made Up Ultra-Premium Collection") == ("Made Up", "Ultra-Premium Collection")
    assert t("Pokémon Trading Card Game: Mega Evolution Made Up Elite Trainer Box")[1] == "ETB"


def test_deadline_rolls_into_next_year_and_daylight_time():
    jan = rafflewins.parse_deadline("Jan 2 at 9am CT", datetime(2025, 12, 30, tzinfo=timezone.utc))
    assert jan.year == 2026 and jan.utcoffset().total_seconds() == -6 * 3600
    july = rafflewins.parse_deadline("Jul 2 at 1:30pm CT", datetime(2025, 6, 30, tzinfo=timezone.utc))
    assert july.utcoffset().total_seconds() == -5 * 3600 and july.hour == 13 and july.minute == 30


def test_save_keeps_bought_and_hand_type(tmp_path):
    con = db.connect(str(tmp_path / "t.db"))
    a = rafflewins.parse_win(win_email())
    b = rafflewins.parse_win(win_email(to="fake.alias02@icloud.com", mid="<win2@example.com>"))
    assert rafflewins.save(con, [a, b]) == 2
    listed = rafflewins.rows(con, now=datetime(2025, 12, 4, tzinfo=timezone.utc))
    assert [r["account"] for r in listed] == ["fake.alias01@icloud.com", "fake.alias02@icloud.com"]
    assert {r["status"] for r in listed} == {"due"}
    rafflewins.set_bought(con, listed[0]["id"])
    rafflewins.set_type(con, listed[1]["id"], "My type")
    assert rafflewins.save(con, [a, b]) == 0
    after = rafflewins.rows(con, now=datetime(2025, 12, 6, tzinfo=timezone.utc))
    assert [r["status"] for r in after] == ["bought", "missed"] and after[1]["type"] == "My type"
    csv = rafflewins.export(after)
    assert csv.splitlines()[0].startswith("Account email,First name,Product type") and ",Yes," in csv


def test_page_lists_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "app.db"))
    con = db.connect(str(tmp_path / "app.db"))
    rafflewins.save(con, [rafflewins.parse_win(win_email())])
    c = app.test_client()
    page = c.get("/raffles")
    assert page.status_code == 200 and b"fake.alias01@icloud.com" in page.data and b"To buy" in page.data
    assert b'data-win="' in page.data and b'id="rw-info"' not in page.data  # details load on tap
    wid = rafflewins.rows(con)[0]["id"]
    got = c.get(f"/raffles/{wid}/info").get_json()
    assert got["account"] == "fake.alias01@icloud.com" and got["status"]
    assert c.get("/raffles/999999/info").status_code == 404
    assert b"fake.alias01@icloud.com\t" in c.get("/raffles/export.tsv").data or b"fake.alias01@icloud.com" in c.get("/raffles/export.tsv").data
    assert c.post(f"/raffles/{wid}/bought", data={"bought": "1"}).status_code in (302, 303)
    assert rafflewins.rows(con)[0]["bought"] == 1
    csv = c.get("/raffles/export.csv")
    assert csv.status_code == 200 and b"fake.alias01@icloud.com" in csv.data


def test_grouped_by_product_deadline_and_account(tmp_path, monkeypatch):
    con = db.connect(str(tmp_path / "t.db"))
    sv = "Pokémon Trading Card Game: Scarlet &amp; Violet—Made Up..."
    rafflewins.save(con, [rafflewins.parse_win(win_email(deadline="Dec 6 at 10am CT", mid="<a@example.com>", title=sv)),
                          rafflewins.parse_win(win_email(to="fake.alias02@icloud.com", mid="<b@example.com>", title=sv)),
                          rafflewins.parse_win(win_email(to="fake.alias03@icloud.com", mid="<c@example.com>",
                                                         href="https://example.com/x", title="Made Up...",
                                                         alt="Made Up Booster Bundle"))])
    wins = rafflewins.rows(con)
    by_product = rafflewins.grouped(wins)
    assert [h for h, _, _ in by_product] == [
        "Made Up Booster Bundle", "Pokémon Trading Card Game Scarlet Violet Made Up Set Elite Trainer Box"]
    assert [w["account"] for w in by_product[1][2][0][1]] == ["fake.alias02@icloud.com", "fake.alias01@icloud.com"]
    days = rafflewins.grouped(wins, "date")
    assert [d.split(",")[0] for d, _, _ in days] == ["Purchase deadline Fri Dec 5", "Purchase deadline Sat Dec 6"]
    by_account = rafflewins.grouped(wins, "account")
    assert [a for a, _, _ in by_account] == ["fake.alias01@icloud.com", "fake.alias02@icloud.com", "fake.alias03@icloud.com"]
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "t.db"))
    page = app.test_client().get("/raffles").get_data(as_text=True)
    assert "Made Up Booster Bundle" in page and page.count('class="rp"') == 2 and "Missed" in page
    assert "Purchase deadline Fri Dec 5" in app.test_client().get("/raffles?by=date").get_data(as_text=True)


def test_compact_cards_show_product_date_status(tmp_path, monkeypatch):
    con = db.connect(str(tmp_path / "t.db"))
    rafflewins.save(con, [rafflewins.parse_win(win_email(date="Wed, 03 Dec 2031 15:00:00 +0000", mid="<f1@example.com>",
                                                         href="https://example.com/x", title="Made Up...",
                                                         alt="Made Up Elite Trainer Box")),
                          rafflewins.parse_win(win_email(to="fake.alias02@icloud.com", mid="<f2@example.com>",
                                                         href="https://example.com/x", title="Made Up...",
                                                         alt="Made Up Elite Trainer Box"))])
    ws = rafflewins.rows(con)
    assert rafflewins.summary(ws)[0::2] == ("tobuy", "1 to buy")
    monkeypatch.chdir(tmp_path)
    c = create_app(str(tmp_path / "t.db")).test_client()
    page = c.get("/raffles").get_data(as_text=True)
    assert page.count('class="rp"') == 1 and "1 to buy" in page and 'data-left="2031-12-05T10:00:00-06:00"' in page
    by_date = c.get("/raffles?by=date").get_data(as_text=True)
    assert by_date.count('data-win="') == 2 and "Purchase deadline Fri Dec 5" in by_date


def test_short_title_drops_the_tcg_start():
    assert rafflewins.short_title("Pokémon Trading Card Game: Made Up Elite Trainer Box") == "Made Up Elite Trainer Box"
    assert rafflewins.short_title("Made Up Booster Bundle") == "Made Up Booster Bundle"
    assert rafflewins.short_title("") == "" and rafflewins.short_title(None) == ""


def _order(con, to, number, date, name, status="ordered"):
    import json
    from jigstream.orderstore import Store
    Store(con)
    con.execute("INSERT INTO tracked_orders (merge_key, retailer, order_number, order_date, items, shipping_status,"
                " recipient_email) VALUES (?,?,?,?,?,?,?)",
                (f"target:{number}", "Target", number, date, json.dumps([{"name": name, "quantity": 1}]), status, to))


def test_win_matched_to_its_order_gets_full_title_and_counts_bought(tmp_path):
    con = db.connect(str(tmp_path / "t.db"))
    full = "Pokémon Trading Card Game: Unova Made Up Poster Collection"
    _order(con, "fake.alias01@icloud.com", "9000000001", "2025-12-04", full)
    _order(con, "fake.alias01@icloud.com", "9000000002", "2025-11-01", full)  # before the win: not it
    _order(con, "fake.alias02@icloud.com", "9000000003", "2025-12-04", full)  # another account: not it
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    assert rafflewins.match_orders(con) == 1
    w = rafflewins.rows(con, now=datetime(2025, 12, 4, tzinfo=timezone.utc))[0]
    assert w["order_number"] == "9000000001" and w["status"] == "bought"
    assert w["product"] == full and w["product_full"] == 1 and w["kind"] == "Poster Collection"
    # a rescan keeps the full title
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    assert rafflewins.rows(con)[0]["product"] == full
    # cancelled order: not bought any more
    con.execute("UPDATE tracked_orders SET shipping_status = 'cancelled' WHERE order_number = '9000000001'")
    rafflewins.match_orders(con)
    assert rafflewins.rows(con, now=datetime(2025, 12, 4, tzinfo=timezone.utc))[0]["status"] == "due"
    # unlinked by hand: stays unlinked
    rafflewins.link_order(con, w["id"], None)
    con.execute("UPDATE tracked_orders SET shipping_status = 'ordered'")
    rafflewins.match_orders(con)
    assert rafflewins.rows(con)[0]["order_id"] is None


def test_other_product_order_is_not_matched(tmp_path):
    con = db.connect(str(tmp_path / "t.db"))
    _order(con, "fake.alias01@icloud.com", "9000000004", "2025-12-04", "Made Up Phone Charger")
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    assert rafflewins.match_orders(con) == 0


def test_full_title_from_shop_now_redirects(tmp_path, monkeypatch):
    hops = {"https://click.example.com/1": (302, "https://click.example.com/2", ""),
            "https://click.example.com/2": (301, "https://www.target.com/p/pok-mon-tcg-made-up-set-booster-bundle/-/A-87654321?x=1", ""),
            "https://www.target.com/p/pok-mon-tcg-made-up-set-booster-bundle/-/A-87654321":
                (200, "", '<html><head><title>Pok&#233;mon Trading Card Game: Made Up Set Booster Bundle : Target</title></head></html>')}
    asked = []
    monkeypatch.setattr(rafflewins, "_get", lambda url, timeout=10: asked.append(url) or hops[url])
    con = db.connect(str(tmp_path / "t.db"))
    w = rafflewins.parse_win(win_email(title="Pokémon Trading Card Game: Made...", href="https://click.example.com/1"))
    assert w["product_full"] == 0 and w["shop_link"] == "https://click.example.com/1"
    rafflewins.save(con, [w])
    assert rafflewins.fill_titles(con, pause=0) == 1
    r = rafflewins.rows(con)[0]
    assert r["product"] == "Pokémon Trading Card Game: Made Up Set Booster Bundle" and r["tcin"] == "87654321"
    assert r["kind"] == "Booster Bundle"
    assert rafflewins.fill_titles(con, pause=0) == 0 and len(asked) == 3  # looked up once


def test_shop_link_never_unsubscribe():
    links = [("https://example.com/unsubscribe?u=1", "Shop now"), ("https://click.example.com/ok", "Shop now")]
    assert rafflewins.shop_link(links) == "https://click.example.com/ok"


def test_title_by_hand(tmp_path):
    con = db.connect(str(tmp_path / "t.db"))
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    wid = rafflewins.rows(con)[0]["id"]
    rafflewins.set_title(con, wid, "Made Up Elite Trainer Box")
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    r = rafflewins.rows(con)[0]
    assert r["product"] == "Made Up Elite Trainer Box" and r["kind"] == "ETB"


def _polar(mode="Win Check", draw="Won", product="1x Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection - Default",
           email="fake.alias07@icloud.com", title="Successful Checkout :tada:", ts="2025-12-06T02:11:00+00:00"):
    import json
    fields = [{"name": "Product", "value": product}, {"name": "Price", "value": "$79.99"},
              {"name": "Size", "value": "Default"}, {"name": "Site", "value": "Target"},
              {"name": "Profile", "value": "made up profile 1"}, {"name": "Mode", "value": mode},
              {"name": "Order Number", "value": "-"}, {"name": "Email", "value": email},
              {"name": "Proxy", "value": "(hidden)"}, {"name": "Auto Checkout", "value": "Off"}]
    if draw is not None:
        fields.append({"name": "Draw", "value": draw})
    return json.dumps([{"username": "Polar AIO", "embeds": [{"title": title, "fields": fields, "timestamp": ts,
                                                             "footer": {"text": "Polar AIO"}, "color": 5763719}]}])


def _checkouts_db(tmp_path):
    from jigstream.orderstore import Store
    con = db.connect(str(tmp_path / "t.db"))
    Store(con)
    return con


def test_won_win_check_is_a_raffle_win_not_a_checkout(tmp_path):
    from jigstream import parsers
    con = _checkouts_db(tmp_path)
    assert parsers.ingest(con, _polar()) == 1
    assert con.execute("SELECT COUNT(*) FROM checkouts").fetchone()[0] == 0
    w = rafflewins.rows(con)[0]
    assert w["account"] == "fake.alias07@icloud.com" and w["inbox"] == "Polar win check"
    assert w["product"] == "Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection"
    assert w["kind"] == "Premium Collection" and w["status"] == "open"
    assert parsers.ingest(con, _polar()) == 0  # the same webhook again


def test_win_check_without_won_is_dropped(tmp_path):
    from jigstream import parsers
    con = _checkouts_db(tmp_path)
    assert parsers.ingest(con, _polar(draw="Lost")) == 0
    assert parsers.ingest(con, _polar(draw="Not selected")) == 0
    assert parsers.ingest(con, _polar(draw=None, title="Win check finished")) == 0
    assert con.execute("SELECT COUNT(*) FROM checkouts").fetchone()[0] == 0
    assert rafflewins.rows(con) == []


def test_real_checkout_still_goes_to_drops_and_marks_the_win_bought(tmp_path):
    from jigstream import parsers
    con = _checkouts_db(tmp_path)
    parsers.ingest(con, _polar())
    assert parsers.ingest(con, _polar(mode="Fast", draw=None, ts="2025-12-06T15:00:00+00:00")) == 1
    assert con.execute("SELECT COUNT(*) FROM checkouts WHERE status = 'success'").fetchone()[0] == 1
    assert rafflewins.match_checkouts(con) == 1
    w = rafflewins.rows(con)[0]
    assert w["status"] == "bought" and w["checkout_bot"] == "Polar"


def test_webhook_win_not_doubled_with_the_email_win(tmp_path):
    from jigstream import parsers
    con = _checkouts_db(tmp_path)
    rafflewins.save(con, [rafflewins.parse_win(win_email(to="fake.alias07@icloud.com", href="https://example.com/x",
                                                         title="Pokémon Trading Card Game: Made Up Heavy...",
                                                         alt="Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection"))])
    assert parsers.ingest(con, _polar()) == 0
    assert len(rafflewins.rows(con)) == 1


def test_win_checks_already_on_drops_are_moved(tmp_path, monkeypatch):
    import json
    from jigstream import parsers
    con = _checkouts_db(tmp_path)
    for text, fp in ((_polar(), "a"), (_polar(draw="Lost", email="fake.alias08@icloud.com"), "b")):
        embed = json.loads(text)[0]["embeds"][0]
        con.execute("INSERT INTO checkouts (fingerprint, bot, status, product, email, ts, raw) VALUES (?,?,?,?,?,?,?)",
                    (fp, "Polar", "success", "x", "y", embed["timestamp"],
                     json.dumps({"payload_username": "Polar AIO", "embed": embed})))
    parsers.ingest(con, _polar(mode="Fast", draw=None, product="Made Up Phone Charger"))
    assert rafflewins.take_win_checks(con) == (1, 2)
    assert [r["product"] for r in con.execute("SELECT product FROM checkouts")] == ["Made Up Phone Charger"]
    assert [w["account"] for w in rafflewins.rows(con)] == ["fake.alias07@icloud.com"]
    monkeypatch.chdir(tmp_path)
    assert create_app(str(tmp_path / "t.db")).test_client().get("/drop").status_code == 200


def test_first_page_takes_win_checks_off_everything(tmp_path, monkeypatch):
    import json
    con = _checkouts_db(tmp_path)
    embed = json.loads(_polar())[0]["embeds"][0]
    con.execute("INSERT INTO checkouts (fingerprint, bot, status, product, profile, site, email, ts, raw)"
                " VALUES (?,?,?,?,?,?,?,?,?)", ("a", "Polar", "success", "x", "made up profile 1", "Target",
                                                "fake.alias07@icloud.com", embed["timestamp"],
                                                json.dumps({"payload_username": "Polar AIO", "embed": embed})))
    con.execute("INSERT INTO checkout_verdicts VALUES (1, 'good', '2025-12-06')")
    monkeypatch.chdir(tmp_path)
    c = create_app(str(tmp_path / "t.db")).test_client()
    assert c.get("/proxies").status_code == 200  # any page first
    assert con.execute("SELECT COUNT(*) FROM checkouts").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM checkout_verdicts").fetchone()[0] == 0
    assert [w["account"] for w in rafflewins.rows(con)] == ["fake.alias07@icloud.com"]


def test_order_cancelled_only_by_a_win_check_opens_again(tmp_path):
    import json
    con = _checkouts_db(tmp_path)
    embed = json.loads(_polar(draw="Lost"))[0]["embeds"][0]
    embed["fields"].append({"name": "Cancel Reason", "value": "Made up"})  # read as a decline by older builds
    con.execute("INSERT INTO checkouts (fingerprint, bot, status, reason, site, email, ts, raw) VALUES (?,?,?,?,?,?,?,?)",
                ("a", "Polar", "decline", "Made up", "Target", "fake.alias07@icloud.com", embed["timestamp"],
                 json.dumps({"payload_username": "Polar AIO", "embed": embed})))
    _order(con, "fake.alias07@icloud.com", "9000000009", "2025-12-06", "Made Up Thing", status="cancelled")
    con.execute("UPDATE tracked_orders SET cancel_why = ? WHERE order_number = '9000000009'", (json.dumps(["Polar decline"]),))
    _order(con, "fake.alias08@icloud.com", "9000000010", "2025-12-06", "Made Up Other", status="cancelled")
    con.execute("UPDATE tracked_orders SET cancel_why = ? WHERE order_number = '9000000010'", (json.dumps(["cancel email"]),))
    assert rafflewins.take_win_checks(con) == (0, 1)
    got = dict(con.execute("SELECT order_number, shipping_status FROM tracked_orders").fetchall())
    assert got == {"9000000009": "ordered", "9000000010": "cancelled"}


MD_PRODUCT = ("- 1x [Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection]"
              "(https://www.target.com/p/made-up-heavy-hitters/-/A-12345678) - Default")


def test_win_check_product_in_markdown_is_read_as_its_title(tmp_path):
    assert rafflewins.bot_product(MD_PRODUCT, "Default") == (
        "Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection",
        "https://www.target.com/p/made-up-heavy-hitters/-/A-12345678")
    from jigstream import parsers
    con = _checkouts_db(tmp_path)
    assert parsers.ingest(con, _polar(product=MD_PRODUCT)) == 1
    [w] = rafflewins.rows(con)
    assert w["product"] == "Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection"
    assert w["tcin"] == "12345678" and w["product_full"] == 1


def test_win_checks_join_target_emails_wins(tmp_path, monkeypatch):
    con = _checkouts_db(tmp_path)
    rafflewins.save(con, [rafflewins.parse_win(win_email(to="fake.alias07@icloud.com", mid="<e1@example.com>",
                                                         date="Sat, 06 Dec 2025 02:00:00 +0000", href="https://example.com/x",
                                                         deadline="Dec 7 at 10am CT",
                                                         title="Made Up Heavy Hitters Premium...",
                                                         alt="Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection"))])
    # saved by an older build with the bot's markdown line as the title: one for an account Target emailed, one it didn't
    for n, acct in ((1, "fake.alias07@icloud.com"), (2, "fake.alias08@icloud.com")):
        con.execute("INSERT INTO raffle_wins (message_id, account, inbox, product, received) VALUES (?,?,?,?,?)",
                    (f"<win-check:old{n}>", acct, "Polar AIO win check", MD_PRODUCT, "2025-12-06T02:11:00+00:00"))
    rafflewins.repair_win_check_titles(con)
    ws = {w["account"]: w for w in rafflewins.rows(con)}
    assert len(ws) == 2 and ws["fake.alias07@icloud.com"]["inbox"] != "Polar AIO win check"  # Target's own email kept
    other = ws["fake.alias08@icloud.com"]
    assert other["product"] == "Pokémon Trading Card Game: Made Up Heavy Hitters Premium Collection"
    assert other["tcin"] == "12345678" and other["deadline"] == ws["fake.alias07@icloud.com"]["deadline"]  # same drawing
    assert len({h for h in rafflewins.products(list(ws.values())).values()}) == 1  # one card


def test_scan_inbox_closes_the_connection(monkeypatch):
    """Scan used to crash with "_close() missing 1 required positional argument: 'b'" because the
    date helper shadowed mail._close. A fake inbox with one made-up win must scan and log out."""
    raw = win_email()

    class FakeImap:
        logged_out = False

        def select(self, folder, readonly=True):
            return ("OK", [b"1"])

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return ("OK", [b"1"])
            return ("OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"])

        def logout(self):
            FakeImap.logged_out = True

    imap = FakeImap()
    monkeypatch.setattr(rafflewins, "connect", lambda *a, **k: imap)
    monkeypatch.setattr(rafflewins, "folders", lambda i, c: [("[Gmail]/All Mail", "all")])
    monkeypatch.setattr(rafflewins, "is_gmail", lambda i: True)
    wins = rafflewins.scan_inbox({}, "fake.person@example.com", "not-a-password")
    assert len(wins) == 1
    assert FakeImap.logged_out


def _order_mail(store, mid, date, to, status, order_date):
    from jigstream.mail import Email
    email = Email(mid, '"Target" <orders_at_oe_target_com_madeup@icloud.com>', "Your order", date, "", "me@example.com",
                  to=to)
    store.record_email(email, "order")
    store.save(email, {
        "kind": "order", "retailer": "Target", "order_number": "9000000077", "order_date": order_date,
        "items": [{"name": "Pokémon Trading Card Game: Unova Made Up Premium Collection", "quantity": 1}],
        "total": 49.99, "currency": "USD", "shipping_address": None, "tracking_number": None, "tracking_url": None,
        "carrier": None, "shipping_status": status, "estimated_delivery": None, "recipient_email": to})


def test_win_bought_when_the_shipped_email_was_read_before_the_confirmation(tmp_path):
    """Sync reads the newest mail first: the shipped email (12 days after the drawing) makes the order, then the
    confirmation from inside the purchase window is read. The order keeps the earliest day, so the win is bought."""
    from jigstream.orderstore import Store
    con = db.connect(str(tmp_path / "t.db"))
    store = Store(con)
    _order_mail(store, "<ship@x>", "2025-12-16T06:08:00+00:00", "fake.alias01@icloud.com", "shipped", "2025-12-16")
    _order_mail(store, "<conf@x>", "2025-12-04T13:32:00+00:00", "fake.alias01@icloud.com", "ordered", "2025-12-04")
    assert con.execute("SELECT order_date FROM tracked_orders").fetchone()[0] == "2025-12-04"
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    assert rafflewins.match_orders(con) == 1
    assert rafflewins.rows(con, now=datetime(2025, 12, 4, tzinfo=timezone.utc))[0]["status"] == "bought"


def test_old_orders_get_the_day_of_their_earliest_email(tmp_path):
    import json
    from jigstream import orderstore
    con = db.connect(str(tmp_path / "t.db"))
    orderstore.Store(con)
    con.execute("DELETE FROM store_fixes WHERE name = 'earliest_order_dates'")
    for mid, day in (("<a@x>", "2025-12-04T13:00:00+00:00"), ("<b@x>", "2025-12-16T06:00:00+00:00")):
        con.execute("INSERT INTO emails (message_id, date, kind) VALUES (?, ?, 'order')", (mid, day))
    con.execute("INSERT INTO tracked_orders (merge_key, retailer, order_date, message_ids) VALUES"
                " ('target:1', 'Target', '2025-12-16', ?)", (json.dumps(["<b@x>", "<a@x>"]),))
    orderstore._earliest_order_dates(con)
    assert con.execute("SELECT order_date FROM tracked_orders").fetchone()[0] == "2025-12-04"


def test_hide_my_email_forwarded_by_another_gmail_keeps_the_alias():
    """iCloud Hide My Email -> a second Gmail -> this one: To is the store account, not the forwarding Gmail."""
    import email as email_lib
    from email import policy
    from jigstream.mail import original_recipients
    raw = (b"Delivered-To: me@example.com\r\nX-Forwarded-For: other.inbox@example.com me@example.com\r\n"
           b"Delivered-To: other.inbox@example.com\r\nTo: Hide My Email <fake.alias01@icloud.com>\r\n"
           b"From: Target <orders_at_oe1_target_com_madeup@icloud.com>\r\nSubject: Thanks\r\n\r\nhi")
    msg = email_lib.message_from_bytes(raw, policy=policy.default)
    assert original_recipients(msg).split(", ")[0] == "fake.alias01@icloud.com"


def test_orders_sent_to_a_forwarding_inbox_get_the_store_account_back(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from jigstream import mail, orderstore
    con = db.connect(str(tmp_path / "t.db"))
    orderstore.Store(con)
    for n, (to, mid) in enumerate((("other.inbox@example.com", "<a@x>"), ("other.inbox@example.com", "<b@x>"),
                                   ("fake.alias09@icloud.com", "<c@x>"))):
        con.execute("INSERT INTO tracked_orders (merge_key, retailer, account, recipient_email, message_ids)"
                    " VALUES (?, 'Target', 'me@example.com', ?, ?)", (f"target:{n}", to, json.dumps([mid])))
    seen = {"<a@x>": "fake.alias01@icloud.com, other.inbox@example.com, me@example.com",
            "<b@x>": "other.inbox@example.com, me@example.com",  # really sent to that inbox: kept
            "<c@x>": "fake.alias09@icloud.com, me@example.com"}
    asked = []
    monkeypatch.setattr(mail, "recipients_by_message_id",
                        lambda config, a, p, ids: (asked.extend(ids) or [(i, seen.get(i)) for i in ids]))
    config = SimpleNamespace(accounts=[("me@example.com", "pw"), ("other.inbox@example.com", "pw")])
    assert orderstore.repair_recipients(con, config) == 1
    got = [r[0] for r in con.execute("SELECT recipient_email FROM tracked_orders ORDER BY id")]
    assert got == ["fake.alias01@icloud.com", "other.inbox@example.com", "fake.alias09@icloud.com"]
    assert sorted(asked) == ["<a@x>", "<b@x>", "<c@x>"]
    asked.clear()
    orderstore.repair_recipients(con, config)  # each order is checked once
    assert asked == []


def test_card_with_wins_to_buy_still_counts_the_bought_ones():
    ws = [{"status": "due", "deadline": "2031-12-05T16:00:00+00:00"}, {"status": "bought", "deadline": "2025-12-05"},
          {"status": "bought", "deadline": "2025-12-05"}, {"status": "missed", "deadline": "2025-12-05"}]
    assert rafflewins.summary(ws)[0::2] == ("tobuy", "1 to buy · 2 bought")


def test_bought_win_shows_how_far_its_order_got_and_links_the_carrier(tmp_path, monkeypatch):
    con = db.connect(str(tmp_path / "t.db"))
    full = "Pokémon Trading Card Game: Unova Made Up Poster Collection"
    _order(con, "fake.alias01@icloud.com", "9000000001", "2025-12-04", full)
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    rafflewins.match_orders(con)
    w = rafflewins.rows(con)[0]
    assert w["stage"] == "Ordered" and w["track"] is None
    # the order ships later: the win follows the order as it is now, without another match
    con.execute("UPDATE tracked_orders SET shipping_status='in_transit', tracking_number='1Z999AA10123456784', carrier='UPS'")
    w = rafflewins.rows(con)[0]
    assert w["stage"] == "In transit" and w["track"] == "https://www.ups.com/track?tracknum=1Z999AA10123456784"
    assert rafflewins.summary([w])[2] == "In transit"
    monkeypatch.chdir(tmp_path)
    c = create_app(str(tmp_path / "t.db")).test_client()
    page = c.get("/raffles?by=date").get_data(as_text=True)
    assert 'data-track="https://www.ups.com/track?tracknum=1Z999AA10123456784"' in page and "In transit ↗" in page
    got = c.get(f"/raffles/{w['id']}/info").get_json()
    assert got["stage"] == "In transit" and got["tracking_number"] == "1Z999AA10123456784" and got["track"].startswith("https://www.ups.com/")
    con.execute("UPDATE tracked_orders SET shipping_status='delivered'")
    w2 = dict(rafflewins.rows(con)[0])
    assert w2["stage"] == "Delivered" and rafflewins.summary([w2, dict(w2)])[2] == "All 2 delivered"


def test_bought_by_hand_without_an_order_just_says_bought(tmp_path):
    con = db.connect(str(tmp_path / "t.db"))
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    rafflewins.set_bought(con, rafflewins.rows(con)[0]["id"])
    w = rafflewins.rows(con)[0]
    assert w["status"] == "bought" and w["stage"] == "" and w["track"] is None and rafflewins.summary([w])[2] == "Bought"


def test_bought_wins_grouped_by_base_address(tmp_path, monkeypatch):
    from jigstream import bases
    con = db.connect(str(tmp_path / "t.db"))
    full = "Pokémon Trading Card Game: Unova Made Up Poster Collection"
    _order(con, "fake.alias01@icloud.com", "9000000001", "2025-12-04", full)
    _order(con, "fake.alias02@icloud.com", "9000000002", "2025-12-04", full)
    _order(con, "fake.alias03@icloud.com", "9000000003", "2025-11-01", "Made Up Older Thing")  # older order, same account
    con.execute("UPDATE tracked_orders SET shipping_address = '123 Main St Apt 4, Austin, TX 78701' WHERE order_number = '9000000001'")
    con.execute("UPDATE tracked_orders SET shipping_address = '9 Oak Ave, Dallas, TX 75201' WHERE order_number = '9000000002'")
    con.execute("UPDATE tracked_orders SET shipping_address = 'QZ 123 Main Street, Austin, TX 78701' WHERE order_number = '9000000003'")
    assert bases.save(con, {"name": "Home", "line1": "123 Main St", "city": "Austin", "state": "TX", "zip": "78701"}) == ""
    rafflewins.save(con, [rafflewins.parse_win(win_email(to=f"fake.alias0{i}@icloud.com", mid=f"<win{i}@example.com>", href="https://example.com/x"))
                          for i in (1, 2, 3)])
    rafflewins.match_orders(con)
    w3 = next(w for w in rafflewins.rows(con) if w["account"] == "fake.alias03@icloud.com")
    rafflewins.set_bought(con, w3["id"])  # ticked by hand: its account's other order says where it goes
    wins = rafflewins.rows(con, show="bought")
    assert len(wins) == 3
    groups = rafflewins.by_base(con, wins)
    assert [g[0] for g in groups] == ["Home", "Not matched to a base"]
    home = {w["account"] for _, ws in groups[0][2] for w in ws}
    assert home == {"fake.alias01@icloud.com", "fake.alias03@icloud.com"}
    monkeypatch.chdir(tmp_path)
    page = create_app(str(tmp_path / "t.db")).test_client().get("/raffles?show=bought&by=base").get_data(as_text=True)
    assert "Home · 2 wins" in page and "Not matched to a base · 1 win" in page and "By base address" in page


def test_by_base_without_bases_points_to_the_bases_page(tmp_path, monkeypatch):
    con = db.connect(str(tmp_path / "t.db"))
    rafflewins.save(con, [rafflewins.parse_win(win_email(href="https://example.com/x"))])
    monkeypatch.chdir(tmp_path)
    page = create_app(str(tmp_path / "t.db")).test_client().get("/raffles?by=base").get_data(as_text=True)
    assert 'href="/bases"' in page and "Not matched to a base" in page


def test_by_base_shows_orders_with_no_win_and_how_many_arrived(tmp_path, monkeypatch):
    from jigstream import bases
    con = db.connect(str(tmp_path / "t.db"))
    full = "Pokémon Trading Card Game: Unova Made Up Poster Collection"
    _order(con, "fake.alias01@icloud.com", "9000000001", "2025-12-04", full, status="delivered")
    _order(con, "fake.alias02@icloud.com", "9000000002", "2025-12-04", full, status="shipped")
    _order(con, "fake.alias09@outlook.example", "9000000009", "2025-12-04", full)  # its win email never read
    _order(con, "fake.alias08@outlook.example", "9000000008", "2025-12-04", full, status="cancelled")  # cancelled: left out
    _order(con, "fake.alias07@outlook.example", "9000000007", "2025-10-01", full)  # long before the drawing: not this one
    _order(con, "fake.alias06@outlook.example", "9000000006", "2025-12-04", "Made Up Other Thing")  # another product
    con.execute("UPDATE tracked_orders SET shipping_address = '123 Main St, Austin, TX 78701'")
    assert bases.save(con, {"name": "Home", "line1": "123 Main St", "city": "Austin", "state": "TX", "zip": "78701"}) == ""
    rafflewins.save(con, [rafflewins.parse_win(win_email(to=f"fake.alias0{i}@icloud.com", mid=f"<win{i}@example.com>",
                                                          href="https://example.com/x")) for i in (1, 2)])
    rafflewins.match_orders(con)
    wins = rafflewins.rows(con, show="bought")
    stray = rafflewins.stray_orders(con, wins)
    assert [o["order_number"] for o in stray] == ["9000000009"]
    [(name, _, [(prod, ws)])] = rafflewins.by_base(con, wins, stray)
    assert name == "Home" and len(ws) == 3
    assert rafflewins.summary(ws)[2] == "All 2 bought · 1 delivered · 1 with no win"
    monkeypatch.chdir(tmp_path)
    page = create_app(str(tmp_path / "t.db")).test_client().get("/raffles?show=bought&by=base").get_data(as_text=True)
    assert "Home · 2 wins · 1 order with no win" in page and "No win" in page
    assert "/review?src=order&amp;name=" in page or "/review?src=order&name=" in page


def test_orders_saved_under_a_catch_all_forward_get_the_hide_my_email_alias_back(tmp_path, monkeypatch):
    """Hide My Email forwards to a catch-all address on your own domain, which forwards on to the synced Gmail:
    X-Forwarded-For names the catch-all, To keeps the alias the store account uses."""
    import json
    from email.message import EmailMessage
    from types import SimpleNamespace
    from jigstream import mail, orderstore
    msg = EmailMessage()
    msg["To"] = "Hide My Email <fake-alias.0x@icloud.com>"
    msg["X-Forwarded-For"] = "made.up@catchall.example me@example.com"
    msg["Delivered-To"] = "me@example.com"
    assert mail.original_recipients(msg).split(", ")[0] == "fake-alias.0x@icloud.com"
    con = db.connect(str(tmp_path / "t.db"))
    orderstore.Store(con)
    # saved before To came first, and already checked once by the inbox-only repair
    con.execute("INSERT INTO tracked_orders (merge_key, retailer, account, recipient_email, message_ids, recipient_checked)"
                " VALUES ('target:1', 'Target', 'me@example.com', 'made.up@catchall.example', ?, 1)", (json.dumps(["<d@x>"]),))
    monkeypatch.setattr(mail, "recipients_by_message_id",
                        lambda config, a, p, ids: [(i, mail.original_recipients(msg)) for i in ids])
    config = SimpleNamespace(accounts=[("me@example.com", "pw")])
    assert orderstore.repair_recipients(con, config) == 1
    assert con.execute("SELECT recipient_email FROM tracked_orders").fetchone()[0] == "fake-alias.0x@icloud.com"
    assert orderstore.repair_recipients(con, config) == 0
