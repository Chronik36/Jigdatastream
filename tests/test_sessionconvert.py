import io
import json

from jigstream import sessionconvert
from jigstream.app import create_app

VALOR = {
    "site": "Target",
    "accounts": {
        "a1": {"id": "s1", "email": "Old@Example.com", "password": "pw1"},
        "a2": {"email": "new@example.com", "password": "pw2"},
    },
    "sessions": {
        "s1": {"cookies": {"www.target.com": [{"Name": "accessToken", "Value": "AT"}, {"Name": "extra", "Value": "x"},
                                              {"Name": "accessToken", "Value": "dupe"}]}},
        "a2": {"cookies": {".target.com": [{"Name": "visitorId", "Value": "V"}]}},
    },
}
REF = {"polarExport": {"accounts": [{"id": "icebox-11111", "username": "old@example.com"}]}}


def test_converts_and_reuses_ids_from_a_polar_export():
    text, n = sessionconvert.convert_bytes(json.dumps(VALOR).encode(), "Group A", False, json.dumps(REF).encode())
    out = json.loads(text)["polarExport"]
    assert n == 2 and out["accountGroup"] == "Group A" and out["kind"] == "accounts"
    old, new = out["accounts"]
    assert old["id"] == "icebox-11111" and old["cookie"] == "accessToken=AT; extra=x" and old["password"] == "pw1"
    assert new["id"].startswith("icebox-") and new["id"] != "icebox-11111" and new["cookie"] == "visitorId=V"
    assert new["type"] == "Target" and new["accountGroup"] == "Group A"


def test_core_cookies_only():
    text, _ = sessionconvert.convert_bytes(json.dumps(VALOR).encode(), core_only=True)
    assert json.loads(text)["polarExport"]["accounts"][0]["cookie"] == "accessToken=AT"


def test_bad_files_say_why():
    for raw, word in [(b"not json", "JSON"), (b"{}", "No accounts")]:
        try:
            sessionconvert.convert_bytes(raw)
            raise AssertionError("should fail")
        except sessionconvert.BadFile as e:
            assert word in str(e)


def test_cli_matches_session_converter(tmp_path):
    src, dst = tmp_path / "valor.json", tmp_path / "polar.json"
    src.write_text(json.dumps(VALOR))
    assert sessionconvert.convert_file(src, dst, "G", True, None) == 2
    assert json.loads(dst.read_text())["polarExport"]["accountGroup"] == "G"


def test_page_converts_and_downloads(tmp_path, caplog):
    app = create_app(db_path=str(tmp_path / "t.db"))
    c = app.test_client()
    assert "Valor → Polar" in c.get("/convert").get_data(as_text=True)
    r = c.post("/convert", data={"group": "My Group", "core": "1",
                                 "valor": (io.BytesIO(json.dumps(VALOR).encode()), "valor.json")},
               content_type="multipart/form-data")
    # The form sends the window to a link that gives the file to a plain GET, the way the Mac window saves it.
    assert r.status_code == 303 and r.headers["Location"].startswith("/download/")
    link = r.headers["Location"]
    r = c.get(link)
    assert c.get(link).data == r.data  # fetched again (the save dialog does), same file
    assert c.get("/download/nope").status_code == 404
    assert r.status_code == 200 and 'filename="polar-My-Group-2-accounts.json"' in r.headers["Content-Disposition"]
    assert json.loads(r.data)["polarExport"]["accounts"][0]["cookie"] == "accessToken=AT"
    assert r.mimetype == "application/octet-stream"  # the Mac window saves it instead of showing it as text
    assert "pw1" not in caplog.text and "AT" not in caplog.text.replace("ATTEMPT", "")
    r = c.post("/convert", data={"valor": (io.BytesIO(b"{}"), "v.json")}, content_type="multipart/form-data")
    assert r.status_code == 302
