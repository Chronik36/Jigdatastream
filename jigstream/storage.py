"""How much room BotTrack takes on this computer, and freeing what it doesn't need.

The AI model is most of it (several GB; a smaller model takes less). Everything else is measured too, so the
Storage page shows where the space goes.

Cleans itself (every day, and at launch): old logs and update leftovers, unfinished or orphaned AI model
downloads, AI models tried in Compare models but not chosen, caches inside saved browser sessions (sign-ins
stay), throwaway browser folders left by a crash, trained-reader folders of training runs that failed, and the
app's own web cache. None of that is your data.

Asks first (Storage page, each with its size): the database's older backups beyond the newest few (Free up
space), AI models not in use, models in a separate Ollama app, old BotTrack installers in Downloads, and files
in BotTrack's exports folder. Orders, settings, keys, saved sign-ins and the model in use are never removed.
"""
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

logger = logging.getLogger("jigstream.storage")
bp = Blueprint("storage", __name__)

KEEP_BACKUPS = 3  # newest backup files kept when freeing space
DAY = 86400
EVERY = DAY  # the automatic clean runs this often while BotTrack is open
PARTIAL_KEEP = 2 * DAY  # an unfinished model download is kept this long so it can resume
COMPARE_GRACE = DAY  # models tried in Compare models stay this long, in case one is made the default
REGISTRY = "registry.ollama.ai"
# Folders inside a Chrome-family browser's own folder that are only caches (or Chrome's on-device AI model,
# several GB per browser). Cookies, saved sign-ins and site data stay.
CHROME_TOP = ("GrShaderCache", "ShaderCache", "GraphiteDawnCache", "component_crx_cache", "OptGuideOnDeviceModel",
              "optimization_guide_model_store", "Crashpad")
CHROME_PROFILE = ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
                  "Service Worker/CacheStorage", "Service Worker/ScriptCache")
INSTALLERS = ("BotTrack*.dmg", "BotTrack-Setup*.exe", "bottrack-code*.zip", "BotTrack-android*.apk")
BUNDLE_ID = "com.jigdatastream.bottrack"

state = {"last": None, "freed": 0, "error": ""}  # the last automatic clean, for the Storage page


def size(path):
    path = Path(path)
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        total = 0
        for root, _, files in os.walk(path):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _remove(path):
    """Delete a file or folder; returns the bytes it took."""
    path = Path(path)
    n = size(path)
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        return 0
    return n


def _age(path):
    try:
        return time.time() - Path(path).stat().st_mtime
    except OSError:
        return 0


def app_bundle():
    """The installed app itself (BotTrack.app, or the Windows install folder), when running from one."""
    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if parent.suffix == ".app":
            return parent
    if sys.platform == "win32" and (exe.parent.parent / "app").exists():
        return exe.parent.parent
    return None


# ---------- AI models (Ollama's folder: manifests/<registry>/<namespace>/<name>/<tag> + blobs/sha256-...) ----------

def ollama_models(models_dir):
    """{model name: set of blob file names} for the models saved in an Ollama models folder."""
    return _scan(models_dir)[0]


def _scan(models_dir):
    found, unreadable = {}, 0
    root = Path(models_dir) / "manifests"
    if not root.is_dir():
        return found, unreadable
    for m in root.rglob("*"):
        if not m.is_file() or m.name.startswith("."):
            continue
        parts = m.relative_to(root).parts
        if len(parts) != 4:
            unreadable += 1
            continue
        reg, ns, name, tag = parts
        try:
            doc = json.loads(m.read_text())
            digests = [doc["config"]["digest"]] + [l["digest"] for l in doc.get("layers", [])]
        except (OSError, ValueError, KeyError, TypeError):
            unreadable += 1
            continue
        label = (name if ns == "library" else f"{ns}/{name}") + ("" if tag == "latest" else f":{tag}")
        if reg != REGISTRY:
            label = f"{reg}/{label}"
        found[label] = {d.replace(":", "-") for d in digests}
    return found, unreadable


def _manifest(models_dir, name):
    name, _, tag = name.partition(":")
    if "/" not in name:
        name = f"library/{name}"
    return Path(models_dir) / "manifests" / REGISTRY / name / (tag or "latest")


def _same(a, b):
    return a == b or a.removesuffix(":latest") == b.removesuffix(":latest")


def model_sizes(models_dir):
    """[(name, bytes it would free)] biggest first: blobs shared with another model aren't counted."""
    models = ollama_models(models_dir)
    out = []
    for name, blobs in models.items():
        others = set().union(*[b for n, b in models.items() if n != name]) if len(models) > 1 else set()
        out.append((name, sum(size(Path(models_dir) / "blobs" / b) for b in blobs - others)))
    return sorted(out, key=lambda m: -m[1])


def in_use():
    """Model names BotTrack needs in its own Ollama folder."""
    keep = set(filter(None, os.environ.get("KEEP_MODELS", "").split(",")))
    if os.environ.get("LLM_ENGINE", "ollama") != "mlx":
        from .config import Config
        keep.add(os.environ.get("LLM_MODEL") or Config.llm_model)
    return keep


def unused_models(models_dir):
    keep = in_use()
    return [(n, b) for n, b in model_sizes(models_dir) if not any(_same(n, k) for k in keep)]


def remove_model(models_dir, name):
    """Delete one model's manifest and the blobs no other model uses. Returns bytes freed."""
    models = ollama_models(models_dir)
    if name not in models:
        return 0
    others = set().union(*[b for n, b in models.items() if n != name]) if len(models) > 1 else set()
    freed = sum(_remove(Path(models_dir) / "blobs" / b) for b in models[name] - others)
    m = _manifest(models_dir, name)
    m.unlink(missing_ok=True)
    for parent in (m.parent, m.parent.parent):  # empty name/namespace folders
        try:
            parent.rmdir()
        except OSError:
            break
    logger.info("removed AI model %s (%d MB)", name, freed // 1048576)
    return freed


def unfinished(models_dir):
    """Ollama download pieces and Hugging Face .incomplete files."""
    blobs = Path(models_dir) / "blobs"
    parts = [f for f in blobs.glob("*-partial*")] if blobs.is_dir() else []
    hub = Path(models_dir) / "huggingface"
    if hub.is_dir():
        parts += list(hub.rglob("*.incomplete"))
    return parts


def orphans(models_dir):
    """Finished model files that no saved model points to (left by a removed model or a cut-off download).
    Nothing counts as left over unless every saved model's list of files could be read."""
    blobs = Path(models_dir) / "blobs"
    if not blobs.is_dir():
        return []
    models, unreadable = _scan(models_dir)
    if unreadable or not models:
        return []
    used = set().union(*models.values())
    return [f for f in blobs.glob("sha256-*") if "-partial" not in f.name and f.name not in used]


def prune_models(models_dir, orphan_age=DAY, partial_age=PARTIAL_KEEP):
    """Remove download leftovers. BotTrack runs Ollama with pruning off (so a cut-off download can resume), so
    nothing else ever clears them. Returns bytes freed."""
    freed = 0
    for f in orphans(models_dir):
        if _age(f) >= orphan_age:  # a download that's running writes its pieces before the model's manifest
            freed += _remove(f)
    for f in unfinished(models_dir):
        if _age(f) >= partial_age:
            freed += _remove(f)
    if freed:
        logger.info("removed %d MB of unfinished or orphaned AI model downloads", freed // 1048576)
    return freed


def other_ollama(home=None):
    """Models in a separately installed Ollama app (~/.ollama), other than the one BotTrack uses: BotTrack copied
    that one from there as an APFS clone, so removing it from Ollama frees next to nothing."""
    folder = Path(home or Path.home()) / ".ollama" / "models"
    keep = in_use()
    return folder, [(n, b) for n, b in model_sizes(folder) if not any(_same(n, k) for k in keep)]


# ---------- browsers ----------

def _sessions_dir(db_path):
    return Path(db_path).resolve().parent / "browser-sessions"


def browser_caches(db_path):
    """Cache folders inside saved browser sessions whose browser is closed."""
    from . import browsers
    root = _sessions_dir(db_path)
    if not root.is_dir():
        return []
    found = []
    for folder in root.iterdir():
        if not folder.is_dir() or (folder.name.isdigit() and browsers.is_running(int(folder.name))):
            continue
        found += [folder / n for n in CHROME_TOP if (folder / n).exists()]
        for prof in [folder / "Default", *folder.glob("Profile *")]:
            found += [prof / n for n in CHROME_PROFILE if (prof / n).exists()]
    return found


def stray_browsers(db_path):
    """Saved-session folders of browsers that were deleted, and throwaway folders a crash left behind."""
    from . import browsers
    found = []
    root = _sessions_dir(db_path)
    if root.is_dir():
        try:
            con = sqlite3.connect(db_path, timeout=30)
            try:
                ids = {str(r[0]) for r in con.execute("SELECT id FROM browsers")}
            finally:
                con.close()
        except sqlite3.Error:
            ids = None  # can't tell which still exist: leave them
        if ids is not None:
            found += [f for f in root.iterdir() if f.is_dir() and f.name not in ids]
    busy = {str(r["dir"]) for r in list(browsers.running.values())}
    tmp = Path(tempfile.gettempdir())
    found += [f for f in tmp.glob("bottrack-browser-*") if str(f) not in busy and _age(f) > 3600]
    return found


# ---------- other leftovers ----------

def stray_adapters(data, db_path):
    """Trained-reader folders that no saved reader points to (a training run that failed or was stopped)."""
    root = Path(data) / "models" / "adapters"
    if not root.is_dir():
        return []
    try:
        con = sqlite3.connect(db_path, timeout=30)
        try:
            paths = {Path(r[0]).name for r in con.execute("SELECT path FROM ai_adapters") if r[0]}
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [f for f in root.iterdir() if f.is_dir() and f.name not in paths and _age(f) > DAY]


def web_cache(home=None):
    """The Mac window's own web cache (the window keeps no site data, but macOS may still cache files)."""
    if sys.platform != "darwin":
        return []
    home = Path(home or Path.home())
    return [p for p in (home / "Library/Caches" / BUNDLE_ID,) if p.exists()]


def old_installers(home=None):
    """BotTrack installers left in Downloads after installing."""
    downloads = Path(home or Path.home()) / "Downloads"
    if not downloads.is_dir():
        return []
    return sorted({f for pattern in INSTALLERS for f in downloads.glob(pattern) if f.is_file()})


def exports(data):
    folder = Path(data) / "exports"
    return [f for f in folder.iterdir() if f.is_file()] if folder.is_dir() else []


def free_disk(data):
    try:
        return shutil.disk_usage(data if Path(data).exists() else Path.home()).free
    except OSError:
        return None


# ---------- what's taking room ----------

def report(data, db_path):
    """[(what, bytes, note)] biggest first, plus the total."""
    from . import backup
    data = Path(data)
    models = data / "models"
    spare = sum(b for _, b in unused_models(models))
    pieces = sum(size(f) for f in unfinished(models)) + sum(size(f) for f in orphans(models))
    trained = size(models / "adapters")
    parts = [("AI model", max(0, size(models) - spare - pieces - trained),
              "The model that reads your emails. Most of the room BotTrack takes.")]
    parts.append(("AI models not in use", spare, "Tried in Compare models or switched away from. Removed by "
                                                  "themselves a day after, or below now."))
    parts.append(("Unfinished downloads", pieces, "Pieces of AI model downloads. Cleaned by themselves."))
    parts.append(("Trained readers", trained, "Made on the Training page. Delete them there."))
    parts.append(("Your data", size(Path(db_path).parent) - size(_sessions_dir(db_path)),
                  "Orders, expenses, profiles, training and settings."))
    parts.append(("Browser sessions", size(_sessions_dir(db_path)),
                  "Saved sign-ins for Browsers. Their caches are cleaned by themselves."))
    parts.append(("Backups", size(backup.folder()), f"Locked backups in {backup.folder()}."))
    parts.append(("Logs", size(data / "logs"), "Kept 30 days, for troubleshooting."))
    parts.append(("Undo last update", size(data / "backups") + size(data / "app.new"),
                  "A copy of the version before the last update."))
    parts.append(("App updates", size(data / "app"), "Code from in-app updates."))
    parts.append(("Exports", size(data / "exports"), "Files BotTrack saved when Downloads wasn't available."))
    bundle = app_bundle()
    if bundle:
        parts.append(("The app itself", size(bundle), "BotTrack with its own Python and AI engine."))
    parts = [p for p in parts if p[1] > 0]
    parts.sort(key=lambda p: -p[1])
    return parts, sum(p[1] for p in parts)


def choices(data):
    """What can go only when you say so: [(key, what, bytes, question)]."""
    out = []
    for name, n in unused_models(Path(data) / "models"):
        out.append((f"model:{name}", f"AI model {name} (not in use)", n,
                    f"Remove the AI model {name}? It would download again if you switch to it."))
    folder, others = other_ollama()
    for name, n in others:
        out.append((f"ollama:{name}", f"{name} in the separate Ollama app", n,
                    f"Remove {name} from the Ollama app installed on this Mac (not BotTrack's copy)?"))
    inst = old_installers()
    if inst:
        out.append(("installers", f"{len(inst)} old BotTrack installer{'s' if len(inst) > 1 else ''} in Downloads",
                    sum(size(f) for f in inst), "Delete the BotTrack installers in Downloads? BotTrack is already "
                                                "installed; they can be downloaded again."))
    ex = exports(data)
    if ex:
        out.append(("exports", f"{len(ex)} file{'s' if len(ex) > 1 else ''} in BotTrack's exports folder",
                    sum(size(f) for f in ex), "Delete the files in BotTrack's exports folder?"))
    return [c for c in out if c[2] > 0]


def remove_choice(data, key):
    """Remove one thing from choices(). Only keys choices() offers right now are accepted."""
    if key not in {c[0] for c in choices(data)}:
        return 0
    kind, _, name = key.partition(":")
    if kind == "model":
        return drop_model(Path(data) / "models", name)
    if kind == "ollama":
        folder, _ = other_ollama()
        return remove_model(folder, name)
    if kind == "installers":
        return sum(_remove(f) for f in old_installers())
    if kind == "exports":
        return sum(_remove(f) for f in exports(data))
    return 0


def drop_model(models, name):
    """Remove a model from BotTrack's own folder. Returns bytes freed."""
    before = size(models)
    _engine_forget(name)
    remove_model(models, name)  # in case the engine wasn't running or kept the files
    return max(0, before - size(models))


def _engine_forget(name):
    """Remove a model through BotTrack's running AI engine first, so the engine forgets it too."""
    import urllib.request
    from . import macapp
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{macapp.AI_PORT}/api/delete", method="DELETE",
                                     data=json.dumps({"model": name}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).close()
    except Exception:
        pass


# ---------- cleaning ----------

def auto_clean(data, db_path, at_launch=False):
    """Everything that can go without asking. Returns bytes freed."""
    from . import engines, macapp
    data = Path(data)
    models = data / "models"
    freed = 0
    steps = []

    def step(name, fn):
        nonlocal freed
        try:
            n = fn() or 0
            freed += n
            if n:
                steps.append(f"{name} {n // 1048576} MB")
        except Exception:
            logger.warning("cleaning %s failed", name, exc_info=True)

    def leftovers():
        spots = (data / "logs", data / "backups", data / "app.new", data / "pydeps")
        before = sum(size(p) for p in spots)
        macapp.cleanup(data, running_bundled_code=not (data / "app" / "jigstream").exists())
        return max(0, before - sum(size(p) for p in spots))

    step("leftovers", leftovers)
    step("model downloads", lambda: prune_models(models, orphan_age=0 if at_launch else DAY))
    downloading = macapp.ai_state.get("percent") is not None
    if not at_launch and not downloading and not engines.compare_state["running"]:
        finished = engines.compare_state.get("finished_at")
        recent = False
        if finished:
            try:
                recent = time.time() - time.mktime(time.strptime(finished, "%Y-%m-%d %H:%M")) < COMPARE_GRACE
            except ValueError:
                pass
        if not recent:  # the launch already does this through the engine
            step("unused models", lambda: sum(drop_model(models, n) for n, _ in unused_models(models)))
    step("browser caches", lambda: sum(_remove(f) for f in browser_caches(db_path)))
    step("old browsers", lambda: sum(_remove(f) for f in stray_browsers(db_path)))
    step("failed training", lambda: sum(_remove(f) for f in stray_adapters(data, db_path)))
    step("web cache", lambda: sum(_remove(f) for f in web_cache()))
    step("backup pieces", lambda: _backup_pieces())
    step("database", lambda: _checkpoint(db_path))
    state.update(last=time.strftime("%b %d %H:%M"), freed=freed, error="")
    if steps:
        logger.info("cleaned by itself: %s", ", ".join(steps))
    return freed


def _backup_pieces():
    from . import backup
    folder = Path(backup.folder())
    return sum(_remove(f) for f in folder.glob("BotTrack backup *.part") if _age(f) > DAY) if folder.is_dir() else 0


def _checkpoint(db_path):
    """Fold the database's write-ahead file back in, so it doesn't sit there at its biggest size."""
    wal = Path(str(db_path) + "-wal")
    before = size(wal)
    con = sqlite3.connect(db_path, timeout=30)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    return max(0, before - size(wal))


def tidy(data, db_path):
    """Free what BotTrack can do without (Free up space). Returns bytes freed."""
    from . import backup, peersync
    before = sum(p[1] for p in report(data, db_path)[0])
    auto_clean(data, db_path)
    con = sqlite3.connect(db_path, timeout=60)
    try:
        try:
            linked = con.execute("SELECT COUNT(*) FROM sync_peers WHERE site IS NOT NULL").fetchone()[0]
        except sqlite3.Error:
            linked = 0
        if not linked:  # nothing to send to: drop the record of changes, and stop keeping one
            try:
                con.execute("DELETE FROM sync_log")
                if not peersync.link_wanted(db_path):
                    peersync.uninstall(con)
                con.commit()
            except sqlite3.Error:
                pass
        con.execute("VACUUM")
    finally:
        con.close()
    for old in [Path(f["name"]) for f in backup.listing()][KEEP_BACKUPS:]:
        (backup.folder() / old).unlink(missing_ok=True)
    after = sum(p[1] for p in report(data, db_path)[0])
    logger.info("freed %d MB", (before - after) // 1048576)
    return max(0, before - after)


def start(app):
    """Clean by itself every day while BotTrack is open (the first time a few minutes after it starts)."""
    path = app.config.get("DB_PATH")

    def loop():
        time.sleep(600)
        while True:
            try:
                auto_clean(_data(), path or _db_default())
            except Exception as e:
                logger.exception("automatic clean failed")
                state["error"] = str(e)
            time.sleep(EVERY)
    threading.Thread(target=loop, daemon=True, name="storage-clean").start()


def _data():
    from . import macapp
    return macapp.DATA


def _db_default():
    from . import db
    return db.DB_PATH


def _db():
    return current_app.config.get("DB_PATH") or _db_default()


def _gb(n):
    return f"{n / 1073741824:.1f} GB" if n >= 1073741824 else f"{n / 1048576:,.0f} MB"


@bp.get("/storage")
def page():
    from .mobile import from_this_mac
    if not from_this_mac():
        return redirect("/")
    parts, total = report(_data(), _db())
    return render_template("storage.html", parts=parts, total=total, model=os.environ.get("LLM_MODEL", ""),
                           choices=choices(_data()), free=free_disk(_data()), clean=state, gb=_gb)


@bp.post("/storage/tidy")
def tidy_page():
    from .mobile import from_this_mac
    if not from_this_mac():
        return redirect("/")
    try:
        freed = tidy(_data(), _db())
        flash(f"Freed {_gb(freed)}." if freed >= 1048576 else "Nothing more to free: everything left is in use.")
    except Exception as e:
        logger.exception("freeing space failed")
        flash(f"Couldn't free space: {e}")
    return redirect(url_for("storage.page"))


@bp.post("/storage/remove")
def remove_page():
    from .mobile import from_this_mac
    if not from_this_mac():
        return redirect("/")
    try:
        freed = remove_choice(_data(), request.form.get("what", ""))
        flash(f"Freed {_gb(freed)}." if freed >= 1048576 else "Removed." if freed else "That's already gone.")
    except Exception as e:
        logger.exception("removing failed")
        flash(f"Couldn't remove it: {e}")
    return redirect(url_for("storage.page"))
