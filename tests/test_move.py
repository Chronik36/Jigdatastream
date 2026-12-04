"""Move to a new computer: one locked file made on the old computer, brought in on a fresh install."""
import io
import os
import zipfile

import pytest
from cryptography.fernet import Fernet

from jigstream import accountkeys, backup, db, move, wallet
from jigstream.app import create_app

PASSWORD = "made-up move pw"
EMAIL = "someone@example.com"  # made up


def computer(tmp_path, monkeypatch, name):
    """A computer of its own: data folder, card key, Products and Stock files."""
    home = tmp_path / name
    home.mkdir()
    monkeypatch.chdir(home)
    monkeypatch.setenv("BOTTRACK_CARD_KEY_FILE", str(home / ".card-key"))
    monkeypatch.setenv("PRODUCTS_FILE", str(home / "products.json"))
    monkeypatch.setenv("STOCK_SAVED_FILE", str(home / "stock_saved.json"))
    monkeypatch.setattr(wallet, "_key", None)
    for k in ("BOTTRACK_KEY", "BOTTRACK_KEY_GRACE", "BOTTRACK_SIGNING_KEY", "GMAIL_ACCOUNTS", "GMAIL_ADDRESS",
              "FILEVAULT_ACCEPTED", "BACKUP_PASSWORD", "UI_THEME"):
        monkeypatch.delenv(k, raising=False)
    return home


def local(app):
    c = app.test_client()
    c.environ_base["REMOTE_ADDR"] = "127.0.0.1"
    return c


@pytest.fixture
def keys_on(tmp_path, monkeypatch):
    private, public = accountkeys.new_signing_key()
    f = tmp_path / "pub.txt"
    f.write_text(public)
    monkeypatch.setattr(accountkeys, "PUBLIC_FILE", f)
    monkeypatch.setattr(accountkeys, "revoked_ids", lambda *a: set())
    return private


def test_everything_moves_to_a_fresh_install_and_unlocks_it(tmp_path, monkeypatch, keys_on):
    monkeypatch.setattr(backup, "folder", lambda: tmp_path / "safety-backups")
    key, _ = accountkeys.issue(keys_on, EMAIL)

    # The old computer: a profile, settings (sealed inbox, the key, a FileVault answer), lists and a trained reader.
    old = computer(tmp_path, monkeypatch, "old")
    from jigstream.config import save_env
    save_env({"GMAIL_ACCOUNTS": f"{EMAIL}:abcdabcdabcdabcd", "BOTTRACK_KEY": key, "UI_THEME": "light",
              "FILEVAULT_ACCEPTED": "1"})
    (old / "products.json").write_text('{"products": ["made-up item"]}')
    (old / "stock_saved.json").write_text('[{"sku": "000000"}]')
    (old / "models/adapters/emails-1").mkdir(parents=True)
    (old / "models/adapters/emails-1/adapters.safetensors").write_bytes(b"made-up weights")
    con = db.connect(str(old / "jigstream.db"))
    con.execute("INSERT INTO profiles (name) VALUES ('Made-up profile')")
    con.commit()
    old_card_key = wallet.key()
    app = create_app(str(old / "jigstream.db"))
    c = local(app)
    assert c.post("/move/export", data={"password": PASSWORD, "again": "different"}).headers["Location"].endswith("/move")
    r = c.post("/move/export", data={"password": PASSWORD, "again": PASSWORD, "adapters": "1"})
    assert r.status_code == 303 and r.headers["Location"].startswith("/download/")
    got = c.get(r.headers["Location"])
    blob = got.data
    assert move.filename().endswith(".btbackup") and "BotTrack move" in got.headers["Content-Disposition"]
    assert blob.startswith(backup.MAGIC) and b"Made-up profile" not in blob and b"made-up weights" not in blob
    with zipfile.ZipFile(io.BytesIO(backup.unlock(blob, PASSWORD))) as z:
        assert {"jigstream.db", "env", "card-key", "products.json", "stock_saved.json",
                "adapters/emails-1/adapters.safetensors"} <= set(z.namelist())

    # The new computer: a fresh install, its own card key, locked until a key is entered.
    new = computer(tmp_path, monkeypatch, "new")
    wallet.set_key(Fernet.generate_key())
    app = create_app(str(new / "jigstream.db"))
    c = local(app)
    assert c.get("/orders").headers["Location"].endswith("/activate")
    assert "/move/new" in c.get("/activate").get_data(as_text=True)
    assert "Bring everything from your old computer" in c.get("/move/new").get_data(as_text=True)
    r = c.post("/move/new", data={"file": (io.BytesIO(blob), "move.btbackup"), "password": "wrong password"},
               content_type="multipart/form-data")
    assert r.headers["Location"].endswith("/move/new")
    r = c.post("/move/new", data={"file": (io.BytesIO(blob), "move.btbackup"), "password": PASSWORD},
               content_type="multipart/form-data")
    assert r.status_code in (200, 302)

    assert [x[0] for x in db.connect(str(new / "jigstream.db")).execute("SELECT name FROM profiles")] == ["Made-up profile"]
    assert wallet.key() == old_card_key
    assert (new / "products.json").read_text() == '{"products": ["made-up item"]}'
    assert (new / "stock_saved.json").exists()
    assert (new / "models/adapters/emails-1/adapters.safetensors").read_bytes() == b"made-up weights"
    env = (new / ".env").read_text()
    assert "FILEVAULT_ACCEPTED" not in env and "UI_THEME=light" in env and EMAIL not in env  # inbox stays sealed
    assert os.environ["GMAIL_ACCOUNTS"].startswith(EMAIL)
    assert c.get("/orders").status_code == 200  # the key came over with the inbox it's for


def test_bringing_in_is_only_from_the_computer_itself(tmp_path, monkeypatch):
    computer(tmp_path, monkeypatch, "pc")
    app = create_app(str(tmp_path / "pc" / "jigstream.db"))
    phone = app.test_client()
    phone.environ_base["REMOTE_ADDR"] = "127.0.0.1"
    phone.environ_base["HTTP_X_FORWARDED_FOR"] = "203.0.113.9"  # came through the phone link
    for r in (phone.get("/move/new"), phone.post("/move/new", data={}),
              phone.post("/move/export", data={"password": PASSWORD, "again": PASSWORD})):
        assert r.status_code != 200 and not r.headers.get("Location", "").startswith(("/download", "/move"))


def test_a_file_cannot_write_outside_the_adapters_folder(tmp_path, monkeypatch):
    home = computer(tmp_path, monkeypatch, "mac")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("adapters/ok/a.bin", b"fine")
        z.writestr("adapters/../../escaped.txt", b"nope")
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:
        backup._put_adapters(z)
    assert (home / "models/adapters/ok/a.bin").read_bytes() == b"fine"
    assert not (tmp_path / "escaped.txt").exists() and not (home / "escaped.txt").exists()


def test_daily_backups_leave_trained_readers_out(tmp_path, monkeypatch):
    home = computer(tmp_path, monkeypatch, "mac")
    (home / "models/adapters/x").mkdir(parents=True)
    (home / "models/adapters/x/w.bin").write_bytes(b"made-up")
    db.connect(str(home / "jigstream.db")).close()
    with zipfile.ZipFile(io.BytesIO(backup.make(str(home / "jigstream.db")))) as z:
        assert not any(n.startswith("adapters/") for n in z.namelist())
