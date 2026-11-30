"""Files made from a form (Valor -> Polar, profile exports) are handed out from a short-lived link.

The Mac window (pywebview on WebKit) saves a download by fetching its address again with a plain GET, without the
form that was sent, so a file answered straight to a form came back as the form's own page. Instead the file is
kept in memory for a few minutes under a random link and the form sends the window there; fetching that link
again gives the same file."""
import secrets
import threading
import time

from flask import Blueprint, Response, abort, redirect

from . import download_type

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
