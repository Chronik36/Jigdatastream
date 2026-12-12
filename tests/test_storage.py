from jigstream import backup, db, storage
from jigstream.app import create_app


def test_storage_page_and_freeing_space(tmp_path, monkeypatch):
    data = tmp_path / "BotTrack"
    (data / "models").mkdir(parents=True)
    (data / "models" / "blob").write_bytes(b"x" * 3_000_000)
    (data / "logs").mkdir()
    monkeypatch.setattr("jigstream.macapp.DATA", data)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    path = str(tmp_path / "s.db")
    app = create_app(path)
    con = db.connect(path)
    from jigstream import peersync
    peersync.install(con)  # a link was tried once, never with another computer
    con.execute("INSERT INTO sync_log (tbl, rid, gid, at) VALUES ('x', 1, 'g', 0)")
    con.commit()
    for i in range(5):
        (tmp_path / "bk").mkdir(exist_ok=True)
        (tmp_path / "bk" / f"BotTrack backup 2026-10-0{i + 1} 1200.btbackup").write_bytes(b"b" * 1000)
    c = app.test_client()
    html = c.get("/storage").get_data(as_text=True)
    assert "AI model" in html and "Free up space" in html
    assert c.post("/storage/tidy").status_code == 302
    assert len(backup.listing()) == storage.KEEP_BACKUPS
    assert con.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0] == 0
    assert (data / "models" / "blob").exists()


import json
import os
import time

from jigstream import browsers

IN_USE = "huihui_ai/qwen3-abliterated:8b"  # made-up sizes below; names match the app's real choices
OLD = "huihui_ai/qwen3-abliterated:14b"


def _model(models, name, blobs):
    ns_name, _, tag = name.partition(":")
    m = models / "manifests" / "registry.ollama.ai" / ns_name / tag
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(json.dumps({"config": {"digest": f"sha256:{blobs[0]}"},
                             "layers": [{"digest": f"sha256:{b}"} for b in blobs[1:]]}))
    (models / "blobs").mkdir(parents=True, exist_ok=True)
    for b in blobs:
        f = models / "blobs" / f"sha256-{b}"
        if not f.exists():
            f.write_bytes(b"m" * 1000)


def _old(path, days=3):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def _models(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_ENGINE", "ollama")
    monkeypatch.setenv("LLM_MODEL", IN_USE)
    monkeypatch.delenv("KEEP_MODELS", raising=False)
    models = tmp_path / "models"
    _model(models, IN_USE, ["cfg8", "shared", "w8"])
    _model(models, OLD, ["cfg14", "shared", "w14"])
    return models


def test_unused_models_and_removing_one_keeps_shared_files(tmp_path, monkeypatch):
    models = _models(tmp_path, monkeypatch)
    assert storage.unused_models(models) == [(OLD, 2000)]  # its own two files, not the shared one
    assert storage.remove_model(models, OLD) == 2000
    assert (models / "blobs" / "sha256-shared").exists() and (models / "blobs" / "sha256-w8").exists()
    assert not (models / "blobs" / "sha256-w14").exists()
    assert list(storage.ollama_models(models)) == [IN_USE]


def test_download_leftovers_are_cleared_by_age(tmp_path, monkeypatch):
    models = _models(tmp_path, monkeypatch)
    blobs = models / "blobs"
    orphan, fresh_orphan = blobs / "sha256-gone", blobs / "sha256-coming"
    old_piece, new_piece = blobs / "sha256-a-partial", blobs / "sha256-b-partial-0"
    for f in (orphan, fresh_orphan, old_piece, new_piece):
        f.write_bytes(b"p" * 500)
    for f in (orphan, old_piece):
        _old(f)
    assert storage.prune_models(models) == 1000  # a day-old orphan and a 3-day-old piece; fresh ones may be a download
    assert fresh_orphan.exists() and new_piece.exists()
    storage.prune_models(models, orphan_age=0)  # at launch nothing is downloading
    assert not fresh_orphan.exists() and new_piece.exists()  # a cut-off download can still resume
    assert (blobs / "sha256-w8").exists() and (blobs / "sha256-w14").exists()


def test_nothing_counts_as_orphan_when_a_model_list_is_unreadable(tmp_path, monkeypatch):
    models = _models(tmp_path, monkeypatch)
    (models / "manifests" / "registry.ollama.ai" / "huihui_ai" / "qwen3-abliterated" / "8b").write_text("{broken")
    assert storage.orphans(models) == []
    assert storage.orphans(tmp_path / "empty") == []


def test_auto_clean_clears_caches_strays_and_unused_models(tmp_path, monkeypatch):
    data = tmp_path / "BotTrack"
    (data / "logs").mkdir(parents=True)
    monkeypatch.setattr("jigstream.macapp.DATA", data)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    models = _models(data, monkeypatch)
    path = str(tmp_path / "s.db")
    create_app(path)
    con = db.connect(path)
    browsers.ensure(con)
    con.execute("INSERT INTO browsers (id, name) VALUES (1, 'Kept')")
    con.commit()
    kept = browsers.sessions_dir(path) / "1"
    (kept / "Default" / "Cache").mkdir(parents=True)
    (kept / "Default" / "Cache" / "data_0").write_bytes(b"c" * 4000)
    (kept / "OptGuideOnDeviceModel").mkdir()
    (kept / "Default" / "Cookies").write_bytes(b"k" * 10)
    gone = browsers.sessions_dir(path) / "7"  # a browser that was deleted
    gone.mkdir()
    monkeypatch.setattr(storage.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    crash = tmp_path / "tmp" / "bottrack-browser-x1"
    crash.mkdir(parents=True)
    _old(crash)
    from jigstream import engines
    monkeypatch.setitem(engines.compare_state, "running", False)
    monkeypatch.setitem(engines.compare_state, "finished_at", None)
    assert storage.auto_clean(data, path) > 0
    assert (kept / "Default" / "Cookies").exists()  # sign-ins stay
    assert not (kept / "Default" / "Cache").exists() and not (kept / "OptGuideOnDeviceModel").exists()
    assert not gone.exists() and not crash.exists()
    assert list(storage.ollama_models(models)) == [IN_USE]
    assert storage.state["last"]


def test_compared_models_stay_a_day(tmp_path, monkeypatch):
    data = tmp_path / "BotTrack"
    data.mkdir()
    models = _models(data, monkeypatch)
    from jigstream import engines
    monkeypatch.setitem(engines.compare_state, "running", False)
    monkeypatch.setitem(engines.compare_state, "finished_at", time.strftime("%Y-%m-%d %H:%M"))
    storage.auto_clean(data, str(tmp_path / "s.db"))
    assert OLD in storage.ollama_models(models)


def test_you_decide_list_and_remove(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(storage.Path, "home", lambda: home)
    data = tmp_path / "BotTrack"
    (data / "logs").mkdir(parents=True)
    (data / "exports").mkdir()
    (data / "exports" / "profiles.csv").write_text("a,b\n")
    monkeypatch.setattr("jigstream.macapp.DATA", data)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    _models(data, monkeypatch)
    _models(home / ".ollama", monkeypatch)  # a separate Ollama app with both models
    (home / "Downloads").mkdir()
    (home / "Downloads" / "BotTrack.dmg").write_bytes(b"d" * 3000)
    (home / "Downloads" / "notes.txt").write_text("mine")
    keys = [c[0] for c in storage.choices(data)]
    assert keys == [f"model:{OLD}", f"ollama:{OLD}", "installers", "exports"]
    path = str(tmp_path / "s.db")
    c = create_app(path).test_client()
    html = c.get("/storage").get_data(as_text=True)
    assert "You decide" in html and "data-confirm" in html and "free on this computer" in html
    assert c.post("/storage/remove", data={"what": "installers"}).status_code == 302
    assert not (home / "Downloads" / "BotTrack.dmg").exists() and (home / "Downloads" / "notes.txt").exists()
    c.post("/storage/remove", data={"what": f"ollama:{OLD}"})
    assert list(storage.ollama_models(home / ".ollama" / "models")) == [IN_USE]
    c.post("/storage/remove", data={"what": f"model:{IN_USE}"})  # never offered, so never removed
    assert IN_USE in storage.ollama_models(data / "models")
    c.post("/storage/remove", data={"what": "../../etc"})
    assert storage.remove_choice(data, f"model:{OLD}") >= 2000
