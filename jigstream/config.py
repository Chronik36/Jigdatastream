"""Settings, read from environment variables or a local .env file."""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

# Broad on purpose: the model decides what is an order or a botting receipt, so the
# query only needs to skip mail that is clearly neither. Stripe, Paddle, Sellix, Shopify
# and whop cover how most proxy and bot sellers send receipts.
# What the sync reads: emails whose SUBJECT says order, receipt, shipping, cancel, refund, payment or a sale, or that
# come FROM a store, botting vendor or selling app. The same rule built your bookkeeping sheet (its Apps Script
# exporter), and it skips the newsletters that only mention "order" in their body: a whole mailbox gives a few
# thousand emails instead of a hundred thousand.
SUBJECT_WORDS = ("order", "ordered", "confirmation", "confirmed", "receipt", "invoice", "purchase", "preorder",
                 "pre-order", "shipped", "shipping", "shipment", "delivered", "delivery", "arrived", "arriving",
                 "tracking", "cancel", "canceled", "cancelled", "cancellation", "refund", "refunded",
                 "payment", "paid", "charge", "charged", "billing", "subscription", "renewal", "renewed", "license",
                 "proxies", "proxy", "sold", "payout", "earnings", "\"you won\"",
                 "\"selected in the drawing\"", "\"your purchase\"", "\"paid out\"", "buylist", "\"trade-in\"")
SENDER_WORDS = ("target", "amazon", "walmart", "samsclub", "costco", "pokemoncenter", "pokemon", "bandai", "toytime",
                "gotoytime", "dickssportinggoods", "dcsg", "kohls", "finalmouse", "kith", "fivebelow", "bestbuy", "topps",
                "funko", "wizards", "lowes", "whop", "stripe", "paddle", "sellix", "shopify", "shopifyemail",
                "payproglobal", "ebay", "mercari", "vinted", "tradepost", "stockx", "goat", "alias", "paypal",
                "venmo", "smspool", "quickpacket", "webshare", "pirateship", "usps", "ups", "fedex")
DEFAULT_QUERY = ("(" + " OR ".join([f"subject:{w}" for w in SUBJECT_WORDS] + [f"from:{w}" for w in SENDER_WORDS])
                 + ") -in:spam -in:trash")


# Settings that unlock something (inboxes, phones, backups, your signing key, API accounts). In .env they're kept
# sealed with the card key (wallet.py: the Keychain on a Mac, DPAPI on Windows), so the file alone gives none of
# them away; BotTrack opens them when it loads its settings.
SEALED_KEYS = {"GMAIL_ACCOUNTS", "GMAIL_APP_PASSWORD", "BOTTRACK_SIGNING_KEY", "PHONE_SECRET_KEY", "PHONE_PAIR_KEY",
               "PHONE_PAIR_TOPIC", "SYNC_TOPIC", "MAIL_SERVERS", "MAIL_OAUTH", "BACKUP_PASSWORD", "GITHUB_TOKEN", "DISCORD_BOT_TOKEN",
               "EBAY_CLIENT_SECRET", "BESTBUY_API_KEY", "USPS_CLIENT_SECRET", "UPS_CLIENT_SECRET", "FEDEX_SECRET_KEY"}
SEALED_PREFIX = "sealed:"
_sealed_checked = set()  # .env files already moved to sealed values in this run


def _fernet():
    from cryptography.fernet import Fernet
    from . import wallet
    return Fernet(wallet.key())


def seal(value):
    return SEALED_PREFIX + _fernet().encrypt(str(value).encode()).decode()


def unseal(value):
    """The plain value of a sealed setting (unchanged if it isn't sealed). Raises if the card key doesn't open it."""
    if not str(value).startswith(SEALED_PREFIX):
        return value
    return _fernet().decrypt(value[len(SEALED_PREFIX):].encode()).decode()


def plain_text(path=".env"):
    """The .env file as text with its sealed values opened (for checking what's saved)."""
    lines = []
    for line in Path(path).read_text().splitlines():
        key, eq, value = line.partition("=")
        lines.append(f"{key}={unseal(value)}" if eq and value.startswith(SEALED_PREFIX) else line)
    return "\n".join(lines) + "\n"


def _sealing_on():
    return os.environ.get("BOTTRACK_SEAL_ENV", "1") != "0"


def _read_env(p):
    pairs = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        pairs.append((key.strip(), value.strip().strip('"').strip("'")))
    return pairs


def load_dotenv(path=".env"):
    """Load KEY=VALUE lines into os.environ without overriding real env vars. Sealed values are opened; secrets
    still written in plain text (from before sealing existed) are sealed in the file the first time."""
    p = Path(path)
    if not p.exists():
        return
    pairs = _read_env(p)
    for key, value in pairs:  # plain settings first: one of them may say where the card key is
        if not value.startswith(SEALED_PREFIX):
            os.environ.setdefault(key, value)
    for key, value in pairs:
        if value.startswith(SEALED_PREFIX) and key not in os.environ:
            try:
                os.environ[key] = unseal(value)
            except Exception as e:  # the Keychain didn't answer, or a different card key: leave the file as it is
                logging.getLogger("jigstream.config").warning("couldn't open the saved %s: %s", key, type(e).__name__)
    resolved = str(p.resolve())
    if resolved in _sealed_checked or not _sealing_on():
        return
    _sealed_checked.add(resolved)
    plain = {k: v for k, v in pairs if k in SEALED_KEYS and v and not v.startswith(SEALED_PREFIX)}
    if plain:
        try:
            save_env(plain, path)
        except Exception as e:
            logging.getLogger("jigstream.config").warning("couldn't seal the saved passwords yet: %s", e)


def save_env(updates, path=".env"):
    """Set KEY=VALUE lines in the .env file (creating it, readable only by you) and in os.environ. Secrets are
    written sealed; a value that's already sealed (from a backup) is opened for os.environ."""
    p = Path(path)
    lines = p.read_text().splitlines() if p.exists() else []
    plain, written = {}, {}
    for k, v in updates.items():
        v = str(v)
        if v.startswith(SEALED_PREFIX):
            written[k] = v
            try:
                plain[k] = unseal(v)
            except Exception:  # sealed with a card key this computer doesn't have: kept, but can't be used
                logging.getLogger("jigstream.config").warning("couldn't open the %s being saved", k)
            continue
        plain[k] = v
        written[k] = seal(v) if k in SEALED_KEYS and v and _sealing_on() else v
    remaining = dict(written)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if not line.lstrip().startswith("#") and "=" in line and key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in remaining.items()]
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n")
    tmp.chmod(0o600)
    tmp.replace(p)
    for key, value in plain.items():
        os.environ[key] = value


def format_accounts(accounts):
    return ", ".join(f"{address}:{password}" for address, password in accounts)


def parse_accounts(value):
    """'a@gmail.com:app pass, b@gmail.com:app pass' -> [(address, password), ...]"""
    accounts = []
    for entry in (value or "").split(","):
        if ":" not in entry:
            continue
        address, password = entry.split(":", 1)
        if address.strip() and password.strip():
            accounts.append((address.strip(), password.replace(" ", "").strip()))
    return accounts


@dataclass
class Config:
    accounts: list = field(default_factory=list)  # [(address, app_password)], synced in order
    imap_host: str = "imap.gmail.com"
    mailbox: str = '"[Gmail]/All Mail"'
    search_query: str = DEFAULT_QUERY
    first_sync_days: int = 365  # how far back an inbox's first sync reaches
    days_back: int = None  # set by --days to override the above for one run
    full_history: bool = False  # set by --all: search the whole mailbox
    max_emails: int = 0  # per inbox per run; 0 means no limit

    llm_engine: str = "ollama"  # or "mlx" (Apple's engine; the Mac app runs whichever is chosen)
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "huihui_ai/qwen3-abliterated:14b"
    llm_api_key: str = "ollama"
    llm_timeout: int = 300  # a 14B model on a 16 GB Mac can take a while on long emails
    llm_adapter: str = ""  # an email reader trained on the Training page (MLX only)
    max_body_chars: int = 8000  # head and tail of a long email (extract.trim); every token costs time locally

    training_mode: bool = True  # status dropdowns on Orders; corrections become model examples
    use_examples: bool = True  # show saved corrections to the model before each email

    discord_bot_token: str = ""
    discord_channel_ids: list = field(default_factory=list)  # channels holding bot checkout webhooks

    @classmethod
    def from_env(cls):
        load_dotenv()
        env = os.environ.get
        c = cls()
        c.accounts = parse_accounts(env("GMAIL_ACCOUNTS", ""))
        if env("GMAIL_ADDRESS") and env("GMAIL_APP_PASSWORD"):
            single = (env("GMAIL_ADDRESS").strip(), env("GMAIL_APP_PASSWORD").replace(" ", ""))
            if single[0] not in [a for a, _ in c.accounts]:
                c.accounts.insert(0, single)
        c.imap_host = env("IMAP_HOST", c.imap_host)
        c.mailbox = env("IMAP_MAILBOX", c.mailbox)
        c.search_query = env("GMAIL_QUERY", c.search_query)
        c.first_sync_days = int(env("FIRST_SYNC_DAYS", c.first_sync_days))
        c.max_emails = int(env("MAX_EMAILS", c.max_emails))
        c.llm_base_url = env("LLM_BASE_URL", c.llm_base_url).rstrip("/")
        c.llm_model = env("LLM_MODEL", c.llm_model)
        c.llm_engine = env("LLM_ENGINE", c.llm_engine)
        c.llm_api_key = env("LLM_API_KEY", c.llm_api_key)
        c.llm_timeout = int(env("LLM_TIMEOUT", c.llm_timeout))
        c.llm_adapter = env("LLM_ADAPTER", "") if c.llm_engine == "mlx" else ""
        c.max_body_chars = int(env("MAX_BODY_CHARS", c.max_body_chars))
        c.training_mode = env("TRAINING_MODE", "1") == "1"
        c.use_examples = env("USE_TRAINING_EXAMPLES", "1") == "1"
        c.discord_bot_token = env("DISCORD_BOT_TOKEN", "").strip()
        c.discord_channel_ids = [x.strip() for x in env("DISCORD_CHANNEL_IDS", "").split(",") if x.strip()]
        return c
