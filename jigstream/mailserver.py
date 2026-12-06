"""Which mail server each inbox uses, and signing in to it.

BotTrack started on Gmail only. Any inbox that speaks IMAP works now: Gmail, Outlook/Hotmail, Yahoo, iCloud, AOL,
Zoho, GMX, Fastmail, Proton (through Proton Mail Bridge) or any other host. Each inbox keeps its own server in the
sealed MAIL_SERVERS setting; an inbox saved before that (always Gmail or Google Workspace) keeps using IMAP_HOST.

Outlook.com and Microsoft 365 are moving off passwords, so those inboxes can sign in with Microsoft instead
(msauth.py, XOAUTH2); their saved "password" is then the marker OAUTH_MICROSOFT.
"""

import base64
import imaplib
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass

logger = logging.getLogger("jigstream.mailserver")

OAUTH_MICROSOFT = "oauth-microsoft"  # stands in for the password of an inbox that signs in with Microsoft


@dataclass
class Server:
    host: str
    port: int = 993
    security: str = "ssl"  # ssl (port 993), starttls (port 143) or none (only for a bridge on this computer)
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "ssl"
    provider: str = "custom"

    @property
    def label(self):
        return NAMES.get(self.provider, "Other") if self.provider != "custom" else self.host


PRESETS = {
    "gmail": Server("imap.gmail.com", 993, "ssl", "smtp.gmail.com", 465, "ssl", "gmail"),
    "outlook": Server("outlook.office365.com", 993, "ssl", "smtp-mail.outlook.com", 587, "starttls", "outlook"),
    "yahoo": Server("imap.mail.yahoo.com", 993, "ssl", "smtp.mail.yahoo.com", 465, "ssl", "yahoo"),
    "icloud": Server("imap.mail.me.com", 993, "ssl", "smtp.mail.me.com", 587, "starttls", "icloud"),
    "aol": Server("imap.aol.com", 993, "ssl", "smtp.aol.com", 465, "ssl", "aol"),
    "zoho": Server("imap.zoho.com", 993, "ssl", "smtp.zoho.com", 465, "ssl", "zoho"),
    "gmx": Server("imap.gmx.com", 993, "ssl", "mail.gmx.com", 587, "starttls", "gmx"),
    "fastmail": Server("imap.fastmail.com", 993, "ssl", "smtp.fastmail.com", 465, "ssl", "fastmail"),
    # Proton only speaks IMAP through its Bridge app, which runs on this computer with its own certificate.
    "proton": Server("127.0.0.1", 1143, "starttls", "127.0.0.1", 1025, "starttls", "proton"),
}
NAMES = {"gmail": "Gmail", "outlook": "Outlook / Hotmail / Microsoft 365", "yahoo": "Yahoo", "icloud": "iCloud",
         "aol": "AOL", "zoho": "Zoho", "gmx": "GMX", "fastmail": "Fastmail", "proton": "Proton (Bridge)",
         "custom": "Other (type the server)"}

# What each provider's app passwords are called and where they're made, for the Setup page.
HELP = {
    "gmail": ("a 16-letter app password (2-Step Verification must be on)", "https://myaccount.google.com/apppasswords"),
    "outlook": ("Sign in with Microsoft below, or an app password if your account still allows one",
                "https://account.microsoft.com/security"),
    "yahoo": ("an app password (Account security, Generate app password)", "https://login.yahoo.com/account/security"),
    "icloud": ("an app-specific password (Sign-In and Security, App-Specific Passwords)", "https://account.apple.com"),
    "aol": ("an app password (Account security, Generate app password)", "https://login.aol.com/account/security"),
    "zoho": ("an app-specific password, with IMAP turned on in Zoho Mail settings", "https://accounts.zoho.com"),
    "gmx": ("your GMX password, with IMAP turned on in GMX settings (POP3 & IMAP)", "https://www.gmx.com"),
    "fastmail": ("an app password with IMAP access (Settings, Privacy & Security)", "https://app.fastmail.com"),
    "proton": ("the password Proton Mail Bridge shows for this address (Bridge must be running)",
               "https://proton.me/mail/bridge"),
}

# Address domains whose server is known without asking anyone. Anything else is looked up when it's added.
DOMAINS = {
    "gmail.com": "gmail", "googlemail.com": "gmail",
    "outlook.com": "outlook", "msn.com": "outlook", "passport.com": "outlook",
    "ymail.com": "yahoo", "rocketmail.com": "yahoo",
    "icloud.com": "icloud", "me.com": "icloud", "mac.com": "icloud",
    "aol.com": "aol", "aim.com": "aol", "verizon.net": "aol",
    "zoho.com": "zoho", "zohomail.com": "zoho",
    "gmx.com": "gmx", "gmx.us": "gmx", "gmx.net": "gmx", "gmx.de": "gmx",
    "fastmail.com": "fastmail", "fastmail.fm": "fastmail",
    "proton.me": "proton", "protonmail.com": "proton", "pm.me": "proton",
}
# Country versions (hotmail.co.uk, yahoo.fr, live.ca ...) go by the first part of the domain.
FIRST_PART = {"hotmail": "outlook", "live": "outlook", "outlook": "outlook", "windowslive": "outlook",
              "yahoo": "yahoo"}
# Where a custom domain's mail is really hosted, read from its MX records (Google Workspace, Microsoft 365 ...).
MX_HOSTS = (("google.com", "gmail"), ("googlemail.com", "gmail"), ("outlook.com", "outlook"),
            ("yahoodns.net", "yahoo"), ("icloud.com", "icloud"), ("zoho.com", "zoho"), ("zoho.eu", "zoho"),
            ("messagingengine.com", "fastmail"), ("protonmail.ch", "proton"), ("gmx.net", "gmx"))


def domain_of(address):
    return (address or "").rsplit("@", 1)[-1].strip().lower()


def preset_for_domain(domain):
    name = DOMAINS.get(domain) or FIRST_PART.get(domain.split(".")[0])
    return PRESETS[name] if name else None


# ---------------------------------------------------------------------------------------------------------------
# Saved servers: MAIL_SERVERS = "address=provider;host;port;security;smtp_host;smtp_port;smtp_security, ..."

FIELDS = ("provider", "host", "port", "security", "smtp_host", "smtp_port", "smtp_security")


def parse_servers(value):
    out = {}
    for entry in (value or "").split(","):
        address, eq, rest = entry.strip().partition("=")
        parts = rest.split(";")
        if not eq or len(parts) != len(FIELDS) or not parts[1]:
            continue
        d = dict(zip(FIELDS, parts))
        try:
            out[address.strip().lower()] = Server(d["host"], int(d["port"]), d["security"], d["smtp_host"],
                                                  int(d["smtp_port"] or 465), d["smtp_security"] or "ssl",
                                                  d["provider"] or "custom")
        except ValueError:
            continue
    return out


def format_servers(servers):
    rows = []
    for address, s in servers.items():
        d = asdict(s)
        rows.append(f"{address.lower()}=" + ";".join(str(d[k]).replace(";", "").replace(",", "") for k in FIELDS))
    return ", ".join(rows)


def saved():
    return parse_servers(os.environ.get("MAIL_SERVERS", ""))


def save(address, server):
    from .config import save_env
    servers = saved()
    servers[address.lower()] = server
    save_env({"MAIL_SERVERS": format_servers(servers)})


def forget(address):
    from .config import save_env
    servers = saved()
    if servers.pop(address.lower(), None) is not None:
        save_env({"MAIL_SERVERS": format_servers(servers)})


def server_for(config, address):
    """The server an inbox uses: the one saved for it, else the known one for its domain, else IMAP_HOST (which
    is Gmail unless changed: inboxes added before other providers worked are Gmail or Google Workspace)."""
    hit = saved().get((address or "").lower())
    if hit:
        return hit
    preset = preset_for_domain(domain_of(address))
    if preset:
        return preset
    host = getattr(config, "imap_host", "") or "imap.gmail.com"
    if host == PRESETS["gmail"].host:
        return PRESETS["gmail"]
    return Server(host, int(os.environ.get("IMAP_PORT", 993) or 993), "ssl", provider="custom")


def is_gmail_server(server):
    return server.provider == "gmail" or server.host.endswith(("gmail.com", "googlemail.com"))


# ---------------------------------------------------------------------------------------------------------------
# Finding a server for a new address

def _get(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "BotTrack", "Accept": "application/dns-json, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(200_000)


def mx_hosts(domain, get=_get):
    """The domain's MX hosts, through DNS over HTTPS (no extra library). [] when it can't tell."""
    try:
        data = json.loads(get("https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode({"name": domain,
                                                                                               "type": "MX"})))
    except Exception as e:
        logger.info("MX lookup for %s failed: %s", domain, e)
        return []
    return [a.get("data", "").split()[-1].rstrip(".").lower() for a in data.get("Answer", []) if a.get("type") == 15]


def ispdb(domain, get=_get):
    """The IMAP and SMTP servers Thunderbird's public settings list gives for a domain, or None."""
    try:
        root = ET.fromstring(get(f"https://autoconfig.thunderbird.net/v1.1/{urllib.parse.quote(domain)}"))
    except Exception:
        return None
    imap = root.find(".//incomingServer[@type='imap']")
    if imap is None:
        return None
    smtp = root.find(".//outgoingServer[@type='smtp']")

    def sec(node, default):
        kind = (node.findtext("socketType") or "").upper() if node is not None else ""
        return {"SSL": "ssl", "STARTTLS": "starttls"}.get(kind, default)

    try:
        return Server(imap.findtext("hostname").strip(), int(imap.findtext("port") or 993), sec(imap, "ssl"),
                      (smtp.findtext("hostname") or "").strip() if smtp is not None else "",
                      int(smtp.findtext("port") or 465) if smtp is not None else 465, sec(smtp, "ssl"), "custom")
    except (AttributeError, ValueError):
        return None


def _answers(host, port, timeout=4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detect(address, get=_get, answers=_answers):
    """Best guess at the server for a new address: the known list, then where its MX records point (a custom domain
    on Google or Microsoft), then Thunderbird's public settings list, then imap./mail. on its own domain.
    Only the domain is looked up, never the address. None when nothing fits; the person can type the server."""
    domain = domain_of(address)
    preset = preset_for_domain(domain)
    if preset:
        return preset
    mx = mx_hosts(domain, get)
    for host in mx:
        for suffix, name in MX_HOSTS:
            if host == suffix or host.endswith("." + suffix):
                return PRESETS[name]
    for d in [domain] + sorted({".".join(h.split(".")[-2:]) for h in mx} - {domain}):
        found = ispdb(d, get)
        if found:
            return found
    for host in (f"imap.{domain}", f"mail.{domain}"):
        if answers(host, 993):
            return Server(host, 993, "ssl", host.replace("imap.", "smtp.", 1), 465, "ssl", "custom")
    return None


def from_form(form, address):
    """The server picked on the Setup form: a provider, Auto, or a typed host. (server, problem)."""
    provider = (form.get("provider") or "auto").strip().lower()
    if provider in PRESETS:
        return PRESETS[provider], None
    if provider == "custom":
        host = (form.get("host") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9.-]+", host or "-"):
            return None, "Type the IMAP server (like imap.example.com)."
        security = (form.get("security") or "ssl").strip().lower()
        security = security if security in ("ssl", "starttls", "none") else "ssl"
        try:
            port = int(form.get("port") or (993 if security == "ssl" else 143))
        except ValueError:
            return None, "The port is a number (993 for SSL, 143 for STARTTLS)."
        if security == "none" and host not in ("127.0.0.1", "localhost"):
            return None, "Unencrypted IMAP is only allowed to a bridge on this computer (127.0.0.1)."
        smtp = (form.get("smtp_host") or "").strip().lower()
        return Server(host, port, security, smtp if re.fullmatch(r"[a-z0-9.-]+", smtp or "-") else "", 465, "ssl",
                      "custom"), None
    found = detect(address)
    if not found:
        return None, (f"Couldn't find the mail server for {domain_of(address)}. Pick your provider, or choose "
                      "Other and type the IMAP server your provider lists.")
    return found, None


# ---------------------------------------------------------------------------------------------------------------
# Connecting and signing in

def _context(host):
    ctx = ssl.create_default_context()
    if host in ("127.0.0.1", "localhost", "::1"):  # Proton Bridge and similar use their own certificate locally
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def open_imap(server, timeout=30):
    """An IMAP connection to server, encrypted, not signed in yet."""
    if server.security == "ssl":
        if server.port == 993 and server.host not in ("127.0.0.1", "localhost"):
            return imaplib.IMAP4_SSL(server.host, timeout=timeout)
        return imaplib.IMAP4_SSL(server.host, server.port, ssl_context=_context(server.host), timeout=timeout)
    imap = imaplib.IMAP4(server.host, server.port, timeout=timeout)
    if server.security == "starttls":
        imap.starttls(ssl_context=_context(server.host))
    return imap


def xoauth2(address, token):
    return f"user={address}\x01auth=Bearer {token}\x01\x01"


def imap_login(imap, address, password):
    if password == OAUTH_MICROSOFT:
        from . import msauth
        token = msauth.access_token(address)
        return imap.authenticate("XOAUTH2", lambda _: xoauth2(address, token).encode())
    return imap.login(address, password)


def open_smtp(config, address, timeout=30):
    """An SMTP connection for sending from address (Send logs, shared learning, key requests)."""
    server = server_for(config, address)
    host = server.smtp_host or ("smtp." + server.host.split(".", 1)[-1] if server.host.startswith("imap.") else "")
    if not host:
        raise RuntimeError(f"No outgoing mail server is known for {address}.")
    if server.smtp_security == "ssl":
        return smtplib.SMTP_SSL(host, server.smtp_port or 465, context=_context(host), timeout=timeout)
    s = smtplib.SMTP(host, server.smtp_port or 587, timeout=timeout)
    s.ehlo()
    s.starttls(context=_context(host))
    s.ehlo()
    return s


def smtp_login(s, address, password):
    if password == OAUTH_MICROSOFT:
        from . import msauth
        token = msauth.access_token(address)
        code, resp = s.docmd("AUTH", "XOAUTH2 " + base64.b64encode(xoauth2(address, token).encode()).decode())
        if code != 235:
            raise smtplib.SMTPAuthenticationError(code, resp)
        return code, resp
    return s.login(address, password)

