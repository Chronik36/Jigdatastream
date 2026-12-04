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


def test_grouped_by_purchase_deadline_day(tmp_path, monkeypatch):
    con = db.connect(str(tmp_path / "t.db"))
    rafflewins.save(con, [rafflewins.parse_win(win_email(deadline="Dec 6 at 10am CT", mid="<a@example.com>")),
                          rafflewins.parse_win(win_email(to="fake.alias02@icloud.com", mid="<b@example.com>"))])
    days = rafflewins.grouped(rafflewins.rows(con))
    assert [d for d, _ in days] == ["Purchase deadline Fri Dec 5", "Purchase deadline Sat Dec 6"]
    assert days[0][1][0][0] == "fake.alias02@icloud.com"
    by_account = rafflewins.grouped(rafflewins.rows(con), "account")
    assert [a for a, _ in by_account[0][1]] == ["fake.alias01@icloud.com", "fake.alias02@icloud.com"]
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "t.db"))
    page = app.test_client().get("/raffles").get_data(as_text=True)
    assert "Purchase deadline Fri Dec 5" in page and "data-left=" in page
    assert "By account" in app.test_client().get("/raffles?by=account").get_data(as_text=True)
