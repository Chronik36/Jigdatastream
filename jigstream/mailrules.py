"""Built-in subject templates: how the big stores word each kind of order email, so every BotTrack copy sorts
them the same way without loading a sheet. Each rule is a store's domain, a subject pattern and what emails
like it are ("order", "shipped", "cancelled", "partial" or "refunded"), the same answers a bookkeeping sheet
gives (see booktrain.LABELS). Rules only: store wording, never anyone's order numbers, names or amounts.

What the answer changes while reading (sync.process):
- "order": the confirmation, the only email whose total is the order's total.
- "shipped": news about an order you already have: joined to it without the AI, and never a price.
- "cancelled": the order it names is cancelled. "partial": one item cancelled, the order stays active.
- "refunded": money back, never the order's total.
A rule your own sheet taught for the same store and subject (Training > Learn from a sheet) wins.
"""
import re

_I = re.I

# (domain the sender resolves to, ending match; subject pattern; label). First match wins, so the narrow
# patterns (an item cancel) come before the broad ones (any cancel).
RULES = [
    # Target
    ("target.com", r"successfully cancel+ed an item|\bcancel+(ed)? (an|some|one|\d+) (of your )?items?\b", "partial"),
    ("target.com", r"^sorry, we had to cancel\b|^your order (#\s*\d+ )?(has been|was) cancel+ed|"
                   r"^we('ve| have) cancel+ed your order", "cancelled"),
    ("target.com", r"^thanks for shopping with us!? here'?s your order|^thanks for your (pre-?)?order\b|"
                   r"^your target order (#\s*\d+ )?(has been placed|is confirmed)", "order"),
    ("target.com", r"\barrives? (today|tomorrow)\b|\b(are|is) on (the|its|their) way\b|\bon the move\b|"
                   r"\bhas (shipped|arrived|been delivered)\b|^an item has arrived\b|\bready for pick ?up\b|"
                   r"\bdelivered\b|\bnew delivery date\b|\bdelivery (date|window) (update|change)", "shipped"),
    ("target.com", r"\brefund(ed)?\b|\breturn (received|processed)\b", "refunded"),
    # Amazon
    ("amazon.com", r"^ordered:? |^your amazon(\.com)? order (#\S+ )?(of|has been placed)\b", "order"),
    ("amazon.com", r"^(shipped|delivered|out for delivery|arriving( today| tomorrow)?):? |"
                   r"^delivery estimate update\b|^your (package|order) (was |has been )?(delivered|shipped)\b|"
                   r"^dropoff confirmed\b", "shipped"),
    ("amazon.com", r"^(advance )?refund (issued|on order)\b|^your refund\b|^return request confirmed\b", "refunded"),
    # Walmart
    ("walmart.com", r"^thanks for your (order|preorder|purchase)\b|^your walmart order (has been )?(placed|confirmed)",
     "order"),
    ("walmart.com", r"^(shipped|delivered|arrived|arriving|out for delivery)\b|^your (package|order|items?) "
                    r"(has |have |was |were )?(shipped|been delivered|arrived|arriving)", "shipped"),
    ("walmart.com", r"^(your )?refund\b|\bhas been refunded\b", "refunded"),
    # Sam's Club
    ("samsclub.com", r"^thanks for your (order|purchase)\b|^your sam'?s club order (#\s*\d+ )?(is confirmed|was placed)",
     "order"),
    ("samsclub.com", r"\b(has shipped|is on (the|its) way|has been delivered|ready for pick ?up)\b", "shipped"),
    # Best Buy
    ("bestbuy.com", r"^thanks for your order\b|^your best buy order (#\S+ )?(has been placed|is confirmed)", "order"),
    ("bestbuy.com", r"\b(has shipped|is on (the|its) way|was delivered|is ready for pick ?up)\b", "shipped"),
    ("bestbuy.com", r"^your order (#\S+ )?(has been|was) cancel+ed\b", "cancelled"),
    # Pokémon Center
    ("pokemoncenter.com", r"^(thank you for your order|order confirmation|your pok[eé]mon center order (#\S+ )?"
                          r"(is confirmed|has been received))", "order"),
    ("pokemoncenter.com", r"\b(has shipped|shipping confirmation|has been delivered)\b", "shipped"),
    ("pokemoncenter.com", r"\b(has been|was) cancel+ed\b|^order cancel+ation\b", "cancelled"),
]
_COMPILED = [(d, re.compile(p, _I), label) for d, p, label in RULES]


def label(email):
    """What the built-in templates say this email is, or None when no store rule fits."""
    from .booktrain import domain
    dom = domain(email.sender)
    subject = (email.subject or "").strip()
    for store, pattern, answer in _COMPILED:
        if (dom == store or dom.endswith("." + store)) and pattern.search(subject):
            return answer
    return None
