import os
import re

from jigstream import accountkeys, db, keyrequests
from jigstream.app import create_app


class FakeSMTP:
    sent = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, *a):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


class Config:
    imap_host = "imap.gmail.com"

    def __init__(self, accounts):
        self.accounts = accounts


def _body(msg):
    return msg.get_content()


def test_ask_allow_and_the_key_arrives(tmp_path, monkeypatch):
    private, public = accountkeys.new_signing_key()
    pub = tmp_path / "pub.txt"
    pub.write_text(public)
    monkeypatch.setattr(accountkeys, "PUBLIC_FILE", pub)
    monkeypatch.setattr(accountkeys, "revoked_ids", lambda *a: set())
    monkeypatch.setenv("BOTTRACK_SIGNING_KEY", private)
    monkeypatch.chdir(tmp_path)
    FakeSMTP.sent = []

    # the friend asks from their Gmail
    keyrequests.ask("Friend@gmail.com", "pw", "Mike", "from the Discord", "120", to="dev@gmail.com", smtp=FakeSMTP())
    ask = FakeSMTP.sent[-1]
    assert ask["To"] == "dev@gmail.com" and keyrequests.ASK_SUBJECT in ask["Subject"]

    # jacob's computer finds it (twice: still one request)
    inbox = [("friend@gmail.com", ask["Subject"], _body(ask))]
    con = db.connect(str(tmp_path / "d.db"))
    dev = Config([("dev@gmail.com", "devpw")])
    assert keyrequests.note_requests(con, dev, search_fn=lambda *a, **k: inbox) == 1
    assert keyrequests.note_requests(con, dev, search_fn=lambda *a, **k: inbox) == 0
    (row,) = keyrequests.waiting(con)
    assert row["name"] == "Mike" and row["note"] == "from the Discord" and row["inbox"] == "dev@gmail.com"

    # Allow emails the key from jacob's Gmail
    key = keyrequests.allow(con, dev, "friend@gmail.com", smtp=FakeSMTP())
    sent = FakeSMTP.sent[-1]
    assert sent["To"] == "friend@gmail.com" and sent["From"] == "dev@gmail.com" and key in _body(sent)
    assert not keyrequests.waiting(con)
    assert con.execute("SELECT email FROM license_keys").fetchone()[0] == "friend@gmail.com"

    # the friend's copy picks it up; a key for someone else, or a forged one, doesn't open it
    monkeypatch.delenv("BOTTRACK_SIGNING_KEY")
    other, _ = accountkeys.issue(private, "someone@gmail.com")
    forged, _ = accountkeys.issue(accountkeys.new_signing_key()[0], "friend@gmail.com")
    friend = Config([("friend@gmail.com", "pw")])
    assert keyrequests.look_for_key(friend, search_fn=lambda *a, **k: [("x@y", "", other + "\n" + forged)]) is None
    mail = [("dev@gmail.com", keyrequests.KEY_SUBJECT, _body(sent))]
    assert keyrequests.look_for_key(friend, search_fn=lambda *a, **k: mail) == key
    assert os.environ["BOTTRACK_KEY"] == key
    assert accountkeys.status(["friend@gmail.com"])["open"]

    # asking again later (a lost key) puts them back on the list
    again = inbox[0][2].replace(row["asked_at"], "2999-01-01T00:00:00+00:00")
    assert keyrequests.note_requests(con, dev, search_fn=lambda *a, **k: [("friend@gmail.com", "", again)]) == 1
    assert keyrequests.waiting(con)


def test_the_key_screen_offers_a_request(tmp_path, monkeypatch):
    private, public = accountkeys.new_signing_key()
    pub = tmp_path / "pub.txt"
    pub.write_text(public)
    monkeypatch.setattr(accountkeys, "PUBLIC_FILE", pub)
    monkeypatch.setattr(accountkeys, "revoked_ids", lambda *a: set())
    for k in ("BOTTRACK_KEY", "BOTTRACK_KEY_GRACE", "BOTTRACK_SIGNING_KEY", "BOTTRACK_KEY_ASKED", "GMAIL_ADDRESS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GMAIL_ACCOUNTS", "me@gmail.com:abcdabcdabcdabcd")
    monkeypatch.setenv("BOTTRACK_LOGS_TO", "dev@gmail.com")
    monkeypatch.chdir(tmp_path)
    asked = []
    monkeypatch.setattr(keyrequests, "ask", lambda *a, **k: asked.append(a))
    c = create_app(str(tmp_path / "a.db")).test_client()
    assert "Request access" in c.get("/activate").get_data(as_text=True)
    c.post("/activate/request", data={"address": "me@gmail.com", "name": "Me"})
    assert asked and asked[0][0] == "me@gmail.com"
    html = c.get("/activate").get_data(as_text=True)
    assert "Waiting for your key" in html
    monkeypatch.setattr(keyrequests, "look_for_key", lambda config: None)
    assert c.get("/activate/check?now=1").get_json() == {"open": False}
    assert c.get("/orders").status_code == 302


def test_requests_show_on_the_keys_page(tmp_path, monkeypatch):
    private, public = accountkeys.new_signing_key()
    pub = tmp_path / "pub.txt"
    pub.write_text(public)
    monkeypatch.setattr(accountkeys, "PUBLIC_FILE", pub)
    monkeypatch.setattr(accountkeys, "revoked_ids", lambda *a: set())
    monkeypatch.setenv("BOTTRACK_SIGNING_KEY", private)
    monkeypatch.chdir(tmp_path)
    app = create_app(str(tmp_path / "k.db"))
    con = db.connect(str(tmp_path / "k.db"))
    con.executescript(keyrequests.SCHEMA)
    con.execute("INSERT INTO key_requests (email, name, asked_at, inbox) VALUES ('pal@gmail.com', 'Pal', '2026-10-24T10:00:00', 'dev@gmail.com')")
    con.commit()
    c = app.test_client()
    assert "1 person is asking" in c.get("/setup").get_data(as_text=True)
    html = c.get("/keys").get_data(as_text=True)
    assert "pal@gmail.com" in html and "Allow" in html
    c.post("/keys/requests/ignore", data={"email": "pal@gmail.com"})
    assert not keyrequests.waiting(con)


def test_allow_and_ignore_from_the_paired_phone(tmp_path, monkeypatch):
    from werkzeug.security import generate_password_hash
    from jigstream import mobile
    private, public = accountkeys.new_signing_key()
    pub = tmp_path / "pub.txt"
    pub.write_text(public)
    monkeypatch.setattr(accountkeys, "PUBLIC_FILE", pub)
    monkeypatch.setattr(accountkeys, "revoked_ids", lambda *a: set())
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if not k.startswith(("PHONE", "GMAIL"))})
    os.environ.update(BOTTRACK_SIGNING_KEY=private, PHONE_ACCESS="1", PHONE_EMAIL="me@example.com",
                      PHONE_PASSWORD_HASH=generate_password_hash("made up pass"))
    monkeypatch.chdir(tmp_path)
    mobile.failures.clear()
    app = create_app(str(tmp_path / "k.db"))
    con = db.connect(str(tmp_path / "k.db"))
    con.executescript(keyrequests.SCHEMA)
    for who in ("pal@example.com", "nope@example.com"):
        con.execute("INSERT INTO key_requests (email, name, asked_at, inbox) VALUES (?, 'Pal', '2026-10-24T10:00:00', 'dev@example.com')", (who,))
    con.commit()
    sent = []
    monkeypatch.setattr(keyrequests, "allow", lambda con, config, address, days=None: sent.append((address, days)))

    def phone():
        c = app.test_client()
        c.environ_base.update(REMOTE_ADDR="127.0.0.1", HTTP_CF_CONNECTING_IP="198.51.100.7")
        return c

    # not paired: nothing
    stranger = phone()
    assert stranger.get("/keys/requests").status_code == 302
    assert stranger.post("/keys/requests/allow", data={"email": "pal@example.com"}).status_code == 302 and not sent

    c = phone()
    c.get("/m/pair?k=" + os.environ["PHONE_PAIR_KEY"])
    orders = c.get("/orders").get_data(as_text=True)
    assert "2 people are asking" in orders and 'href="/keys/requests"' in orders  # the pending badge on every page
    page = c.get("/keys/requests").get_data(as_text=True)
    assert "pal@example.com" in page and "Allow" in page and "Ignore" in page
    t = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert c.post("/keys/requests/allow", data={"email": "pal@example.com"}).status_code == 400  # needs the page token
    r = c.post("/keys/requests/allow", data={"csrf": t, "email": "pal@example.com", "days": "30"})
    assert r.headers["Location"].endswith("/keys/requests") and sent == [("pal@example.com", "30")]
    c.post("/keys/requests/ignore", data={"csrf": t, "email": "nope@example.com"})
    assert [a["email"] for a in keyrequests.waiting(con)] == ["pal@example.com"]  # allow was faked above
    assert c.get("/keys").status_code == 302  # the full Account keys page stays on the Mac

    # the Mac's own window goes to its full page
    mac = app.test_client()
    assert mac.get("/keys/requests").headers["Location"].endswith("/keys#requests")

    # someone else's copy with a signing key of their own (not the one releases ship with): no requests at all
    other, _ = accountkeys.new_signing_key()
    os.environ["BOTTRACK_SIGNING_KEY"] = other
    assert not accountkeys.is_owner()
    assert c.get("/keys/requests").headers["Location"] == "/"
    assert c.post("/keys/requests/allow", data={"csrf": t, "email": "pal@example.com"}).headers["Location"] == "/"
    assert mac.get("/keys/requests").headers["Location"] == "/"
    assert len(sent) == 1


def test_phone_alert_for_new_requests_names_nobody(monkeypatch):
    import json
    from jigstream import notify
    monkeypatch.setenv("PHONE_ACCESS", "1")
    monkeypatch.setenv("PHONE_PAIR_TOPIC", "bottrack-madeuptopic")
    monkeypatch.delenv("PHONE_ALERTS", raising=False)
    got = []

    class R:
        def close(self):
            pass

    assert notify.key_requests(2, post=lambda req, timeout: got.append(json.loads(req.data)) or R())
    assert got[0]["topic"] == "bottrack-madeuptopic-alerts" and "keys" in got[0]["tags"]
    assert "@" not in got[0]["message"] and "2 people" in got[0]["message"]
    assert not notify.key_requests(0, post=lambda *a, **k: R())
