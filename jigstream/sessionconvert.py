"""Valor -> Polar converter: turns a Valor Target session export into a Polar AIO accounts file, so signed-in
Target accounts move from Valor to Polar without logging in again.

The conversion is the one from the SessionConverter app (github.com/Chronik36/SessionConverter, converter.py),
done here in memory: the session file, passwords and cookies are never saved by BotTrack and never logged.
Mac only, since the result holds passwords and sign-in cookies.

Also runs on its own: python -m jigstream.sessionconvert valor.json -o polar.json [--group NAME]
[--polar-ref polar.json] [--core-cookies-only]
"""
import argparse
import json
import logging
import random
import re
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, flash, redirect, render_template, request, Response

from . import download_type

logger = logging.getLogger("jigstream.sessionconvert")
bp = Blueprint("sessionconvert", __name__)

DEFAULT_GROUP = "New Targy 125"
# The cookies a Target sign-in needs; "core cookies only" keeps just these.
CORE_TARGET_COOKIES = ("accessToken", "idToken", "login-session", "refreshToken", "TealeafAkaSid", "visitorId")


class BadFile(ValueError):
    pass


def extract_cookies_list(session_obj):
    cookies_map = session_obj.get("cookies") or {}
    if not isinstance(cookies_map, dict):
        return []
    if isinstance(cookies_map.get("www.target.com"), list):
        return cookies_map["www.target.com"]
    for domain, entries in cookies_map.items():
        if "target.com" in domain and isinstance(entries, list):
            return entries
    for entries in cookies_map.values():
        if isinstance(entries, list):
            return entries
    return []


def build_cookie_string(cookie_entries, core_only=False):
    pairs, seen = [], set()
    for item in cookie_entries:
        if not isinstance(item, dict):
            continue
        name, value = item.get("Name"), item.get("Value")
        if not name or value is None or (core_only and name not in CORE_TARGET_COOKIES) or name in seen:
            continue
        seen.add(name)
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def id_map_from(polar_reference):
    """email -> account id from an earlier Polar export (a dict), so re-imported accounts keep their ids."""
    id_map = {}
    for acc in ((polar_reference or {}).get("polarExport") or {}).get("accounts") or []:
        email = (acc.get("username") or "").strip().lower()
        if email and acc.get("id"):
            id_map[email] = acc["id"]
    return id_map


def convert_valor_to_polar(valor_data, account_group=DEFAULT_GROUP, core_cookies_only=False, polar_reference=None):
    id_map = id_map_from(polar_reference)
    accounts_map = valor_data.get("accounts") or {}
    sessions_map = valor_data.get("sessions") or {}
    used_ids = set(id_map.values())
    polar_accounts = []
    for acc_key, acc_info in accounts_map.items():
        if not isinstance(acc_info, dict):
            continue
        email = (acc_info.get("email") or "").strip()
        polar_id = id_map.get(email.lower())
        while not polar_id:
            candidate = f"icebox-{random.randint(10000, 99999)}"
            if candidate not in used_ids:
                used_ids.add(candidate)
                polar_id = candidate
        session_obj = sessions_map.get(acc_info.get("id") or acc_key) or sessions_map.get(acc_key) or {}
        polar_accounts.append({
            "id": polar_id,
            "accountGroup": account_group,
            "username": email,
            "password": acc_info.get("password") or "",
            "type": valor_data.get("site") or "Target",
            "cookie": build_cookie_string(extract_cookies_list(session_obj), core_only=core_cookies_only),
        })
    exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return {"polarExport": {"version": 1, "kind": "accounts", "accountGroup": account_group,
                            "exportedAt": exported_at, "accounts": polar_accounts}}


def read_json(raw, what):
    try:
        data = json.loads(raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw)
    except (UnicodeDecodeError, ValueError):
        raise BadFile(f"The {what} isn't a JSON file.") from None
    if not isinstance(data, dict):
        raise BadFile(f"The {what} isn't the right kind of JSON file.")
    return data


def convert_bytes(valor_raw, group=DEFAULT_GROUP, core_only=False, reference_raw=None):
    """Valor export bytes -> (Polar JSON text, number of accounts). Raises BadFile with a plain reason."""
    valor = read_json(valor_raw, "Valor file")
    if not isinstance(valor.get("accounts"), dict) or not valor["accounts"]:
        raise BadFile("No accounts in that file. Export the sessions from Valor (Target) and pick that file.")
    reference = read_json(reference_raw, "Polar file") if reference_raw else None
    if reference is not None and not isinstance(reference.get("polarExport"), dict):
        raise BadFile("The Polar file isn't a Polar accounts export.")
    polar = convert_valor_to_polar(valor, group, core_only, reference)
    return json.dumps(polar, indent=2), len(polar["polarExport"]["accounts"])


def convert_file(input_path, output_path, account_group=DEFAULT_GROUP, core_cookies_only=False,
                 polar_reference_path=None):
    """Same call as SessionConverter's converter.convert_file: read Valor JSON, write Polar JSON, return the count."""
    ref = Path(polar_reference_path).read_bytes() if polar_reference_path and Path(polar_reference_path).exists() \
        else None
    text, n = convert_bytes(Path(input_path).read_bytes(), account_group, core_cookies_only, ref)
    Path(output_path).write_text(text, encoding="utf-8")
    return n


@bp.route("/convert")
def page():
    return render_template("convert.html", default_group=DEFAULT_GROUP, core=CORE_TARGET_COOKIES)


@bp.route("/convert", methods=["POST"])
def convert():
    valor = request.files.get("valor")
    ref = request.files.get("ref")
    group = (request.form.get("group") or "").strip()[:80] or DEFAULT_GROUP
    if not valor or not valor.filename:
        flash("Pick the Valor session file first.")
        return redirect("/convert")
    try:
        text, n = convert_bytes(valor.read(), group, bool(request.form.get("core")),
                                ref.read() if ref and ref.filename else None)
    except BadFile as e:
        flash(str(e))
        return redirect("/convert")
    logger.info("converted %d Valor account(s) to Polar", n)  # the count only, never the accounts
    name = re.sub(r"[^\w.-]+", "-", group).strip("-") or "accounts"
    return Response(text, mimetype=download_type("application/json"), headers={
        "Content-Disposition": f'attachment; filename="polar-{name}-{n}-accounts.json"', "Cache-Control": "no-store"})


def main(argv=None):
    p = argparse.ArgumentParser(description="Convert Valor Target sessions to Polar AIO JSON.")
    p.add_argument("input_json", type=Path)
    p.add_argument("-o", "--output", type=Path, required=True)
    p.add_argument("--group", default=DEFAULT_GROUP)
    p.add_argument("--polar-ref", type=Path, default=None)
    p.add_argument("--core-cookies-only", action="store_true")
    a = p.parse_args(argv)
    n = convert_file(a.input_json, a.output, a.group, a.core_cookies_only, a.polar_ref)
    print(f"Converted {n} account(s) -> {a.output}")


if __name__ == "__main__":
    main()
