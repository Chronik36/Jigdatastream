"""Files made from a form (Valor -> Polar, profile exports) are handed out from a short-lived link.

The Mac window (pywebview on WebKit) saves a download by fetching its address again with a plain GET, without the
form that was sent, so a file answered straight to a form came back as the form's own page. Instead the file is
kept in memory for a few minutes under a random link and the form sends the window there; fetching that link
again gives the same file.

In the Mac window, files aren't left to the window's own save step at all (it silently failed to write some, for
example when replacing a file of the same name): BotTrack writes the file into Downloads itself, under a name that
doesn't clash, and says where it went."""
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

from flask import Blueprint, Response, abort, flash, redirect, request
from werkzeug.http import parse_options_header

from . import download_type

logger = logging.getLogger("jigstream.downloads")
bp = Blueprint("downloads", __name__)

KEEP = 600  # seconds a file stays fetchable
_held = {}
_lock = threading.Lock()


def hold(body, filename, real_type):
    """Keep a file for KEEP seconds and send the browser to its link (a 303, so it's fetched with GET)."""
    from .mobile import from_this_mac
    token, now = secrets.token_urlsafe(24), time.time()
    with _lock:
        for k in [k for k, v in _held.items() if v["until"] < now]:
            del _held[k]
        _held[token] = {"body": body, "name": filename, "type": real_type, "until": now + KEEP,
                        "mac": from_this_mac()}
    return redirect(f"/download/{token}", code=303)


@bp.get("/download/<token>")
def fetch(token):
    from .mobile import from_this_mac
    with _lock:
        item = _held.get(token)
    if not item or item["until"] < time.time() or (item["mac"] and not from_this_mac()):
        abort(404)  # gone, or made on the Mac and asked for from somewhere else
    return Response(item["body"], mimetype=download_type(item["type"]), headers={
        "Content-Disposition": f'attachment; filename="{item["name"]}"', "Cache-Control": "no-store"})


def on_mac_window():
    from .mobile import from_this_mac
    return sys.platform == "darwin" and from_this_mac()


def free_path(folder, name):
    """folder/name, or "name (2)" and so on when that's taken, so an earlier file is never overwritten."""
    name = Path(name).name or "download"
    path, stem, suffix, n = folder / name, Path(name).stem, Path(name).suffix, 2
    while path.exists():
        path, n = folder / f"{stem} ({n}){suffix}", n + 1
    return path


def save(chunks, name, folders=None):
    """Write the file into the first folder that takes it (Downloads, else BotTrack's own exports folder).
    Returns the path written."""
    if folders is None:
        home = Path(os.environ.get("BOTTRACK_HOME") or Path.home() / "Library/Application Support/BotTrack")
        folders = [Path.home() / "Downloads", home / "exports"]
    last = None
    for folder in folders:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = free_path(folder, name)
            with open(path, "xb") as f:
                for chunk in chunks:
                    f.write(chunk.encode() if isinstance(chunk, str) else chunk)
            return path
        except OSError as e:  # macOS can refuse Downloads until BotTrack is allowed in Files and Folders
            logger.warning("couldn't save %s in %s: %s", name, folder, e)
            last = e
    raise last


def save_on_mac(response):
    """after_request: in the Mac window, a file download is written straight to Downloads and the page you were
    on comes back with a note saying where it went."""
    disposition = response.headers.get("Content-Disposition", "")
    if not disposition.startswith("attachment") or response.status_code != 200 or not on_mac_window():
        return response
    name = parse_options_header(disposition)[1].get("filename") or "download"
    response.direct_passthrough = False  # a file sent from disk (backups) is read through in chunks too
    try:
        path = save(response.response, name)
    except OSError as e:
        flash(f"Couldn't save {name}: {e}")
        return redirect(_back())
    finally:
        response.close()
    in_downloads = path.parent == Path.home() / "Downloads"
    flash(f"Saved {path.name} to your Downloads folder." if in_downloads else
          f"Saved {path.name} to {path.parent} (macOS didn't let BotTrack into Downloads; allow it in System Settings, "
          "Privacy & Security, Files and Folders).")
    logger.info("saved a download to %s", path.parent)
    if not in_downloads:
        subprocess.run(["open", "-R", str(path)], check=False)  # show it in Finder
    return redirect(_back())


def _back():
    """The page the download was asked from (same app only)."""
    ref = request.referrer or ""
    host = request.host_url.rstrip("/")
    return ref[len(host):] if ref.startswith(host + "/") else "/"


def init_app(app):
    app.register_blueprint(bp)
    app.after_request(save_on_mac)
