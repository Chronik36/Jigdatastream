"""Sign in with Microsoft for Outlook.com, Hotmail, Live and Microsoft 365 inboxes (OAuth device code + XOAUTH2).

Microsoft is turning off password sign-in for Outlook.com mail apps. Instead the person opens microsoft.com/link
on any device, types the short code BotTrack shows and allows mail access. BotTrack keeps only the refresh token,
sealed in .env (MAIL_OAUTH), and turns it into a short-lived access token when it reads mail.

It needs a Microsoft app ID (a free Azure "app registration": public client, personal and work accounts, device
code flow allowed). Builds read it from MS_CLIENT_ID or jigstream/ms_client_id.txt; it isn't a secret.
"""

import base64
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger("jigstream.msauth")

AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0"
SCOPES = "https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send offline_access"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

_tokens = {}  # address -> (access token, expires at)
_pending = {}  # device code -> {"address", "interval", "expires", "next"}
_lock = threading.Lock()


class NotSetUp(RuntimeError):
    pass


def client_id():
    value = os.environ.get("MS_CLIENT_ID", "").strip()
    if not value:
        try:
            value = (Path(__file__).with_name("ms_client_id.txt").read_text().strip().splitlines() or [""])[0]
        except OSError:
            value = ""
    return value.strip()


def available():
    return bool(client_id())


def _post(url, fields, post=None):
    """POST a form, return (status, json). Microsoft answers errors as JSON with a 400 status."""
    if post:
        return post(url, fields)
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "BotTrack"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": f"http {e.code}"}


# ---- saved refresh tokens: MAIL_OAUTH = "address=base64(token), ..." (sealed) ----

def _saved():
    out = {}
    for entry in os.environ.get("MAIL_OAUTH", "").split(","):
        address, eq, token = entry.strip().partition("=")
        if eq and token:
            try:
                out[address.lower()] = base64.urlsafe_b64decode(token.encode()).decode()
            except ValueError:
                continue
    return out


def _save(tokens):
    from .config import save_env
    save_env({"MAIL_OAUTH": ", ".join(f"{a}={base64.urlsafe_b64encode(t.encode()).decode()}"
                                       for a, t in tokens.items())})


def has_token(address):
    return address.lower() in _saved()


def forget(address):
    tokens = _saved()
    _tokens.pop(address.lower(), None)
    if tokens.pop(address.lower(), None) is not None:
        _save(tokens)


def _keep(address, reply):
    address = address.lower()
    _tokens[address] = (reply["access_token"], time.time() + int(reply.get("expires_in", 3600)) - 120)
    if reply.get("refresh_token"):  # Microsoft hands out a new refresh token each time; keep the newest
        tokens = _saved()
        if tokens.get(address) != reply["refresh_token"]:
            tokens[address] = reply["refresh_token"]
            _save(tokens)


def access_token(address, post=None):
    """A fresh access token for address, refreshing the saved sign-in when the last one ran out."""
    address = address.lower()
    with _lock:
        hit = _tokens.get(address)
        if hit and hit[1] > time.time():
            return hit[0]
        refresh = _saved().get(address)
        if not refresh:
            raise RuntimeError(f"{address} isn't signed in with Microsoft. Sign in again on Setup.")
        if not client_id():
            raise NotSetUp("This copy of BotTrack has no Microsoft app ID, so Microsoft sign-in can't work.")
        status, reply = _post(f"{AUTHORITY}/token", {"client_id": client_id(), "grant_type": "refresh_token",
                                                     "refresh_token": refresh, "scope": SCOPES}, post)
        if status != 200 or "access_token" not in reply:
            logger.warning("Microsoft refresh failed for %s: %s", address, reply.get("error"))
            raise RuntimeError(f"Microsoft sign-in for {address} has expired or was removed. Sign in again on Setup.")
        _keep(address, reply)
        return reply["access_token"]


def start(address, post=None):
    """Begin signing in: {"code", "url", "device", "interval", "message"} to show the person."""
    if not client_id():
        raise NotSetUp("This copy of BotTrack has no Microsoft app ID yet, so Sign in with Microsoft isn't "
                       "available. Try an app password instead.")
    status, reply = _post(f"{AUTHORITY}/devicecode", {"client_id": client_id(), "scope": SCOPES}, post)
    if status != 200 or "device_code" not in reply:
        raise RuntimeError(f"Microsoft didn't start the sign-in: {reply.get('error_description') or reply.get('error')}")
    interval = int(reply.get("interval", 5))
    with _lock:
        _pending[reply["device_code"]] = {"address": address.lower(), "interval": interval, "next": 0,
                                          "expires": time.time() + int(reply.get("expires_in", 900))}
    return {"code": reply["user_code"], "url": reply.get("verification_uri", "https://microsoft.com/devicelogin"),
            "device": reply["device_code"], "interval": interval, "message": reply.get("message", "")}


def poll(device, post=None):
    """Check a started sign-in once: "waiting", "done" (refresh token saved), or raises with what went wrong."""
    with _lock:
        p = _pending.get(device)
    if not p:
        raise RuntimeError("That sign-in isn't running any more. Start again.")
    if time.time() > p["expires"]:
        _pending.pop(device, None)
        raise RuntimeError("The code ran out before it was used. Start again.")
    if time.time() < p["next"]:
        return "waiting"
    status, reply = _post(f"{AUTHORITY}/token", {"client_id": client_id(), "grant_type": DEVICE_GRANT,
                                                 "device_code": device}, post)
    p["next"] = time.time() + p["interval"]
    if status == 200 and "access_token" in reply:
        _pending.pop(device, None)
        _keep(p["address"], reply)
        return "done"
    error = reply.get("error", "")
    if error == "authorization_pending":
        return "waiting"
    if error == "slow_down":
        p["interval"] += 5
        return "waiting"
    _pending.pop(device, None)
    if error == "authorization_declined":
        raise RuntimeError("The sign-in was declined.")
    raise RuntimeError(f"Microsoft sign-in failed: {reply.get('error_description') or error or status}")


def address_for(device):
    p = _pending.get(device)
    return p["address"] if p else ""
