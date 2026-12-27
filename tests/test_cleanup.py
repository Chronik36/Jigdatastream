"""Inbox cleanup: made-up senders and emails only."""
from jigstream import cleanup, db
from jigstream.app import create_app
from jigstream.config import Config

ALL, TRASH = '"[Gmail]/All Mail"', '"[Gmail]/Trash"'


def hdr(mid, sender, subject, unsub, post=True, to="me@example.com", body=""):
    lines = [f"Message-ID: {mid}", f"From: {sender}", f"To: {to}", f"Subject: {subject}",
             "Date: Wed, 01 Oct 2026 10:00:00 -0400"]
    if unsub:
        lines.append(f"List-Unsubscribe: {unsub}")
        if post:
            lines.append("List-Unsubscribe-Post: List-Unsubscribe=One-Click")
    if body:
        lines += ["MIME-Version: 1.0", "Content-Type: text/html; charset=utf-8"]
    return ("\r\n".join(lines) + "\r\n\r\n" + body).encode()


FORWARD = ("<p>---------- Forwarded message ---------<br>From: Big Store News &lt;news@em.bigstore-example.com&gt;<br>"
           "Sent: Tuesday, September 30, 2026 9:00 AM<br>To: me@outlook-example.com<br>Subject: Holiday deals</p>"
           "<p>Big savings inside.</p><a href=\"https://click.bigstore-example.com/u?t=abc\">Unsubscribe</a>")


# uid -> (header bytes, flags)
MAIL = {
    11: (hdr("<a1@x>", "Shop Deals <deals@em.shop-example.com>", "50% off everything", "<https://lists.example.com/u/1>"), ""),
    12: (hdr("<a2@x>", "Shop Deals <deals@em.shop-example.com>", "Your order #5521 has shipped", "<https://lists.example.com/u/1>"), ""),
    13: (hdr("<a3@x>", "Shop Deals <deals@em.shop-example.com>", "Weekend picks", "<https://lists.example.com/u/1>"), "\\Flagged"),
    14: (hdr("<a4@x>", "Shop Deals <deals@em.shop-example.com>", "New arrivals", "<https://lists.example.com/u/1>"), ""),
    21: (hdr("<b1@x>", "News <news@letter-example.org>", "This week", "<mailto:leave@letter-example.org?subject=stop>", post=False), ""),
    31: (hdr("<c1@x>", "Friend <pal@example.net>", "lunch?", ""), ""),
    # Hide My Email: every alias gets its own relay sender, each with its own one-click link.
    41: (hdr("<h1@x>", "Big Store <news_at_em_bigstore-example_com_ab12cd@icloud.com>", "Top deals",
             "<https://lists.bigstore-example.com/u/alias1>", to="alias1@icloud.com"), ""),
    42: (hdr("<h2@x>", "Big Store <news_at_em_bigstore-example_com_ef34gh@icloud.com>", "Top deals",
             "<https://lists.bigstore-example.com/u/alias2>", to="alias2@icloud.com"), ""),
    # Forwarded by an Outlook rule: no list headers, the store and the link are only in the body.
    51: (hdr("<f1@x>", "Me <me@outlook.com>", "FW: Holiday deals", "", to="me@example.com", body=FORWARD), ""),
    52: (hdr("<f2@x>", "Me <me@outlook.com>", "FW: lunch photos", "", to="me@example.com", body="<p>no footer</p>"), ""),
}


class FakeIMAP:
    capabilities = ("IMAP4REV1", "MOVE", "X-GM-EXT-1")
    bt_gmail = True

    def __init__(self, box):
        self.box, self.folder, self.moves = box, None, []

    def list(self):
        return "OK", [b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"', b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"']

    def select(self, folder, readonly=True):
        self.folder = folder
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"777"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            if self.folder == TRASH:
                mid = args[1].split("rfc822msgid:")[1].strip('"')
                hits = [str(u).encode() for u, (h, _) in self.box["trash"].items() if f"<{mid}>".encode() in h]
                return "OK", [b" ".join(hits)]
            return "OK", [b" ".join(str(u).encode() for u in self.box["all"])]
        if cmd == "FETCH":
            out = []
            for u in args[0].split(b","):
                h, flags = self.box["all"][int(u)]
                if "HEADER.FIELDS" in args[1]:
                    h = h.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                out += [(b"1 (UID %s FLAGS (%s) BODY[HEADER.FIELDS] {%d}" % (u, flags.encode(), len(h)), h), b")"]
            return "OK", out
        if cmd == "MOVE":
            uids = [int(u) for u in args[0].split(b",")]
            self.moves.append((self.folder, uids, args[1]))
            src, dst = ("all", "trash") if args[1] == TRASH else ("trash", "all")
            for u in uids:
                self.box[dst][u] = self.box[src].pop(u)
            return "OK", [b""]
        raise AssertionError(cmd)

    def logout(self):
        pass


def setup_world(tmp_path, monkeypatch):
    path = str(tmp_path / "c.db")
    app = create_app(path)
    con = cleanup.ensure(db.connect(path))
    from jigstream.orderstore import Store
    Store(con)  # the emails table
    con.execute("INSERT INTO emails (message_id, account, sender, subject, kind) VALUES"
                " ('<a4@x>', 'me@example.com', 'deals@em.shop-example.com', 'New arrivals', 'order')")
    con.commit()
    box = {"all": dict(MAIL), "trash": {}}
    imaps = []

    def connect(config, address, password, timeout=30, server=None):
        imaps.append(FakeIMAP(box))
        return imaps[-1]
    monkeypatch.setattr("jigstream.mail.connect", connect)
    config = Config(accounts=[("me@example.com", "app-pass")])
    return app, con, config, box, imaps


def test_reading_unsubscribe_headers():
    assert cleanup.unsubscribe_ways("<mailto:a@b.com>, <https://x.example/u>", "List-Unsubscribe=One-Click") == \
        ("https://x.example/u", "mailto:a@b.com", True)
    assert cleanup.unsubscribe_ways("<http://x.example/u>") == ("", "", False)  # plain http is never used
    assert cleanup.domain("deals@em.shop-example.com") == "shop-example.com"
    assert cleanup.domain("a@mail.store.co.uk") == "store.co.uk"
    msg = cleanup.mailto_message("mailto:leave@letter-example.org?subject=stop", "me@example.com")
    assert (msg["To"], msg["Subject"], msg["From"]) == ("leave@letter-example.org", "stop", "me@example.com")


def test_keep_subjects():
    for s in ("Your order #123 has shipped", "Order confirmation", "You won the raffle!", "Your package is arriving today",
              "New sign-in to your account", "Refund issued"):
        assert cleanup.KEEP_SUBJECT.search(s), s
    for s in ("20% off with code SAVE", "Free shipping this weekend", "New arrivals just dropped", "Black Friday Sale"):
        assert not cleanup.KEEP_SUBJECT.search(s), s


def test_one_click_never_calls_this_computer():
    assert "public" in cleanup.one_click("https://127.0.0.1/unsub")
    assert "public" in cleanup.one_click("https://192.168.1.10/unsub")
    assert "public" in cleanup.one_click("http://example.com/unsub")


def test_scan_clean_and_bring_back(tmp_path, monkeypatch):
    app, con, config, box, imaps = setup_world(tmp_path, monkeypatch)
    assert cleanup.scan_inbox(con, config, "me@example.com", "app-pass", 180) == 8  # the friend's emails aren't lists
    rows = {r["sender"]: r for r in cleanup.senders(con, "all")}
    shop = rows["deals@em.shop-example.com"]
    assert shop["count"] == 4 and shop["cleanable"] == 1 and shop["sends_orders"] and shop["way"] == "one click"
    assert shop["reasons"] == {"about an order, account or win": 1, "starred": 1, "BotTrack saved it": 1}
    assert rows["news@letter-example.org"]["way"] == "email"
    assert "pal@example.net" not in rows

    assert cleanup.clean(con, config, "deals@em.shop-example.com") == 1
    assert imaps[-1].moves == [(ALL, [11], TRASH)]  # only the plain ad
    assert 11 not in box["all"] and 12 in box["all"]

    assert cleanup.bring_back(con, config, "deals@em.shop-example.com") == 1
    assert 11 in box["all"] and not box["trash"]


def test_unsubscribe_ways_in_order(tmp_path, monkeypatch):
    app, con, config, box, imaps = setup_world(tmp_path, monkeypatch)
    cleanup.scan_inbox(con, config, "me@example.com", "app-pass", 180)
    posted, sent = [], []
    monkeypatch.setattr(cleanup, "one_click", lambda url: posted.append(url) or "")
    monkeypatch.setattr(cleanup, "send_mailto", lambda config, link, account: sent.append((link, account)) or "")
    assert cleanup.unsubscribe(con, config, "deals@em.shop-example.com") == "unsubscribed"
    assert cleanup.unsubscribe(con, config, "news@letter-example.org") == "unsubscribed"
    assert posted == ["https://lists.example.com/u/1"]
    assert sent == [("mailto:leave@letter-example.org?subject=stop", "me@example.com")]
    assert [r["sender"] for r in cleanup.senders(con, "todo")] == ["news@em.bigstore-example.com"]
    assert cleanup.counts(con)["done"] == 2


def test_page_and_keep(tmp_path, monkeypatch):
    app, con, config, box, imaps = setup_world(tmp_path, monkeypatch)
    monkeypatch.setenv("GMAIL_ACCOUNTS", "me@example.com:app-pass")
    c = app.test_client()
    assert "Press <b>Scan</b>" in c.get("/cleanup").get_data(as_text=True)
    cleanup.scan_inbox(con, config, "me@example.com", "app-pass", 180)
    html = c.get("/cleanup").get_data(as_text=True)
    assert "Shop Deals" in html and "Sends your orders" in html and "Unsubscribe + clean up" in html
    assert c.post("/cleanup/keep", data={"sender": "news@letter-example.org"}).status_code == 302
    assert "News" not in c.get("/cleanup?show=todo").get_data(as_text=True).split('class="cl"')[1]
    assert "News" in c.get("/cleanup?show=kept").get_data(as_text=True)


def test_forwards_and_aliases_are_one_store(tmp_path, monkeypatch):
    app, con, config, box, imaps = setup_world(tmp_path, monkeypatch)
    cleanup.scan_inbox(con, config, "me@example.com", "app-pass", 180)
    rows = {r["sender"]: r for r in cleanup.senders(con, "all")}
    assert "me@outlook.com" not in rows and not any("icloud" in s for s in rows)
    big = rows["news@em.bigstore-example.com"]
    assert big["count"] == 3 and big["name"] == "Big Store"
    assert sorted(x["subscriber"] for x in big["subs"]) == ["alias1@icloud.com", "alias2@icloud.com", "me@outlook-example.com"]

    posted, visited = [], []
    monkeypatch.setattr(cleanup, "one_click", lambda url: posted.append(url) or "")
    monkeypatch.setattr(cleanup, "visit", lambda url: visited.append(url) or (False, "their page asks you to confirm"))
    assert cleanup.unsubscribe(con, config, "news@em.bigstore-example.com") == "open"
    assert sorted(posted) == ["https://lists.bigstore-example.com/u/alias1", "https://lists.bigstore-example.com/u/alias2"]
    assert visited == ["https://click.bigstore-example.com/u?t=abc"]
    big = {r["sender"]: r for r in cleanup.senders(con, "all")}["news@em.bigstore-example.com"]
    assert [x["subscriber"] for x in big["pending"]] == ["me@outlook-example.com"]
    assert "2 of 3 addresses unsubscribed" in big["note"]
    # Again: only the address still open is tried.
    posted.clear()
    monkeypatch.setattr(cleanup, "visit", lambda url: (True, ""))
    assert cleanup.unsubscribe(con, config, "news@em.bigstore-example.com") == "unsubscribed" and not posted


def test_footer_links_and_done_pages():
    html = '<a href="https://shop.example/p">Shop</a><a href="https://e.example/pref?x=1">Email preferences</a>' \
           '<a href="https://e.example/u?x=1">Unsubscribe</a>'
    assert cleanup.body_link(html) == "https://e.example/u?x=1"
    assert cleanup.body_link("", "To stop these, unsubscribe here: https://e.example/u/9 .") == "https://e.example/u/9"
    assert cleanup.body_link("<a href='https://shop.example'>Shop</a>") == ""
    assert cleanup.DONE_PAGE.search("You have been unsubscribed from Big Store emails.")
    assert cleanup.DONE_PAGE.search("You will no longer receive marketing emails")
    assert not cleanup.DONE_PAGE.search("Are you sure you want to unsubscribe? Unsubscribe")
    assert cleanup.sender_of("X <info-us_at_mail_shop_com_x1y2z3@privaterelay.appleid.com>")[0] == "info-us@mail.shop.com"
    assert cleanup.domain("news_at_em_bigstore-example_com_ab12cd@icloud.com") == "bigstore-example.com"
    assert not cleanup.visit("https://127.0.0.1/u")[0]


def test_all_ticked_takes_every_sender(tmp_path, monkeypatch):
    app, con, config, box, imaps = setup_world(tmp_path, monkeypatch)
    monkeypatch.setenv("GMAIL_ACCOUNTS", "me@example.com:app-pass")
    cleanup.scan_inbox(con, config, "me@example.com", "app-pass", 180)
    for i in range(700):  # more than any old cap
        con.execute("INSERT INTO cleanup_senders (sender, name) VALUES (?, ?)", (f"list{i}@example.org", f"List {i}"))
        con.execute("INSERT INTO cleanup_mail (account, folder, uid, message_id, sender, subject, date) VALUES"
                    " ('me@example.com', 'A', ?, ?, ?, 'Deals', '2026-10-01')", (1000 + i, f"<l{i}@x>", f"list{i}@example.org"))
    con.commit()
    got = []
    monkeypatch.setattr(cleanup, "_start", lambda fn, db_path, config, picked, *a: got.append(picked) or True)
    app.test_client().post("/cleanup/act", data={"all": "1", "show": "todo", "do": "unsub"})
    assert len(got[0]) == 703
