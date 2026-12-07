"""Orders checked out for someone else (others.py). Every name, address and number here is made up."""
import json

from jigstream import db, market, others, overview, rafflewins, sales
from jigstream.app import create_app
from jigstream.orderstore import Store

from test_rafflewins import win_email


def _order(con, n, **kw):
    fields = dict(merge_key=f"shop:{n}", retailer="Target", order_number=str(1000 + n), order_date="2026-11-20",
                  items=json.dumps([{"name": f"Made Up Box {n}", "quantity": 1}]), total=50.0,
                  shipping_status="ordered", message_ids="[]", account="me@example.com",
                  recipient_email=f"alias{n}@example.com")
    fields.update(kw)
    cur = con.execute(f"INSERT INTO tracked_orders ({', '.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                      list(fields.values()))
    con.commit()
    return cur.lastrowid


def _app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "o.db"))
    con = Store(db.connect(str(tmp_path / "o.db"))).db
    others.ensure(con)
    return app, con


def test_marking_one_order_leaves_it_out_of_the_numbers(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    mine = _order(con, 1, total=40.0)
    theirs = _order(con, 2, total=60.0)
    c = app.test_client()
    r = c.post(f"/orders/{theirs}/for-other", data={"who": "Sam Example", "scope": "order"})
    assert r.status_code in (302, 303)
    o = Store(con).order(theirs)
    assert o["for_other"] == "Sam Example" and o["for_other_manual"] == 1
    stats = Store(con).stats()
    assert stats["order_count"] == 1 and stats["order_total"] == 40.0
    assert stats["others"] == 1 and stats["others_total"] == 60.0
    s = overview.summary(con, "2026")
    assert s["orders"] == 1 and s["spend"] == 40.0 and s["others"] == 1
    assert sales.month_numbers(con, "2026-11")["bought"] == 40.0
    assert [h["order_id"] for h in market.held(con)] == [mine]
    page = c.get("/orders?day=all").get_data(as_text=True)
    assert "For Sam Example" in page and "For others" in page
    listed = c.get("/orders?show=others").get_data(as_text=True)
    assert f'id="order-{theirs}"' in listed and f'id="order-{mine}"' not in listed
    spent = c.get("/orders?show=spent").get_data(as_text=True)
    assert f'id="order-{theirs}"' not in spent and f'id="order-{mine}"' in spent
    sheet = c.get(f"/orders/{theirs}/sheet").get_data(as_text=True)
    assert "For Sam Example" in sheet and 'value="mine"' in sheet
    # It's mine puts it back, and the rules can't take it away again.
    c.post(f"/orders/{theirs}/for-other", data={"scope": "mine"})
    assert Store(con).stats()["order_count"] == 2
    assert not Store(con).order(theirs)["for_other"]


def test_account_and_profile_rules_cover_every_order_and_hand_picks_win(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    a = _order(con, 1, recipient_email="friend.one@gmail.com")
    b = _order(con, 2, recipient_email="friendone+drop@gmail.com")  # same Gmail inbox: dots and +tags don't matter
    p = _order(con, 3, profile_name="Made Up Profile")
    _order(con, 4)
    c = app.test_client()
    c.post(f"/orders/{a}/for-other", data={"who": "Alex", "scope": "email"})
    assert Store(con).order(b)["for_other"] == "Alex" and not Store(con).order(b)["for_other_manual"]
    c.post(f"/orders/{p}/for-other", data={"who": "", "scope": "profile"})
    assert Store(con).order(p)["for_other"] == others.SOMEONE
    assert Store(con).stats()["order_count"] == 1
    # A new order to that account later is someone else's as soon as Orders opens.
    later = _order(con, 5, recipient_email="Friend.One@gmail.com")
    c.get("/orders?day=all")
    assert Store(con).order(later)["for_other"] == "Alex"
    # Said "it's mine" on one: the account rule leaves it alone. Automatic hands it back to the rule.
    c.post(f"/orders/{b}/for-other", data={"scope": "mine"})
    others.apply(con)
    assert not Store(con).order(b)["for_other"]
    c.post(f"/orders/{b}/for-other", data={"scope": "auto"})
    assert Store(con).order(b)["for_other"] == "Alex"
    page = c.get("/others").get_data(as_text=True)
    assert "Alex" in page and "friendone@gmail.com" in page and "Made Up Profile" in page
    # Removing the rule counts them as yours again.
    c.post("/others/rule/delete", data={"kind": "email", "value": "friendone@gmail.com"})
    assert Store(con).order(later)["for_other"] is None
    assert Store(con).order(a)["for_other"] == "Alex"  # marked on its own sheet: stays


def test_raffle_wins_on_someone_elses_account_carry_the_tag(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    rafflewins.save(con, [rafflewins.parse_win(win_email(to="fake.friend@icloud.com"))])
    o = _order(con, 1, recipient_email="fake.friend@icloud.com")
    c = app.test_client()
    r = c.post("/others/rule", data={"kind": "email", "value": "fake.friend@icloud.com", "who": "Jo"},
               headers={"X-Requested-With": "fetch"})
    assert r.get_json()["ok"] and r.get_json()["changed"] == 1
    assert Store(con).order(o)["for_other"] == "Jo"
    assert rafflewins.rows(con)[0]["for_other"] == "Jo"
    page = c.get("/raffles").get_data(as_text=True)
    assert "For Jo" in page and "show=others" in page
    assert "fake.friend@icloud.com" in c.get("/raffles?show=others").get_data(as_text=True)


def test_drop_day_spend_skips_orders_for_others():
    from jigstream import dropdays
    rows = [{"id": 1, "order_date": "2026-11-20", "total": 10.0, "shipping_status": "ordered", "retailer": "Shop"},
            {"id": 2, "order_date": "2026-11-20", "total": 90.0, "shipping_status": "ordered", "retailer": "Shop",
             "for_other": "Kim"}]
    day = dropdays.by_day(rows)[0]
    assert day["spend"] == 10.0
