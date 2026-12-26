"""Search everywhere (search.py). Every name, address and number here is made up."""
import json

from jigstream import db, rafflewins, search, storeaccounts
from jigstream.app import create_app
from jigstream.orderstore import Store


def _app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "s.db"))
    con = Store(db.connect(str(tmp_path / "s.db"))).db
    rafflewins.setup(con)
    storeaccounts.ensure(con)
    return app, con


def _order(con, n, **kw):
    fields = dict(merge_key=f"shop:{n}", retailer="Target", order_number=f"9{n}0012345", order_date="2026-11-20",
                  items=json.dumps([{"name": f"Made Up Mystery Box {n}", "quantity": 1}]), total=50.0,
                  shipping_status="shipped", message_ids="[]", account="me@example.com",
                  tracking_number=f"1ZFAKE00000000000{n}", shipping_address="1 Example Way, Faketown, ZZ 00000")
    fields.update(kw)
    cur = con.execute(f"INSERT INTO tracked_orders ({', '.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                      list(fields.values()))
    return cur.lastrowid


def _find(c, q):
    r = c.get("/search/find", query_string={"q": q})
    assert r.status_code == 200
    return {g["name"]: g["items"] for g in r.get_json()["groups"]}


def test_pages_and_settings_are_found_by_name_or_by_the_words_people_use(tmp_path, monkeypatch):
    app, _ = _app(tmp_path, monkeypatch)
    c = app.test_client()
    got = _find(c, "raffle")["Pages & settings"]
    assert got[0]["url"] == "/raffles"
    assert _find(c, "subscriptions")["Pages & settings"][0]["url"] == "/expenses/recurring"
    assert any(p["url"] == "/setup#storage" for p in _find(c, "disk space")["Pages & settings"])
    assert _find(c, "") == {}


def test_orders_match_on_number_product_or_tracking_and_never_show_the_address(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    oid = _order(con, 1)
    _order(con, 2, retailer="Walmart", items=json.dumps([{"name": "Other Made Up Thing"}]), tracking_number="")
    c = app.test_client()
    for q in ("910012345", "mystery box", "1zfake000000000001"):
        orders = _find(c, q)["Orders"]
        assert [o["id"] for o in orders] == [oid], q
    hit = _find(c, "faketown")["Orders"][0]
    assert hit["hit"] == "ship-to address" and "Faketown" not in json.dumps(hit)
    assert hit["status"] == "In transit" and hit["title"] == "Made Up Mystery Box 1"
    # every word has to be there, in any field
    assert "Orders" not in _find(c, "walmart mystery")


def test_wins_expenses_accounts_and_profiles_open_their_pages(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    con.execute("INSERT INTO raffle_wins (message_id, account, product, received) VALUES ('m1', 'w@example.com',"
                " 'Made Up Elite Box', '2026-12-01')")
    con.execute("INSERT INTO expenses (message_id, vendor, category, amount, date) VALUES ('e1', 'FakeProxy Co',"
                " 'proxy', 25.5, '2026-11-02')")
    con.execute("INSERT INTO store_accounts (site, email, status) VALUES ('Target', 'acct1@example.com', 'active')")
    con.execute("INSERT INTO profiles (name, first_name, email, ship_city) VALUES ('Fake Profile 1', 'Sam',"
                " 'p1@example.com', 'Faketown')")
    c = app.test_client()
    win = _find(c, "elite")["Raffle wins"][0]
    assert win["url"].startswith("/raffles?win=") and win["status"] == "To buy"
    exp = _find(c, "fakeproxy")["Expenses"][0]
    assert exp["url"].startswith("/expenses/ledger?open=") and exp["status"] == "$25.50"
    acct = _find(c, "acct1")["Accounts"][0]
    assert acct["url"] == "/accounts?q=acct1%40example.com" and acct["hit"] == "email"
    prof = _find(c, "faketown")["Profiles"][0]
    assert prof["url"] == "/profiles?edit=Fake%20Profile%201" and prof["hit"] == "city"
    # the pages open what was picked
    assert c.get(exp["url"]).status_code == 200 and b'id="exp-' in c.get(exp["url"]).data
    assert c.get(win["url"]).status_code == 200


def test_like_wildcards_are_plain_text():
    con = db.connect(":memory:")
    Store(con)
    _order(con, 1)
    assert search.orders(con, ["%"]) == [] and search.orders(con, ["_"]) == []


def test_phone_does_not_list_mac_only_pages():
    assert not any(p["url"].startswith(("/setup", "/logs", "/convert")) for p in search.pages("setup logs", on_phone=True))
    assert any(p["url"] == "/m/app" for p in search.pages("phone app", on_phone=True))
    assert not any(p["url"] == "/m/app" for p in search.pages("phone app", on_phone=False))


def test_phone_search_finds_send_logs():
    assert any(p["url"] == "/logs/send" for p in search.pages("send logs", on_phone=True))
    assert not any(p["url"] == "/logs" for p in search.pages("logs", on_phone=True))


def test_every_page_shows_the_search_button(tmp_path, monkeypatch):
    app, _ = _app(tmp_path, monkeypatch)
    html = app.test_client().get("/orders").data
    assert b"data-open-search" in html and b'id="btsearch"' in html


def test_many_orders_end_with_a_link_to_the_filtered_orders_page(tmp_path, monkeypatch):
    app, con = _app(tmp_path, monkeypatch)
    for n in range(search.LIMIT + 2):
        _order(con, n)
    orders = _find(app.test_client(), "mystery")["Orders"]
    assert len(orders) == search.LIMIT + 1 and orders[-1] == {"kind": "more", "title": "See every match on Orders",
                                                             "sub": "", "status": "", "hit": "", "url": "/orders?q=mystery"}


def test_page_words_match_from_their_start():
    assert [p["url"] for p in search.pages("sto")][:2] == ["/setup#storage", "/stock"]
    assert search.pages("orage") == []
