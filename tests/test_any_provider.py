"""Reading mail from servers that aren't Gmail (Outlook, Yahoo, iCloud, a custom host ...). Made-up values only."""

import json
import os
from email.message import EmailMessage

import pytest

import jigstream.app as appmod
import jigstream.mail as mail
from jigstream import mailserver, msauth
from jigstream.config import DEFAULT_QUERY, Config, plain_text


def raw(mid, subject, body="Order total $5.00"):
    e = EmailMessage()
    e["Message-ID"], e["Subject"], e["From"] = mid, subject, "shop@example.com"
    e["Date"] = "Wed, 01 Oct 2026 10:00:00 -0400"
    e.set_content(body)
    return e.as_bytes()


# A server like iCloud or Yahoo: no All Mail, mail spread over INBOX, Archive and a user folder.
BOXES = {
    '"INBOX"': {b"5": ("<in1@example.com>", "Your order shipped"), b"6": ("<in2@example.com>", "Newsletter")},
    '"Archive"': {b"3": ("<ar1@example.com>", "Receipt for your purchase")},
    '"Receipts/Stores"': {b"9": ("<rc1@example.com>", "Order confirmed")},
    '"Junk"': {b"2": ("<jk1@example.com>", "Fwd: order placed"), b"4": ("<in1@example.com>", "copy in junk")},
    '"Sent Messages"': {b"1": ("<sent@example.com>", "my reply")},
    '"Deleted Messages"': {b"8": ("<del@example.com>", "old order")},
}


class OtherIMAP:
    """A standard IMAP server: SPECIAL-USE flags, no Gmail extensions."""
    searches = []
    refuse_keywords = False
    capabilities = ("IMAP4REV1", "SPECIAL-USE", "IDLE")

    def __init__(self, host, port=None, ssl_context=None, timeout=None):
        self.host, self.folder = host, None

    def login(self, user, password):
        if password != "app-pass-1234":
            raise mail.imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Archive) "/" "Archive"',
                      b'(\\HasChildren \\Noselect) "/" "Receipts"', b'(\\HasNoChildren) "/" "Receipts/Stores"',
                      b'(\\HasNoChildren \\Junk) "/" "Junk"', b'(\\HasNoChildren \\Sent) "/" "Sent Messages"',
                      b'(\\HasNoChildren \\Trash) "/" "Deleted Messages"', b'(\\HasNoChildren \\Drafts) "/" Drafts']

    def select(self, folder, readonly):
        assert readonly
        self.folder = folder
        return ("OK", [b"1"]) if folder in BOXES else ("NO", [b"no such folder"])

    def noop(self):
        return "OK", [b""]

    def uid(self, cmd, *args):
        box = BOXES[self.folder]
        if cmd == "SEARCH":
            assert args[0] is None, "no Gmail X-GM-RAW on other servers"
            criteria = args[1]
            self.searches.append((self.folder, criteria))
            if self.refuse_keywords and ("TEXT" in criteria or "SUBJECT" in criteria):
                raise mail.imaplib.IMAP4.error("SEARCH command error: BAD [Too many search terms]")
            if criteria.startswith("HEADER Message-ID"):
                wanted = criteria.split(" ", 2)[2].strip('"')
                return "OK", [b" ".join(u for u, (m, _) in box.items() if m == wanted)]
            return "OK", [b" ".join(sorted(box, key=int))]
        uids, what = args
        if "HEADER.FIELDS" in what:
            out = []
            for i, u in enumerate(uids.split(b",")):
                mid, subject = box[u]
                hdr = (f"Message-ID: {mid}\r\nSubject: {subject}\r\nFrom: shop@example.com\r\n"
                       f"Date: Wed, 01 Oct 2026 10:00:00 -0400\r\n\r\n").encode()
                out += [(b"%d (UID %s BODY[HEADER.FIELDS (MESSAGE-ID)] {%d}" % (i + 1, u, len(hdr)), hdr), b")"]
            return "OK", out
        if b"," in uids:
            out = []
            for i, u in enumerate(uids.split(b",")):
                out += [(b"%d (UID %s BODY[] {9}" % (i + 1, u), raw(*box[u])), b")"]
            return "OK", out
        return "OK", [(b"1 (BODY[] {9}", raw(*box[uids])), b")"]

    def logout(self):
        pass


@pytest.fixture
def other(monkeypatch):
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if not k.startswith(("MAIL_", "MS_"))})
    monkeypatch.setattr(mail.mailserver.imaplib, "IMAP4_SSL", OtherIMAP)
    OtherIMAP.searches, OtherIMAP.refuse_keywords = [], False
    mail._sessions.clear()
    mail._uid_cache.clear()
    yield OtherIMAP
    mail._sessions.clear()
    mail._uid_cache.clear()


def test_known_domains_and_country_versions():
    assert mailserver.preset_for_domain("hotmail.co.uk").provider == "outlook"
    assert mailserver.preset_for_domain("yahoo.fr").host == "imap.mail.yahoo.com"
    assert mailserver.preset_for_domain("me.com").host == "imap.mail.me.com"
    assert mailserver.preset_for_domain("example.org") is None


def test_saved_servers_round_trip(monkeypatch):
    monkeypatch.setattr(os, "environ", {})
    s = mailserver.Server("mail.example.org", 143, "starttls", "smtp.example.org", 587, "starttls", "custom")
    text = mailserver.format_servers({"Me@Example.org": s, "b@example.net": mailserver.PRESETS["yahoo"]})
    back = mailserver.parse_servers(text)
    assert back["me@example.org"] == s and back["b@example.net"] == mailserver.PRESETS["yahoo"]
    os.environ["MAIL_SERVERS"] = text
    assert mailserver.server_for(Config(), "ME@example.org") == s


def test_old_inboxes_on_unknown_domains_stay_on_gmail(monkeypatch):
    monkeypatch.setattr(os, "environ", {})
    assert mailserver.server_for(Config(), "me@example-workspace.com").provider == "gmail"  # Google Workspace
    assert mailserver.server_for(Config(), "me@outlook.com").host == "outlook.office365.com"


def test_detect_follows_mx_then_settings_list_then_guesses():
    def mx(to):
        return lambda url: json.dumps({"Answer": [{"type": 15, "data": f"10 {to}."}]}).encode()
    assert mailserver.detect("me@shop-example.com", get=mx("aspmx.l.google.com")).provider == "gmail"
    assert mailserver.detect("me@shop-example.com", get=mx("shop-example-com.mail.protection.outlook.com")
                             ).provider == "outlook"

    xml = b"""<clientConfig><emailProvider id="x"><incomingServer type="imap"><hostname>imap.mailhost.example</hostname>
    <port>993</port><socketType>SSL</socketType></incomingServer><outgoingServer type="smtp">
    <hostname>smtp.mailhost.example</hostname><port>587</port><socketType>STARTTLS</socketType></outgoingServer>
    </emailProvider></clientConfig>"""

    def ispdb(url):
        if "dns-query" in url:
            return json.dumps({"Answer": [{"type": 15, "data": "10 mx.mailhost.example."}]}).encode()
        if url.endswith("/mailhost.example"):
            return xml
        raise OSError("not listed")
    found = mailserver.detect("me@my-example.com", get=ispdb)
    assert (found.host, found.smtp_host, found.smtp_port, found.smtp_security) == \
        ("imap.mailhost.example", "smtp.mailhost.example", 587, "starttls")

    def nothing(url):
        raise OSError("offline")
    guess = mailserver.detect("me@my-example.com", get=nothing, answers=lambda h, p: h == "mail.my-example.com")
    assert guess.host == "mail.my-example.com"
    assert mailserver.detect("me@my-example.com", get=nothing, answers=lambda h, p: False) is None


def test_gmail_search_words_become_imap_search():
    q = mail.imap_criteria(DEFAULT_QUERY)
    assert q.startswith('OR SUBJECT "order" OR SUBJECT "ordered"') and 'SUBJECT "paid out"' in q and 'FROM "target"' in q
    assert "in:" not in q and "spam" not in q.lower()
    assert mail.imap_criteria("from:nike cancelled") == '(FROM "nike" TEXT "cancelled")'
    assert mail.imap_criteria('{subject:"selected in the drawing" label:raffle-wins}') == \
        'SUBJECT "selected in the drawing"'
    assert mail.imap_criteria("refund -newsletter") == '(TEXT "refund" NOT TEXT "newsletter")'
    assert mail.imap_criteria("newer_than:2d").startswith("SINCE ")
    assert mail.imap_criteria("") is None and mail.imap_criteria("in:spam") is None


def test_sync_reads_every_mail_folder_with_junk_last(other):
    config = Config()
    got = list(mail.fetch_emails(config, "me@icloud.com", "app-pass-1234", days=365))
    ids = [e.message_id for e in got]
    # INBOX, Archive, the user's own folder, then Junk; Sent and Deleted are left alone, no repeats
    assert ids == ["<in2@example.com>", "<in1@example.com>", "<ar1@example.com>", "<rc1@example.com>",
                   "<jk1@example.com>"]
    assert all(e.account == "me@icloud.com" for e in got)
    searched = [f for f, _ in other.searches]
    assert '"Sent Messages"' not in searched and '"Deleted Messages"' not in searched
    assert all("SINCE" in c and "SUBJECT" in c for _, c in other.searches)


def test_sync_falls_back_to_date_search_when_server_refuses_keywords(other):
    other.refuse_keywords = True
    got = list(mail.fetch_emails(Config(), "me@icloud.com", "app-pass-1234", days=30))
    assert len(got) == 5
    assert any(c.startswith("SINCE") and "SUBJECT" not in c for _, c in other.searches)


def test_quick_check_open_email_and_inbox_paging(other):
    config = Config()
    new = list(mail.newest_emails(config, "me@yahoo.com", "app-pass-1234", known=lambda ids: {"<in2@example.com>"}))
    assert "<in2@example.com>" not in [e.message_id for e in new] and "<jk1@example.com>" in [e.message_id for e in new]

    found = mail.fetch_by_message_id(config, "me@yahoo.com", "app-pass-1234", "<rc1@example.com>")
    assert found and found.subject == "Order confirmed"
    many = dict(mail.fetch_many(config, "me@yahoo.com", "app-pass-1234", ["<ar1@example.com>", "<nope@example.com>"]))
    assert many["<ar1@example.com>"].subject.startswith("Receipt") and many["<nope@example.com>"] is None

    first = mail.search_headers(config, "me@yahoo.com", "app-pass-1234", limit=3)
    assert [r["subject"] for r in first] == ["Newsletter", "Your order shipped", "Receipt for your purchase"]
    last = first[-1]
    more = mail.search_headers(config, "me@yahoo.com", "app-pass-1234", limit=10, after={"f": last["f"], "u": last["uid"]})
    assert [r["subject"] for r in more][:1] == ["Order confirmed"] and more[-1]["spam"] is True
    hits = mail.search_headers(config, "me@yahoo.com", "app-pass-1234", query="from:shop cancelled", limit=5)
    assert hits and any("FROM" in c for _, c in other.searches)


def test_wrong_password_says_which_provider(other):
    msg = mail.check_login(Config(), "me@yahoo.com", "nope")
    assert msg.startswith("Yahoo rejected") and "app password" in msg
    with pytest.raises(RuntimeError, match="Yahoo login failed"):
        list(mail.fetch_emails(Config(), "me@yahoo.com", "nope"))


def test_custom_server_from_the_form():
    s, problem = mailserver.from_form({"provider": "custom", "host": "mail.example.org", "security": "starttls"},
                                      "me@example.org")
    assert problem is None and (s.host, s.port, s.security) == ("mail.example.org", 143, "starttls")
    _, problem = mailserver.from_form({"provider": "custom", "host": "mail.example.org", "security": "none"},
                                      "me@example.org")
    assert "only allowed" in problem
    s, _ = mailserver.from_form({"provider": "icloud"}, "me@example.org")
    assert s.host == "imap.mail.me.com"


def test_setup_saves_each_inbox_server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items()
                                        if not k.startswith(("GMAIL", "LLM", "MAIL_", "MS_"))})
    monkeypatch.setattr(appmod, "installed_models", lambda url: [])
    checked = []
    monkeypatch.setattr(appmod, "check_login", lambda c, a, p, server=None: checked.append(server) or None)
    app = appmod.create_app(str(tmp_path / "s.db"))
    app.start_sync = lambda full=False: None
    monkeypatch.setattr(appmod, "run_sync", lambda *a, **k: {"order": 0, "botting_expense": 0, "other": 0,
                                                              "skipped": 0, "error": 0, "failed_inboxes": []})
    c = app.test_client()
    page = c.get("/setup").get_data(as_text=True)
    assert "Email inboxes" in page and "Yahoo" in page and "ms-signin" not in page

    c.post("/setup/inbox", data={"address": "me@example.org", "password": "app-pass-1234", "provider": "custom",
                                 "host": "imap.example.org"})
    c.post("/setup/inbox", data={"address": "me@ymail.com", "password": "app-pass-5678", "provider": "auto"})
    assert [s.host for s in checked] == ["imap.example.org", "imap.mail.yahoo.com"]
    saved = mailserver.parse_servers(os.environ["MAIL_SERVERS"])
    assert saved["me@example.org"].host == "imap.example.org" and saved["me@ymail.com"].provider == "yahoo"
    assert "MAIL_SERVERS=" in plain_text(tmp_path / ".env")
    assert "imap.example.org" in c.get("/setup").get_data(as_text=True)

    c.post("/setup/inbox/remove", data={"address": "me@example.org"})
    assert "me@example.org" not in mailserver.parse_servers(os.environ["MAIL_SERVERS"])


class FakeMicrosoft:
    def __init__(self):
        self.calls, self.pending = [], 1

    def __call__(self, url, fields):
        self.calls.append((url.rsplit("/", 1)[-1], fields.get("grant_type")))
        if url.endswith("/devicecode"):
            return 200, {"device_code": "dev-1", "user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/link",
                         "interval": 0, "expires_in": 900}
        if fields["grant_type"] == msauth.DEVICE_GRANT:
            if self.pending:
                self.pending -= 1
                return 400, {"error": "authorization_pending"}
            return 200, {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}
        assert fields["refresh_token"] == "rt-1"
        return 200, {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600}


def test_sign_in_with_microsoft_keeps_only_a_refresh_token(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {"MS_CLIENT_ID": "00000000-0000-0000-0000-000000000000",
                                        "BOTTRACK_SEAL_ENV": "0"})
    msauth._tokens.clear()
    ms = FakeMicrosoft()
    started = msauth.start("me@outlook.com", post=ms)
    assert started["code"] == "ABCD-1234"
    assert msauth.poll("dev-1", post=ms) == "waiting"
    assert msauth.poll("dev-1", post=ms) == "done"
    assert msauth.has_token("me@outlook.com") and "rt-1" not in (tmp_path / ".env").read_text()  # encoded, sealed when on
    assert msauth.access_token("me@outlook.com", post=ms) == "at-1"
    msauth._tokens.clear()
    assert msauth.access_token("me@outlook.com", post=ms) == "at-2"
    assert msauth._saved()["me@outlook.com"] == "rt-2"  # Microsoft's newest refresh token is kept

    class XOAuthIMAP:
        def authenticate(self, mech, answer):
            self.sent = (mech, answer(b""))
            return "OK", [b""]
    imap = XOAuthIMAP()
    mailserver.imap_login(imap, "me@outlook.com", mailserver.OAUTH_MICROSOFT)
    assert imap.sent == ("XOAUTH2", b"user=me@outlook.com\x01auth=Bearer at-2\x01\x01")
    msauth.forget("me@outlook.com")
    assert not msauth.has_token("me@outlook.com")


def test_microsoft_sign_in_needs_an_app_id(monkeypatch):
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(msauth, "client_id", lambda: "")
    with pytest.raises(msauth.NotSetUp):
        msauth.start("me@outlook.com", post=lambda u, f: (500, {}))


def fake_id_token(claims):
    import base64
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{part}.sig"


def test_signed_in_address_comes_from_the_id_token():
    assert msauth.signed_in_as({"id_token": fake_id_token({"email": "Me@Outlook.com"})}) == "me@outlook.com"
    assert msauth.signed_in_as({"id_token": fake_id_token({"preferred_username": "you@hotmail.com"})}) == "you@hotmail.com"
    assert msauth.signed_in_as({"id_token": "junk"}, "typed@live.com") == "typed@live.com"
    assert msauth.signed_in_as({}) == ""


def test_browser_sign_in_adds_the_inbox_without_typing_it(tmp_path, monkeypatch):
    import urllib.parse
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items()
                                        if not k.startswith(("GMAIL", "LLM", "MAIL_", "MS_"))})
    os.environ.update({"MS_CLIENT_ID": "00000000-0000-0000-0000-000000000000", "BOTTRACK_SEAL_ENV": "0"})
    monkeypatch.setattr(appmod, "installed_models", lambda url: [])
    checked = []
    monkeypatch.setattr(appmod, "check_login", lambda c, a, p, server=None: checked.append((a, p, server.host)) or None)
    monkeypatch.setattr(appmod, "run_sync", lambda *a, **k: {"order": 0, "botting_expense": 0, "other": 0,
                                                              "skipped": 0, "error": 0, "failed_inboxes": []})
    sent = []

    def token(url, fields):
        sent.append(fields)
        return 200, {"access_token": "at-9", "refresh_token": "rt-9", "expires_in": 3600,
                     "id_token": fake_id_token({"email": "me@outlook.com"})}
    monkeypatch.setattr(msauth, "_post", lambda url, fields, post=None: token(url, fields))
    msauth._tokens.clear()
    app = appmod.create_app(str(tmp_path / "s.db"))
    c = app.test_client()
    assert "ms-signin" in c.get("/setup").get_data(as_text=True)

    page = c.post("/setup/inbox/microsoft", data={"address": ""}, base_url="http://localhost:8765").get_data(as_text=True)
    assert "login.microsoftonline.com" in page and "Use a code" in page
    url = page.split('href="https://login.microsoftonline.com', 1)[1].split('"', 1)[0].replace("&amp;", "&")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert q["redirect_uri"] == ["http://localhost:8765/setup/inbox/microsoft/done"]
    assert q["code_challenge_method"] == ["S256"] and "openid" in q["scope"][0]
    state = q["state"][0]
    assert c.post("/setup/inbox/microsoft/check", data={"state": state}).get_json()["state"] == "waiting"

    done = c.get(f"/setup/inbox/microsoft/done?code=c-1&state={state}", base_url="http://localhost:8765")
    assert "Outlook connected" in done.get_data(as_text=True)
    assert sent[-1]["grant_type"] == "authorization_code" and sent[-1]["code_verifier"]
    assert checked == [("me@outlook.com", mailserver.OAUTH_MICROSOFT, "outlook.office365.com")]
    assert msauth.has_token("me@outlook.com") and "me@outlook.com" in os.environ["GMAIL_ACCOUNTS"]
    assert c.post("/setup/inbox/microsoft/check", data={"state": state}).get_json()["state"] == "done"
    # the same code can't be used twice
    again = c.get(f"/setup/inbox/microsoft/done?code=c-1&state={state}", base_url="http://localhost:8765")
    assert "didn't finish" in again.get_data(as_text=True)


def test_browser_sign_in_cancelled(monkeypatch):
    monkeypatch.setattr(msauth, "client_id", lambda: "00000000-0000-0000-0000-000000000000")
    started = msauth.browser_start(8765)
    with pytest.raises(RuntimeError, match="cancelled"):
        msauth.browser_finish(started["state"], "", "access_denied")
    assert msauth.browser_result(started["state"])["state"] == "failed"


def test_code_sign_in_without_an_address(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {"MS_CLIENT_ID": "00000000-0000-0000-0000-000000000000", "BOTTRACK_SEAL_ENV": "0"})

    def ms(url, fields):
        if url.endswith("/devicecode"):
            assert "openid" in fields["scope"]
            return 200, {"device_code": "dev-2", "user_code": "WXYZ-9876", "interval": 0, "expires_in": 900}
        return 200, {"access_token": "at-3", "refresh_token": "rt-3", "expires_in": 3600,
                     "id_token": fake_id_token({"preferred_username": "friend@hotmail.com"})}
    msauth.start("", post=ms)
    assert msauth.poll("dev-2", post=ms) == "done"
    assert msauth.address_for("dev-2") == "friend@hotmail.com" and msauth.has_token("friend@hotmail.com")


def test_pasting_a_microsoft_app_id_turns_the_button_on(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items()
                                        if not k.startswith(("GMAIL", "LLM", "MAIL_", "MS_"))})
    monkeypatch.setattr(appmod, "installed_models", lambda url: [])
    monkeypatch.setattr(msauth, "Path", lambda *_: tmp_path / "none")
    app = appmod.create_app(str(tmp_path / "s.db"))
    c = app.test_client()
    page = c.get("/setup").get_data(as_text=True)
    assert "ms-signin" not in page and "Have a Microsoft app ID?" in page
    c.post("/setup/microsoft-app", data={"client_id": "not-an-id"})
    assert not msauth.available()
    c.post("/setup/microsoft-app", data={"client_id": "11111111-2222-3333-4444-555555555555"})
    assert msauth.available() and "ms-signin" in c.get("/setup").get_data(as_text=True)
