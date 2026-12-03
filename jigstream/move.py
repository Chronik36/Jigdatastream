"""Move to a new computer: everything BotTrack keeps in one locked file, and bringing it in on a fresh install.

The file is a backup (backup.py) with the AI readers trained on this computer added, locked with a password typed
just for the move (daily backups don't need to be on). On the new Mac or PC, the first screen links to
"Bring everything from my old computer": pick the file, type the password, and BotTrack restarts with the orders,
expenses, profiles, cards, proxies, sign-ins, training, settings, Gmail connections and BotTrack key it had.

What belongs to one computer stays behind: its port, phone pairing and phone link, FileVault answer and folder
locations (backup.KEEP_HERE). Phones pair again with the QR code on the new computer. Saved browser sessions
(browsers.py, Chrome profiles) stay too: Chrome locks their cookies to the computer, so they'd be no use there. The new computer takes the
old one's place among linked computers, so stop using BotTrack on the old one once the move is done.

Importing is open before a BotTrack key is entered (the key comes over in the file), but only from the computer
itself, never from a phone or the network.
"""
import logging
from datetime import datetime

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import backup, downloads

logger = logging.getLogger("jigstream.move")
bp = Blueprint("move", __name__)

SUFFIX = ".btbackup"  # the same kind of file as a backup, so the Backups page can restore it too
# Open while BotTrack is locked (no key yet, FileVault screen): accountkeys.OPEN_PATHS and filevault.OPEN_PATHS.
OPEN_PATH = "/move/new"


def filename(now=None):
    return f"BotTrack move {(now or datetime.now()):%Y-%m-%d %H%M}{SUFFIX}"


def export(password, db_path=None, adapters=True):
    """The locked file for the move, as bytes."""
    return backup.lock(backup.make(db_path, adapters=adapters), password)


@bp.get("/move")
def page():
    if not backup._local():
        return redirect("/")
    return render_template("move.html", fresh=False, min_password=backup.MIN_PASSWORD)


@bp.post("/move/export")
def make_file():
    if not backup._local():
        return redirect("/")
    pw, again = request.form.get("password", ""), request.form.get("again", "")
    if len(pw) < backup.MIN_PASSWORD or pw != again:
        flash(f"Type the same password twice, at least {backup.MIN_PASSWORD} characters.")
        return redirect(url_for("move.page"))
    try:
        body = export(pw, backup._db_path(), adapters=request.form.get("adapters") == "1")
    except Exception as e:
        logger.exception("move file failed")
        flash(f"Couldn't make the file: {e}")
        return redirect(url_for("move.page"))
    logger.info("made a move file (%d MB)", len(body) // 1048576)
    return downloads.hold(body, filename(), "application/octet-stream")


@bp.get(OPEN_PATH)
def fresh_page():
    if not backup._local():
        return redirect("/")
    return render_template("move.html", fresh=True, min_password=backup.MIN_PASSWORD)


@bp.post(OPEN_PATH)
def bring_in():
    if not backup._local():
        return redirect("/")
    return backup.put_back(request.files.get("file"), request.form.get("password", ""), url_for("move.fresh_page"))
