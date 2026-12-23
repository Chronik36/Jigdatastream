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


def _gone(con, oid):
    return Store(con).order(oid) is None


def test_marking_one_order_takes_it_out_and_its_mine_brings_it_back(tmp_path, monkeypatch):
    # jacob 2026-12-22: Not my order takes the order out of BotTrack, not just out of the numbers.
    app, con = _app(tmp_path, monkeypatch)
    mine = _order(con, 1, total=40.0)
    theirs = _order(con, 2, total=60.0)
    c = app.test_client()
    r = c.post(f"/orders/{theirs}/for-other", data={"who": "Sam Example", "scope": "order"})
    assert r.status_code in (302, 303)
    assert _gone(con, theirs)
    stats = Store(con).stats()
    assert stats["order_count"] == 1 and stats["order_total"] == 40.0
    s = overview.summary(con, "2026")
    assert s["orders"] == 1 and s["spend"] == 40.0
    assert sales.month_numbers(con, "2026-11")["bought"] == 40.0
    assert [h["order_id"] for h in market.held(con)] == [mine]
    page = c.get("/others").get_data(as_text=True)
    assert "It's mine" in page and "1002" in page
    removed = others.removed(con)[0]
    assert removed["who"] == "Sam Example"
    c.post(f"/others/{removed['id']}/mine")
    assert Store(con).stats()["order_count"] == 2
    back = [o for o in Store(con).orders() if o["order_number"] == "1002"][0]
    assert not back["for_other"] and back["for_other_manual"] == 1
    others.apply(con)  # the rules can't take it away again
    assert Store(con).order(back["id"])


def test_account_and_profile_rules_take_every_order_out(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    a = _order(con, 1, recipient_email="friend.one@gmail.com")
    b = _order(con, 2, recipient_email="friendone+drop@gmail.com")  # same Gmail inbox: dots and +tags don't matter
    p = _order(con, 3, profile_name="Made Up Profile")
    _order(con, 4)
    c = app.test_client()
    c.post(f"/orders/{a}/for-other", data={"who": "Alex", "scope": "email"})
    assert _gone(con, a) and _gone(con, b)
    c.post(f"/orders/{p}/for-other", data={"who": "", "scope": "profile"})
    assert _gone(con, p)
    assert Store(con).stats()["order_count"] == 1
    # A new order to that account later leaves as soon as Orders opens.
    later = _order(con, 5, recipient_email="Friend.One@gmail.com")
    c.get("/orders?day=all")
    assert _gone(con, later)
    page = c.get("/others").get_data(as_text=True)
    assert "Alex" in page and "friendone@gmail.com" in page and "Made Up Profile" in page
    assert {r["who"] for r in others.removed(con)} == {"Alex", others.SOMEONE}


def test_not_my_order_from_any_status_picker(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    mine = _order(con, 1, total=40.0)
    theirs = _order(con, 2, total=60.0)
    c = app.test_client()
    page = c.get("/orders?day=all").get_data(as_text=True)
    assert 'value="not_mine"' in page  # the tap-to-fix status picker on every page
    assert 'value="not_mine"' in c.get("/tracking").get_data(as_text=True)
    c.post(f"/orders/{theirs}/label", data={"status": "not_mine", "back": "1"})
    assert _gone(con, theirs)
    assert Store(con).stats()["order_total"] == 40.0
    assert mine


def test_not_my_checkout_on_drops(tmp_path, monkeypatch):
    from jigstream import drop, stuck
    app, con = _app(tmp_path, monkeypatch)
    for i, profile in enumerate(("P1", "P2")):
        con.execute("INSERT INTO checkouts (fingerprint, bot, status, site, product, profile, ts) VALUES (?,?,?,?,?,?,?)",
                    (f"f{i}", "Bot", "success", "Shop", "Made Up Box", profile, "2026-11-20T10:00:00+00:00"))
    con.commit()
    ids = [r[0] for r in con.execute("SELECT id FROM checkouts ORDER BY id")]
    assert drop.report(con)["tally"]["tries"] == 2
    c = app.test_client()
    day = drop.rows(con)[0]["day"]
    assert 'value="not_mine"' in c.get(f"/drop?site=Shop&day={day}").get_data(as_text=True)
    c.post(f"/drop/{ids[1]}/verdict", data={"verdict": "not_mine"})
    assert drop.report(con)["tally"]["tries"] == 1
    assert stuck.counts(stuck.cross_reference(con))["all"] == 1
    assert "not mine" in c.get(f"/drop?site=Shop&day={day}").get_data(as_text=True)
    c.post(f"/drop/{ids[1]}/verdict", data={"verdict": "mine"})
    assert drop.report(con)["tally"]["tries"] == 2


def test_not_my_win_takes_its_order_along(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    rafflewins.save(con, [rafflewins.parse_win(win_email(to="fake.alias07@icloud.com"))])
    wid = rafflewins.rows(con)[0]["id"]
    o = _order(con, 1, recipient_email="fake.alias07@icloud.com")
    c = app.test_client()
    c.post(f"/raffles/{wid}/mine", data={"mine": "0"}, headers={"X-Requested-With": "fetch"})
    assert rafflewins.rows(con)[0]["for_other"] == others.SOMEONE
    con.execute("UPDATE raffle_wins SET order_id = ?, order_by_hand = 1 WHERE id = ?", (o, wid))  # matched to its order later
    con.commit()
    others.apply(con)
    assert _gone(con, o)
    assert rafflewins.rows(con)[0]["order_id"] is None
    assert "Not mine" in c.get("/raffles").get_data(as_text=True)


def test_raffle_wins_on_someone_elses_account_carry_the_tag(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    rafflewins.save(con, [rafflewins.parse_win(win_email(to="fake.friend@icloud.com"))])
    o = _order(con, 1, recipient_email="fake.friend@icloud.com")
    c = app.test_client()
    r = c.post("/others/rule", data={"kind": "email", "value": "fake.friend@icloud.com", "who": "Jo"},
               headers={"X-Requested-With": "fetch"})
    assert r.get_json()["ok"] and r.get_json()["changed"] == 1
    assert _gone(con, o)
    assert rafflewins.rows(con)[0]["for_other"] == "Jo"
    page = c.get("/raffles").get_data(as_text=True)
    assert "For Jo" in page and "show=others" in page  # older account marks still work
    assert "fake.friend@icloud.com" in c.get("/raffles?show=others").get_data(as_text=True)


def test_drop_day_spend_skips_orders_for_others():
    from jigstream import dropdays
    rows = [{"id": 1, "order_date": "2026-11-20", "total": 10.0, "shipping_status": "ordered", "retailer": "Shop"},
            {"id": 2, "order_date": "2026-11-20", "total": 90.0, "shipping_status": "ordered", "retailer": "Shop",
             "for_other": "Kim"}]
    day = dropdays.by_day(rows)[0]
    assert day["spend"] == 10.0
