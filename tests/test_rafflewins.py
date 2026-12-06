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
    assert page.status_code == 200 and b"fake.alias01@icloud.com" in page.data and b"Still to buy" in page.data
    wid = rafflewins.rows(con)[0]["id"]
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
    assert [d for d, _, _ in days] == ["Purchase deadline Fri Dec 5", "Purchase deadline Sat Dec 6"]
    by_account = rafflewins.grouped(wins, "account")
    assert [a for a, _, _ in by_account] == ["fake.alias01@icloud.com", "fake.alias02@icloud.com", "fake.alias03@icloud.com"]
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "t.db"))
    page = app.test_client().get("/raffles").get_data(as_text=True)
    assert "Made Up Booster Bundle" in page and "data-left=" in page and "No order yet" in page
    assert "Purchase deadline Fri Dec 5" in app.test_client().get("/raffles?by=date").get_data(as_text=True)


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
