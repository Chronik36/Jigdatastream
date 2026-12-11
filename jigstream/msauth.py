"""Sign in with Microsoft for Outlook.com, Hotmail, Live and Microsoft 365 inboxes (OAuth + XOAUTH2).

Microsoft is turning off password sign-in for Outlook.com mail apps. Two ways in, both ending with a refresh token
that BotTrack keeps sealed in .env (MAIL_OAUTH) and turns into a short-lived access token when it reads mail:
- Browser (on the Mac or PC itself): Microsoft's sign-in page opens in the normal browser and sends the person back
  to http://localhost:<port>/setup/inbox/microsoft/done (authorization code + PKCE; Microsoft ignores the port).
- Code (from a phone or another device): open microsoft.com/link and type the short code BotTrack shows.
The inbox address comes from the account the person signs in with, so they don't have to type it.

It needs a Microsoft app ID (a free Azure "app registration": public client, personal and work accounts, public
client flows allowed, redirect http://localhost/setup/inbox/microsoft/done). Builds read it from MS_CLIENT_ID or
jigstream/ms_client_id.txt; it isn't a secret.
"""

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger("jigstream.msauth")

AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0"
SCOPES = "https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send offline_access"
SIGN_IN_SCOPES = SCOPES + " openid email profile"  # adds an id token naming the account that signed in
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
REDIRECT_PATH = "/setup/inbox/microsoft/done"

_tokens = {}  # address -> (access token, expires at)
_pending = {}  # device code -> {"address", "interval", "expires", "next"}
_browser = {}  # state -> {"verifier", "redirect", "hint", "expires", "result"}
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


def signed_in_as(reply, fallback=""):
    """The address of the account that signed in, from the id token Microsoft sends with the first tokens.
    The token came straight from Microsoft over HTTPS, so its payload is read without checking the signature."""
    try:
        part = reply.get("id_token", "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError, AttributeError):
        claims = {}
    for key in ("email", "preferred_username", "upn"):
        value = str(claims.get(key) or "").strip()
        if "@" in value:
            return value.lower()
    return (fallback or "").strip().lower()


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


def _need_id():
    if not client_id():
        raise NotSetUp("This copy of BotTrack has no Microsoft app ID yet, so Sign in with Microsoft isn't "
                       "available. Try an app password instead.")


def browser_start(port, hint=""):
    """Begin a sign-in in the browser: {"url", "state"}. Microsoft sends the browser back to REDIRECT_PATH."""
    _need_id()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    redirect = f"http://localhost:{int(port)}{REDIRECT_PATH}"
    fields = {"client_id": client_id(), "response_type": "code", "redirect_uri": redirect, "response_mode": "query",
              "scope": SIGN_IN_SCOPES, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
              "prompt": "select_account"}
    if "@" in (hint or ""):
        fields["login_hint"] = hint.strip()
    with _lock:
        now = time.time()
        for old in [k for k, v in _browser.items() if v["expires"] < now]:
            _browser.pop(old, None)
        _browser[state] = {"verifier": verifier, "redirect": redirect, "hint": (hint or "").strip(),
                           "expires": now + 900, "result": None}
    return {"url": f"{AUTHORITY}/authorize?" + urllib.parse.urlencode(fields), "state": state}


def browser_finish(state, code, error="", post=None):
    """Microsoft sent the browser back: trade the code for tokens. Returns the signed-in address."""
    with _lock:
        b = _browser.get(state or "")
    if not b or b["result"] or time.time() > b["expires"]:
        raise RuntimeError("That sign-in isn't running any more. Start again from Setup in BotTrack.")
    if error or not code:
        b["result"] = {"state": "failed", "error": "The sign-in was cancelled." if error == "access_denied"
                       else f"Microsoft sign-in failed: {error or 'no code came back'}"}
        raise RuntimeError(b["result"]["error"])
    status, reply = _post(f"{AUTHORITY}/token", {"client_id": client_id(), "grant_type": "authorization_code",
                                                 "code": code, "redirect_uri": b["redirect"],
                                                 "code_verifier": b["verifier"], "scope": SIGN_IN_SCOPES}, post)
    if status != 200 or "access_token" not in reply:
        b["result"] = {"state": "failed",
                       "error": f"Microsoft sign-in failed: {reply.get('error_description') or reply.get('error') or status}"}
        raise RuntimeError(b["result"]["error"])
    address = signed_in_as(reply, b["hint"])
    if not address:
        b["result"] = {"state": "failed", "error": "Microsoft didn't say which account signed in. Type the address and try again."}
        raise RuntimeError(b["result"]["error"])
    _keep(address, reply)
    b["result"] = {"state": "signed_in", "address": address}
    return address


def browser_result(state):
    """None while waiting; else {"state": "signed_in"|"failed"|"done", ...} for the waiting page."""
    b = _browser.get(state or "")
    if not b:
        return {"state": "failed", "error": "That sign-in isn't running any more. Start again."}
    if not b["result"] and time.time() > b["expires"]:
        return {"state": "failed", "error": "The sign-in wasn't finished in time. Start again."}
    return b["result"]


def browser_set(state, result):
    if state in _browser:
        _browser[state]["result"] = result


def start(address, post=None):
    """Begin signing in with a code: {"code", "url", "device", "interval", "message"} to show the person."""
    _need_id()
    status, reply = _post(f"{AUTHORITY}/devicecode", {"client_id": client_id(), "scope": SIGN_IN_SCOPES}, post)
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
        p["address"] = signed_in_as(reply, p["address"])
        if not p["address"]:
            raise RuntimeError("Microsoft didn't say which account signed in. Type the address and try again.")
        _keep(p["address"], reply)
        _done[device] = p["address"]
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


_done = {}  # device code -> address that signed in


def address_for(device):
    p = _pending.get(device)
    return _done.get(device) or (p["address"] if p else "")
