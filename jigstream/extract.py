"""Turn an email into a structured order or botting expense using the local model."""

import logging
import re
from datetime import datetime

logger = logging.getLogger("jigstream.extract")

STATUSES = [
    "ordered", "processing", "shipped", "in_transit", "out_for_delivery",
    "delivered", "exception", "cancelled", "returned", "refunded", "unknown",
]
# Normal progress order. A status never moves back down this list; cancelled,
# returned, refunded and exception can replace any status.
PROGRESS = ["ordered", "processing", "shipped", "in_transit", "out_for_delivery", "delivered"]


def status_advances(old, new):
    if new in (None, "unknown") or new == old:
        return False
    if old in (None, "unknown") or new not in PROGRESS or old not in PROGRESS:
        return True
    return PROGRESS.index(new) > PROGRESS.index(old)
# shipping: postage, labels, boxes; supplies: sleeves, toploaders, tape; gas: driving to stores and shows
EXPENSE_CATEGORIES = ["proxy", "bot", "cook_group", "captcha", "server", "aco_service", "account", "shipping", "supplies",
                      "gas", "other"]
BILLING_PERIODS = ["one_time", "weekly", "monthly", "yearly"]
# Where people resell. Only a hint for the model: a sale from any other marketplace counts too, and you
# can add your own on the Profit goal tab or teach it with the Inbox's "Sale / payout" label.
SELL_PLATFORMS = ["StockX", "GOAT", "eBay", "Tradepost", "Mercari", "Vinted", "Alias"]
# Other ways a platform's name is written in senders and subjects ("Trade Post", tradepostapp.com).
SELL_ALIASES = {"Tradepost": r"trade[\s-]?post\w*"}

# Words that point at botting tools in general. There is deliberately no vendor list:
# new proxy and bot sellers appear all the time, so the model judges from content.
BOTTING_WORDS = re.compile(
    r"\b(prox(y|ies)|residential|isp|datacenter|\d+\s?gb\b|aio|sneaker bot|retail bot|bot key|"
    r"license key|renewal|cook ?group|discord|whop|captcha|vps|server|aco|checkout service)\b",
    re.I,
)
MONEY = re.compile(r"(?:[$\u00a3\u20ac]\s?\d[\d,]*(?:\.\d{2})?|\b\d[\d,]*\.\d{2}\s?(?:USD|EUR|GBP|CAD)\b)")
PURCHASE_WORDS = re.compile(
    r"\b(order|receipt|invoice|payment|paid|charged?|subscription|renew(al|ed)?|purchase[ds]?|"
    r"total|billing|shipped|shipping|delivered|delivery|tracking|cancel+ed|refund(ed)?|return(ed)?|"
    r"sold|payouts?|paid out|earnings|cash ?out|trade[- ]?ins?|buylist|offer accepted|deposit(ed)?|"
    r"transfer(red)?|store credit)\b",
    re.I,
)

SYSTEM_PROMPT = f"""You read one email and extract purchase data as JSON. Reply with JSON only.

Decide "kind":
- "order": a purchase of physical goods from a store (order confirmation, shipping notice, delivery notice, cancellation, refund, return).
- "botting_expense": a receipt for tools used for retail botting or reselling automation. Judge from what was bought, not who sent it, because new sellers appear all the time. Examples: proxies (residential, ISP, datacenter, per-GB data plans), bot software licenses, keys or renewals, cook group or Discord memberships (often sold through whop.com), captcha solving credits, servers/VPS, ACO (auto-checkout) services, aged or generated accounts.
- "sale": you SOLD something on a resale marketplace or selling app ({", ".join(SELL_PLATFORMS)}, or any other) and are being paid: "you sold", "you made the sale", "your item sold", "payout sent", "you've been paid", "cash out". Selling or trading in to a buyback app or shop is a sale too (Tradepost, a card shop's buylist): "trade-in complete", "offer accepted", "we received your cards", "payment sent", "store credit added"; the amount you get is the payout. Buying on eBay or similar is an "order", not a sale.
- "other": anything else: marketing, newsletters, account notices, receipts unrelated to retail or botting. Food and grocery orders are "other" too: food delivery apps, takeout, a restaurant's online order, a coffee or meal receipt, grocery delivery or pickup, a grocery store receipt. Payment reminders, unpaid or upcoming invoices and "your plan will renew" notices are "other": only money actually charged counts.

For orders, a cancellation email ("your order was cancelled", "we couldn't process your order") is kind "order" with shipping_status "cancelled", and its order_number is the order it cancels. Copy the order number exactly as written.

For botting expenses, "vendor" is the business that sold the product, not the payment processor. If the receipt comes from Stripe, PayPal, Paddle, Sellix, Shopify, Whop, Gumroad or similar, use the product's or community's own name shown in the receipt (for whop.com, the community or product name). Only use the processor's name if no other seller is named.

JSON keys. Leave out any key that is unknown or doesn't apply to the kind, and never invent values; for kind "other" reply {{"kind": "other"}} and nothing more:
{{
  "kind": "order" | "botting_expense" | "sale" | "other",
  "retailer": store or brand name for orders,
  "order_number": string,
  "order_date": "YYYY-MM-DD",
  "items": [{{"name": string, "quantity": number, "price": number}}] (only what was bought in this order; never products from "you may also like", "recommended for you", "recently viewed" or other suggestions),
  "total": number (the amount actually paid, e.g. "Total", "Amount paid", "Amount charged"; for expenses too),
  "currency": "USD" or other ISO code,
  "shipping_address": full address as one string,
  "shipping_name": the name the order ships to (recipient), as written,
  "tracking_number": string,
  "carrier": "UPS" | "USPS" | "FedEx" | "DHL" | "Amazon" | "OnTrac" | other,
  "shipping_status": one of {STATUSES},
  "estimated_delivery": "YYYY-MM-DD",
  "vendor": seller name for botting expenses,
  "expense_category": one of {EXPENSE_CATEGORIES},
  "billing_period": one of {BILLING_PERIODS},
  "description": short description of what was bought (botting expenses),
  "platform": where you sold it, for sales (e.g. "StockX"),
  "sale_price": number, the price the item sold for (sales),
  "fees": number, fees the platform took (sales),
  "payout": number, what you receive after fees (sales),
  "size": string, the item's size if shown (sales)
}}"""

def _schema():
    """The reply's shape, for engines with structured output (Ollama): every key the prompt lists, kind required."""
    text, num = {"type": ["string", "null"]}, {"type": ["number", "null"]}
    day = {"type": ["string", "null"], "description": "YYYY-MM-DD"}
    props = {
        "kind": {"type": "string", "enum": ["order", "botting_expense", "sale", "other"]},
        "retailer": text, "order_number": text, "order_date": day,
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "quantity": num, "price": num}, "required": ["name"]}},
        "total": num, "currency": text, "shipping_address": text, "shipping_name": text,
        "tracking_number": text, "carrier": text,
        "shipping_status": {"type": ["string", "null"], "enum": STATUSES + [None]},
        "estimated_delivery": day, "vendor": text,
        "expense_category": {"type": ["string", "null"], "enum": EXPENSE_CATEGORIES + [None]},
        "billing_period": {"type": ["string", "null"], "enum": BILLING_PERIODS + [None]},
        "description": text, "platform": text, "sale_price": num, "fees": num, "payout": num, "size": text,
    }
    return {"type": "object", "properties": props, "required": ["kind"]}


REPLY_SCHEMA = _schema()


TRACKING_PATTERNS = [
    ("UPS", re.compile(r"\b1Z[0-9A-Z]{16}\b")),
    ("Amazon", re.compile(r"\bTBA\d{12}\b")),
    ("USPS", re.compile(r"\b9[2-5]\d{20}\b")),
    ("USPS", re.compile(r"\b[A-Z]{2}\d{9}US\b")),
]


def find_tracking(text):
    """Return (tracking_number, carrier) for the first tracking number in text: any carrier format whose check
    digit is right (tracknum.py), else the older loose patterns."""
    from . import tracknum
    found = tracknum.find_all(text or "")
    if found:
        return found[0]
    compact = re.sub(r"(?<=\d) (?=\d)", "", text or "")
    for carrier, pattern in TRACKING_PATTERNS:
        m = pattern.search(compact)
        if m:
            return m.group(0), carrier
    m = re.search(r"fedex[^\n]{0,80}?\b(\d{12}|\d{15})\b", compact, re.I)
    if m:
        return m.group(1), "FedEx"
    return None, None


CARRIER_LINK = re.compile(r"(ups|usps|fedex|dhl|ontrac|lasership|narvar|aftership|parcelsapp|ontracshipping|"
                          r"canadapost|purolator)\.(com|net|io|ca)", re.I)


def find_tracking_url(text, tracking):
    """A carrier tracking link from the email (mail.py keeps them as [url])."""
    urls = re.findall(r"\[(https?://[^\]\s]+)\]", text or "")
    if tracking:
        for url in urls:
            if tracking in url.replace("%20", "").upper():
                return url
    for url in urls:
        if CARRIER_LINK.search(url.split("/")[2] if url.count("/") >= 2 else url):
            return url
    return None


def carrier_for(tracking):
    if not tracking:
        return None
    from . import tracknum
    carrier = tracknum.identify(tracking)[0]
    if carrier:
        return carrier
    for carrier, pattern in TRACKING_PATTERNS:
        if pattern.fullmatch(tracking):
            return carrier
    return None


def looks_like_purchase(email):
    """Cheap pre-pass: skip mail with no purchase wording next to a price or tracking number."""
    text = f"{email.subject}\n{email.body[:20000]}"
    if not PURCHASE_WORDS.search(text):
        return False
    if cancel_signal(email) == "cancelled" and find_order_number(email):
        return True  # "Your order #123 was cancelled" often shows no price at all
    return bool(MONEY.search(text) or find_tracking(text)[0] or RECEIPT_TOTAL.search(text))


# A store receipt's total line, which often has no $ sign: "TOTAL      55.96".
RECEIPT_TOTAL = re.compile(r"\b(sub ?total|total|amount|balance)\b[^\n\d]{0,30}\d[\d,]*\.\d{2}\b", re.I)


# What a real purchase email shows: an order or confirmation number, a receipt, a payment, shipping news. An ad
# listing products with prices ("New this week: Pokemon 151 booster $4.99, shop now") shows none of these, so it is
# never an order, whatever the model read from it.
PROOF_WORDS = re.compile(
    r"\b(thanks?( you)? for (your |the )?(order|purchase|payment|shopping with us today)|"
    r"order (confirm\w*|received|placed|summary|details|number|no\.?|total)|confirmation (number|no\.?)|"
    r"(e-?)?receipt|invoice (number|no\.?|#)|you paid|amount (paid|charged)|total (paid|charged)|"
    r"payment (received|confirmed|successful|method|details)|paid (with|by|using)|charged to|card ending|"
    r"ending in \d{4}|change due|transaction (id|number|date)|auth(orization)? code|"
    r"(has|have|was|were) shipped|shipped (on|via|with)|(was|were|been) delivered|out for delivery|in transit|"
    r"ready for pick ?up|(was|were|been) picked up|your (order|package|purchase|items?)( from [^\n.]{1,60}?)? (has|have|was|were|is|are)\b|"
    r"we('ve| have) received your order|(items?|products?) (in|from) your order|cancel+ed|refund(ed)?)\b"
    r"|(order|confirmation|invoice|transaction)\s*#|\*{2,}\s?\d{4}\b|\bx{3,}\d{4}\b",
    re.I)


def purchase_proof(email):
    """Whether the email shows a real purchase (see PROOF_WORDS), not just products and prices."""
    text = f"{email.subject}\n{(email.body or '')[:20000]}"
    return bool(PROOF_WORDS.search(text) or find_tracking(text)[0] or cancel_signal(email)
                or find_order_number(email))


# Food and restaurant orders (delivery apps, takeout, a restaurant's online ordering) are not retail orders. Told
# apart by what the email says, never by a list of apps or restaurants: a courier tip, "your food is on its way",
# a restaurant, menu-style items. Delivery apps also bring things from stores, so a tip alone is not enough.
FOOD_SURE = re.compile(
    r"\b(your (food|meal|dinner|lunch|breakfast)( order)? (is|was|has been|will be) (on (its|the) way|ready|"
    r"being prepared|picked up|delivered|arriving)|enjoy your (meal|food)|bon app[eé]tit|"
    r"(the )?restaurant (is|has) (preparing|accepted|confirmed|started)|preparing your (food|meal)|"
    r"(food|meal) (delivery|order) (confirmation|receipt)|order (is )?ready for (pick ?up|takeout) at the restaurant)\b",
    re.I)
FOOD_PLACE = re.compile(
    r"\b(restaurants?|takeout|take-out|carry-?out|dine-?in|your meal|your food|menu items?|pizzeria|taqueria|"
    r"eatery|food (delivery|order))\b", re.I)
FOOD_COURIER = re.compile(
    r"\b((driver|dasher|courier|delivery person|rider|shopper)( tip|'s tip)|tip (for|to) (your|the) "
    r"(driver|dasher|courier|rider)|your (dasher|courier|driver) (is|has)|leave at door|hand it to me)\b", re.I)
FOOD_ITEMS = re.compile(
    r"\b(pizzas?|burgers?|cheeseburgers?|fries|wings|tacos?|burritos?|burrito bowls?|sandwich(es)?|sushi|"
    r"ramen|pho|noodles|pasta|salads?|nuggets|tenders|chicken|quesadillas?|nachos|curry|fried rice|dumplings|"
    r"bagels?|donuts?|doughnuts?|smoothies?|milkshakes?|lattes?|iced coffee|fountain drink|lemonade|"
    r"combo meal|kids meal|appetizers?|entr[eé]es?|extra sauce|no onions?|well done)\b", re.I)


# Ready-for-pickup wording: retail stores say it too, so it only counts with food items next to it.
FOOD_PICKUP = re.compile(r"\b(ready for (pick ?up|pickup)|ready to (pick ?up|be picked up)|pick ?up time|order ahead|"
                         r"mobile order|curbside)\b", re.I)
MEAL_WORDS = re.compile(r"\b(value meal|combo|meal|soda|coke|diet coke|sprite|pepsi|dr\.? pepper|fountain drinks?|soft drinks?|hot dogs?|french fries)\b", re.I)
# Words of retail things that share a food word ("Frozen" dolls, poker chips, a coffee maker, a pizza oven).
NOT_FOOD = re.compile(r"\b(toys?|dolls?|figures?|figurines?|plush|cards?|booster|box|set|packs?|tins?|games?|lego|"
                      r"funko|books?|shirts?|tee|hoodie|shoes?|sneakers?|maker|machine|oven|cutter|bins?|case|kit|"
                      r"bundle|collection|blind bag|keychain|squishy|squishmallow|needoh|console|controller|edition)\b",
                      re.I)


def food_items_only(result):
    """Whether every item the model read is restaurant food (a burger, fries, a latte, a combo meal), with no carrier
    tracking: dinner that got past the wording checks. Needs at least one item; any other item keeps it an order."""
    items = [i.get("name") or "" for i in (result.get("items") or []) if isinstance(i, dict)]
    if not items or result.get("tracking_number"):
        return False
    return all(n.strip() and (FOOD_ITEMS.search(n) or MEAL_WORDS.search(n)) and not NOT_FOOD.search(n) for n in items)


def food_order(email):
    """Whether the email is a food or restaurant order (delivery app, takeout, a restaurant's own ordering),
    which BotTrack leaves out of Orders. Judged from wording, so it works for any app or restaurant."""
    text = f"{email.subject}\n{(email.body or '')[:20000]}"
    if find_tracking(text)[0]:
        return False  # a parcel with carrier tracking is a shipped order, not dinner
    if FOOD_SURE.search(text):
        return True
    foods = {m.group(0).lower().rstrip("s") for m in FOOD_ITEMS.finditer(text)}
    place, courier = bool(FOOD_PLACE.search(text)), bool(FOOD_COURIER.search(text))
    return (place and (courier or len(foods) >= 2)) or ((courier or FOOD_PICKUP.search(text)) and len(foods) >= 2)


# Grocery orders (delivery, pickup or an in-store receipt of everyday food) are left out too, unless they name a
# resale word. Again judged from wording only: grocery talk ("your grocery order", substitutions, your shopper)
# with groceries, or a basket that is mostly groceries.
GROCERY_SURE = re.compile(
    r"\b(grocer(y|ies)|your shopper|substitut(ed|ion|ions|e)|replaced (it )?with|produce|bag fee|bottle deposit|"
    r"ebt|snap eligible|per lb|/ ?lb\b|lb @)", re.I)
GROCERY_ITEMS = re.compile(
    r"\b(milk|eggs|bread|bananas?|apples?|avocados?|tomato(es)?|onions?|potato(es)?|lettuce|spinach|carrots?|"
    r"broccoli|berries|strawberries|grapes|lemons?|limes?|cheese|butter|yogurt|cereal|oatmeal|crackers|chips|"
    r"juice|sparkling water|ground beef|chicken breasts?|chicken thighs|bacon|sausage|ham|turkey|steak|salmon|"
    r"shrimp|rice|flour|sugar|ground coffee|coffee beans|frozen|deli|creamer|tortillas|peanut butter|jelly|"
    r"ketchup|mayo|mayonnaise|salsa|hummus|cookies|ice cream|soup|beans)\b", re.I)


def grocery_order(email):
    """Whether the email is a grocery order (delivery, pickup or store receipt of everyday food)."""
    text = f"{email.subject}\n{(email.body or '')[:20000]}"
    if find_tracking(text)[0]:
        return False
    items = {m.group(0).lower() for m in GROCERY_ITEMS.finditer(text)}
    return bool(GROCERY_SURE.search(text) and items) or len(items) >= 4


def food_kind(email):
    """'food' for a restaurant or food delivery order, 'grocery' for groceries, else None. Both stay out of
    Orders unless they name a resale word."""
    return "food" if food_order(email) else "grocery" if grocery_order(email) else None


def botting_signals(email):
    words = {m.group(0).lower() for m in BOTTING_WORDS.finditer(f"{email.subject}\n{email.body[:6000]}")}
    return sorted(words)[:8]


TOTAL_LINE = re.compile(r"(amount (paid|charged|due)|total( paid| charged| due| amount)?|grand total|order total|"
                        r"you paid|payment amount|charged|paid)\b", re.I)
MONEY_VALUE = re.compile(r"(?:(?:US|CA|A)?[$\u00a3\u20ac]\s?(\d[\d,]*(?:\.\d{1,2})?)|"
                         r"(?<![\d.,])(\d[\d,]*(?:\.\d+|,\d{2})?)\s?(?:USD|EUR|GBP|CAD|[$\u00a3\u20ac])(?![\w\d])|"
                         r"\b(?:USD|EUR|GBP|CAD)\s?(\d[\d,]*(?:\.\d{1,2})?))")

NOT_A_CHARGE = re.compile(r"\b(reminder|past due|overdue|unpaid|due (soon|on|date)|upcoming (payment|invoice|renewal)|"
                          r"will (renew|be charged|expire)|payment failed|failed payment|expires? (in|soon|on|today|tomorrow)|"
                          r"expiring|about to expire|has expired)\b", re.I)
PAID_WORDS = re.compile(r"\b(receipt|paid|payment (received|successful|confirmed)|thank you for your (payment|purchase|order))\b", re.I)


def _amount_of(m):
    raw = next(g for g in m.groups() if g)
    if re.fullmatch(r"\d{1,3}(\.\d{3})*,\d{2}|\d+,\d{2}", raw):  # 110,00 or 1.234,50 (European)
        raw = raw.replace(".", "").replace(",", ".")
    return round(float(raw.replace(",", "")), 2)  # Amazon writes "41.9 USD" and "122.39999999999999 USD"


def find_total(text, guess=True):
    """The amount paid, read straight from the email when the model didn't give one: the money on or
    just after a Total / Amount paid line (the last such line wins, as subtotals come first). guess=False
    leaves out the guess from an email with no such line (its only price, or the price it repeats), which a
    shipping or delivery notice must never get: its one price is an item's, not what you paid."""
    # Receipt HTML is nested tables; their empty cells leave "| |" lines that would hide the amount
    # sitting a few rows under its label.
    lines = [l.strip(" |") for l in (text or "").splitlines()]
    lines = [l for l in lines if re.search(r"\w", l)]
    found = None
    for i, line in enumerate(lines):
        if not TOTAL_LINE.search(line) or re.search(r"\bsub ?-?total\b", line, re.I):
            continue
        for candidate in (line[TOTAL_LINE.search(line).start():], *lines[i + 1:i + 4]):
            m = MONEY_VALUE.search(candidate)
            if m:
                found = _amount_of(m)
                break
    if found is None and guess:
        amounts = [_amount_of(m) for m in MONEY_VALUE.finditer(text or "")]
        amounts = [a for a in amounts if a > 0]
        if amounts:
            top = max(set(amounts), key=lambda a: (amounts.count(a), a))
            # One price in the whole email, or the price repeated (item, total, paid) that is also the largest.
            if len(set(amounts)) == 1 or (amounts.count(top) >= 2 and top == max(amounts)):
                found = top
    return found


def _money(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"-?\d[\d,.]*", str(value))
    if not m:
        return None
    raw = m.group(0).rstrip(".,")
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})*,\d{2}|-?\d+,\d{2}", raw):  # 45,00 or 1.234,50 (European)
        raw = raw.replace(".", "").replace(",", ".")
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def amounts_in(text):
    """Every money amount written in the email."""
    return {round(_amount_of(m), 2) for m in MONEY_VALUE.finditer(text or "")}


def check_cents(price, text):
    """A price the email only shows with a decimal point in it: 4500 read from $45.00."""
    if price is None:
        return None
    shown = amounts_in(text)
    return round(price / 100, 2) if shown and round(price, 2) not in shown and round(price / 100, 2) in shown else price


def check_total(total, text, guess=True):
    """The model's total held against the email it read. A total the email never shows is a misread: most often
    the cents run together with the dollars ($45<sup>00</sup> read as 4500), so the same number with the decimal
    put back wins when the email shows it; otherwise the email's own Total line; otherwise none at all. A price
    is never kept that the email doesn't show: an email with no money in it has no total."""
    if total is None:
        return None
    if written(total, text):
        return total
    if written(round(total / 100, 2), text):
        return round(total / 100, 2)
    return find_total(text, guess) if amounts_in(text) else None


def written(value, text):
    """True when the email shows this amount: with a currency sign, or as a bare receipt number (26.98, 1,210.50)."""
    if round(value, 2) in amounts_in(text):
        return True
    forms = {f"{value:.2f}", f"{value:,.2f}"}
    return any(re.search(rf"(?<![\d.,]){re.escape(f)}(?![\d])", text or "") for f in forms)


def shown_amount(value, text):
    """value when the email shows that amount (or it with the decimal put back), else None."""
    if value is None:
        return None
    if written(value, text) or (value == 0 and not amounts_in(text)):
        return value
    return round(value / 100, 2) if written(round(value / 100, 2), text) else None


# A shipping or delivery notice: it tells you a package moved, and any price in it is an item's, never what the
# order cost. Its total comes only from a labelled Total line; otherwise the order confirmation gives it.
SHIP_NOTICE = re.compile(
    r"\b(has|have) (arrived|shipped|been delivered|been shipped)|\barrived\b|\barriving\b|\babout to (arrive|ship)|"
    r"\bdelivered\b|\bout for delivery\b|\bon (its|their|the) way\b|\bshipped\b|\bshipping (confirmation|update|"
    r"notification)|\bshipment\b|\bin transit\b|\btracking (number|info|update)|\bready for pick ?up\b|"
    r"\bpicked up\b|\bdelivery (update|scheduled|attempt|exception)|\bpackage\b", re.I)
CONFIRMATION = re.compile(r"\b(order (confirm\w*|received|placed)|thanks? (you )?for (your )?(order|purchase)|"
                          r"receipt|invoice|we('ve| have) (got|received) your order|ordered \d+ items?|your order of)\b",
                          re.I)


# Other news about an order that isn't what it cost: a cancel (whole or one item), a delay, a new delivery date.
OTHER_NOTICE = re.compile(r"\bcancel+(ed|ation|ing)?\b|\bdelay(ed)?\b|\bnew (estimated )?delivery date\b|"
                          r"\b(running|arrive) late\b|\blater than expected\b|\bhad to cancel\b|"
                          r"\barrives? (today|tomorrow|soon)\b|\bdelivery estimate\b|\bapproval required\b|"
                          r"\breview\b|\bmeet your expectations\b|\breturn (request|label|started|received)\b|"
                          r"\bdrop-?off\b|\bupdate your payment\b|\brefund(ed)?\b", re.I)


def shipping_notice(email, label=None):
    """True for news about an order that is not the order itself, from its subject: shipped, delivered, delayed or
    cancelled (see SHIP_NOTICE, OTHER_NOTICE). Its total is never read from a price in it: the order confirmation
    gives that, as on your bookkeeping sheet. label is what the sheet says emails like it are ("order" makes it a
    confirmation, anything else a notice)."""
    if label in ("shipped", "order", "cancelled", "partial", "refunded"):
        return label != "order"
    subject = email.subject or ""
    return bool(SHIP_NOTICE.search(subject) or OTHER_NOTICE.search(subject)) and not CONFIRMATION.search(subject)


# Not a sale: a listing going live, or money you sent someone (a Zelle, Venmo or PayPal payment to a person).
NOT_A_SALE = re.compile(r"\b(has been listed|is (now )?listed|listing is live|you listed|listed for sale|your new listing|"
                        r"payment to [^\n]{1,60}? (is|was) (complete|sent)|you sent|you('ve| have) sent|money sent|"
                        r"request(ed)? (money|payment))\b", re.I)


def _date(value):
    if not value:
        return None
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%a, %b %d, %Y"):
        try:
            return datetime.strptime(s[:30], fmt).date().isoformat()
        except ValueError:
            pass
    m = re.match(r"\d{4}-\d{2}-\d{2}", s)
    return m.group(0) if m else None


def _str(value):
    if value is None:
        return None
    s = str(value).strip()
    return None if s.lower() in ("", "null", "none", "n/a", "unknown") else s


# Cancel and refund emails, read from the email itself so the model's guess can't miss them. A store's
# "cancel anytime" or "how to cancel" footer, or one item of several cancelled, isn't a cancelled order.
_CANT = r"(could ?n.t|could not|can.?not|ca n.t|was unable to|were unable to|(was|were|are|is) not able to|unable to)"
CANCEL_SUBJECT = re.compile(r"\bcancel+(ed|ation)\b|\bcancel+ing your order\b|\bwe('ve| have) cancel+ed\b|"
                            rf"\b(order|purchase)( #?\s?[\w-]+)? {_CANT} be (processed|fulfilled|completed|shipped)\b|"
                            rf"\b{_CANT} (fulfill|fill|complete|process|ship)( your| this)? (order|purchase)\b|"
                            r"\b(order|purchase)\b.{0,30}\bvoid(ed)?\b|\bvoided\b.{0,30}\b(order|purchase)\b|"
                            r"\bhad to cancel\b", re.I)
CANCEL_BODY = re.compile(r"\b(your |this )?(order|purchase)( #?\s?[\w-]+)? (has been|was|is|got|have been) cancel+ed\b|"
                         r"\bwe('ve| have) cancel+ed your (order|purchase)\b|\border cancel+ation\b|"
                         r"\bcancel+ation (confirmation|notice)\b|\byour order is cancel+ed\b|"
                         # "We had to cancel your order", "We canceled your order W123"
                         r"\bwe(('ve|'d| have| had)( been)?)? (had to |have had to |needed to |were forced to )?cancel+(ed)? "
                         r"(your|this|the) (order|purchase)\b|"
                         # "Order P0123 could not be completed and has been cancelled"
                         r"\b(order|purchase)\b[^.\n]{0,60}?\b(has been|have been|was|is|had been|got) "
                         r"(cancel+ed|voided)\b|\b(your |this )?order( #?\s?(?=[\w-]*\d)[\w-]+)? (has been|was) declined\b|"
                         rf"\b(order|purchase)( #?\s?[\w-]+)? {_CANT} be (processed|fulfilled|completed|shipped)\b|"
                         rf"\b{_CANT} (fulfill|fill|complete|process|ship)( your| this| the)? (order|purchase)\b", re.I)
# "If we have to cancel your order", "we may cancel": a policy line, not news.
CANCEL_IF = re.compile(r"\b(if|may|might|can|could|would|will|unless|in case|reserve the right|right to|in the event)\b"
                       r"[^.\n!?]{0,40}$", re.I)
PARTIAL_CANCEL = re.compile(r"\b(some|one|an?) (of (your|the) )?items?\b[^.\n]{0,40}\bcancel|\bpartial(ly)? cancel|"
                            r"\bitems? (were|was|have been|has been) cancel+ed\b", re.I)
NOT_CANCEL = re.compile(r"\b(noise|echo)[- ]cancel+(ing|ation|ed)\b|\bcancel+(ed)? (any ?time|at any time)\b|\b(how|want|wish|like|need) to cancel\b|"
                        r"\bcancel your (subscription|membership)\b|\brequest(ed)? (a |to )?cancel", re.I)
REFUND_SUBJECT = re.compile(r"\brefund(ed| issued| processed| confirmation| complete| on the way)?\b", re.I)
ORDER_NUMBER = re.compile(r"\border\s*(?:number|no\.?|num|id)?\s*[:#]?\s*#?\s*([A-Z0-9][A-Z0-9-]{4,})\b", re.I)


def cancel_signal(email):
    """'cancelled', 'refunded' or None, from what the email itself says (subject first, then its opening)."""
    subject, opening = email.subject or "", (email.body or "")[:1500]
    if PARTIAL_CANCEL.search(subject) or (not CANCEL_SUBJECT.search(subject) and PARTIAL_CANCEL.search(opening)):
        return None
    from .rulefields import ITEM_CANCEL, WHOLE_ORDER
    if ITEM_CANCEL.search(f"{subject}\n{opening}") and not WHOLE_ORDER.search(f"{subject}\n{opening}"):
        return None  # only an item was cancelled ("canceled an item from your order"): the order stays an order
    if CANCEL_SUBJECT.search(subject) and not NOT_CANCEL.search(subject):
        return "cancelled"
    for m in CANCEL_BODY.finditer(opening):
        if not NOT_CANCEL.search(m.group(0)) and not CANCEL_IF.search(opening[max(0, m.start() - 60):m.start()]):
            return "cancelled"
    if REFUND_SUBJECT.search(subject) and not re.search(r"\brefund (policy|request)\b", subject, re.I):
        return "refunded"
    return None


def find_order_number(email):
    """The order number the email shows (see rulefields.find_order_number), else the first "Order ..." word
    with a digit in it."""
    from . import rulefields
    found = rulefields.find_order_number(rulefields.INVISIBLE.sub("", email.subject or ""),
                                         rulefields.lines_of((email.body or "")[:8000]))
    if found:
        return found
    for text in (email.subject or "", (email.body or "")[:3000]):
        for m in ORDER_NUMBER.finditer(text):
            if re.search(r"\d", m.group(1)) and not re.search(r"ending in\s*$", text[:m.start()], re.I):
                return m.group(1)
    return None


def normalize(data, email):
    """Clean the model's output and fill gaps from the email itself."""
    kind = data.get("kind")
    if kind not in ("order", "botting_expense", "sale", "other"):
        kind = "other"

    email_day = email.date[:10] if email.date else None
    total = _money(data.get("total"))
    currency = (_str(data.get("currency")) or "USD").upper()[:3]

    if kind == "botting_expense" and NOT_A_CHARGE.search(email.subject or "") and not PAID_WORDS.search(email.subject or ""):
        kind = "other"  # a reminder or renewal notice, not money spent
    notice = kind == "order" and shipping_notice(email, data.get("_book_label"))
    if kind in ("botting_expense", "order"):
        if notice:  # as on your bookkeeping sheet, only the order confirmation says what an order cost: a
            total = None  # shipment's Total is that box's share, and any other price is an item's
        else:
            total = find_total(email.body) if total is None else check_total(total, email.body)
    if kind == "sale" and NOT_A_SALE.search(f"{email.subject}\n{(email.body or '')[:1500]}") \
            and not SOLD_WORDS.search(f"{email.subject}\n{(email.body or '')[:1500]}"):
        kind = "other"  # a listing that went live, or a payment you sent: no money came in

    if kind == "botting_expense":
        category = data.get("expense_category")
        if category not in EXPENSE_CATEGORIES:
            category = "other"
        period = data.get("billing_period")
        return {
            "kind": kind,
            "vendor": _str(data.get("vendor")) or _str(data.get("retailer")) or _sender_name(email.sender),
            "category": category,
            "description": _str(data.get("description")) or email.subject,
            "amount": total,
            "currency": currency,
            "date": _date(data.get("order_date")) or email_day,
            "order_number": _str(data.get("order_number")),
            "billing_period": period if period in BILLING_PERIODS else None,
        }

    if kind == "sale":
        items = [i for i in data.get("items") or [] if isinstance(i, dict) and _str(i.get("name"))]
        text = f"{email.subject}\n{email.body}"
        price, fees, payout = (shown_amount(_money(data.get(k)), text) for k in ("sale_price", "fees", "payout"))
        if payout is None and price is not None and fees is not None:
            payout = round(price - fees, 2)
        if price is None and payout is None:
            payout = shown_amount(total, text) if total is not None else find_total(email.body)
        return {
            "kind": "sale",
            "platform": _str(data.get("platform")) or _str(data.get("retailer")) or _sender_name(email.sender),
            "item": _str(items[0]["name"]) if items else _str(data.get("description")),
            "size": _str(data.get("size")),
            "sale_price": price,
            "fees": fees,
            "payout": payout,
            "currency": currency,
            "date": _date(data.get("order_date")) or email_day,
            "order_number": _str(data.get("order_number")),
        }

    signal = cancel_signal(email) if kind in ("order", "other") else None
    if kind == "other" and signal == "cancelled" and (data.get("order_number") or find_order_number(email)) \
            and re.search(r"\b(order|purchase)\b", f"{email.subject}\n{(email.body or '')[:1500]}", re.I) \
            and not re.search(r"\b(subscription|membership|plan|trial)\b", email.subject or "", re.I):
        kind = "order"  # an order cancellation the model filed as a plain notice
    if kind == "other":
        return {"kind": "other"}

    items = []
    for item in data.get("items") or []:
        if isinstance(item, dict) and _str(item.get("name")):
            items.append({
                "name": _str(item.get("name")),
                "quantity": item.get("quantity") if isinstance(item.get("quantity"), (int, float)) else 1,
                "price": shown_amount(_money(item.get("price")), email.body),
            })

    items = drop_suggested(items, email.body)

    tracking = _str(data.get("tracking_number"))
    carrier = _str(data.get("carrier"))
    if tracking:
        tracking = tracking.replace(" ", "").upper()
    else:
        tracking, carrier = find_tracking(email.body)
    carrier = carrier or carrier_for(tracking)

    status = data.get("shipping_status")
    if status not in STATUSES:
        status = "shipped" if tracking else "unknown"
    if signal == "cancelled" or (signal == "refunded" and status not in ("returned", "refunded")):
        status = signal  # the email says so outright; the model often calls a cancel email "ordered"

    # The email's own labelled fields (rulefields) fill what the model left out, and win where the model's
    # answer isn't in the email or the summary lines add up to a different total.
    from .grounding import ground_order, address_shown, name_shown
    from . import rulefields
    rules = rulefields.read(email)
    if rules["total"] is not None and not notice \
            and (total is None or (rules["sum_ok"] and round(total, 2) != rules["total"])):
        total = rules["total"]
    address, name = _str(data.get("shipping_address")), _str(data.get("shipping_name"))
    if rules["address"] and (not address or not address_shown(address, f"{email.subject}\n{email.body}")):
        address = rules["address"]
    if rules["name"] and (not name or not name_shown(name, f"{email.subject}\n{email.body}")):
        name = rules["name"]
    if not tracking and rules["tracking"]:
        tracking, carrier = rules["tracking"], rules["carrier"]
    if status == "unknown" and tracking:
        status = "shipped"

    return ground_order({
        "kind": "order",
        "retailer": _str(data.get("retailer")) or _sender_name(email.sender),
        "order_number": _str(data.get("order_number")) or rules["order_number"] or find_order_number(email),
        "order_date": _date(data.get("order_date")) or email_day,
        "items": items,
        "total": total,
        "currency": currency,
        "shipping_address": address,
        "shipping_name": name,
        "recipient_email": _recipient(email),
        "tracking_number": tracking,
        "tracking_url": find_tracking_url(email.body, tracking) if tracking else None,
        "carrier": carrier,
        "shipping_status": status,
        "estimated_delivery": _date(data.get("estimated_delivery")),
    }, email)


def _recipient(email):
    """The address the store sent the order email to: the profile's email, even when it forwards to this
    inbox (the forwarding inbox itself is skipped)."""
    inbox = (getattr(email, "account", "") or "").lower()
    for a in re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", getattr(email, "to", "") or ""):
        if a.lower() != inbox:
            return a.lower()
    return None


def _sender_name(sender):
    m = re.match(r'\s*"?([^"<]+?)"?\s*<', sender or "")
    if m:
        return m.group(1).strip()
    m = re.search(r"@([\w.-]+)", sender or "")
    return m.group(1) if m else (sender or None)


def platforms_named(email, platforms=()):
    """Selling platforms named in the sender or subject, from the built-in list and your own."""
    head = f"{email.sender}\n{email.subject}"
    return [p for p in dict.fromkeys([*SELL_PLATFORMS, *platforms])
            if p and re.search(rf"(?<![a-z0-9])(?:{SELL_ALIASES.get(p, re.escape(p))})(?![a-z0-9])", head, re.I)]


FOOTER = re.compile(r"\bunsubscribe\b|\bprivacy (policy|notice)\b|\bmanage (your )?(email )?preferences\b|"
                    r"\ball rights reserved\b|\bthis (e-?mail|message) was sent to\b", re.I)


# Store emails end with products they'd like to sell you; those are never the order's items.
RECS = re.compile(r"^\W*(you (may|might) (also )?(like|love)|recommended (for you|products|items)|(customers|shoppers|guests) "
                  r"(also|who)|(based on|inspired by) your|recently viewed|(more|items|picks|picked|top picks) (for|to) "
                  r"(you|love|explore)|frequently bought|similar (items|products)|shop (similar|more|the look)|"
                  r"(trending|popular) (now|items|products)|complete the look|related (items|products)|don't forget|"
                  r"still (thinking|interested)|deals (for|picked for) you|our picks|more to (love|explore))\b", re.I)
# What ends a suggestions block: the order's own details coming back.
ORDER_LINE = re.compile(r"\b(order|subtotal|total|tax|ship(ping|ped|s)? to|deliver(y|ing)|address|payment|paid|"
                        r"tracking|qty|quantity|arriv)\b", re.I)
REC_LINES = 60


def split_recommendations(text):
    """(the email without its suggestion blocks, the text of those blocks)."""
    keep, recs, left = [], [], 0
    for line in (text or "").splitlines():
        if RECS.search(line) and len(line) < 80:
            left = REC_LINES
            recs.append(line)
            continue
        if left and not ORDER_LINE.search(line):
            left -= 1
            recs.append(line)
            continue
        left = 0
        keep.append(line)
    return "\n".join(keep), "\n".join(recs)


def _name_key(name):
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"(\.\.\.|…)\s*$", "", (name or "").lower())).strip()[:30]


def truncated(name):
    return bool(re.search(r"(\.\.\.|…)\s*$", name or ""))


def drop_suggested(items, body=None):
    """The order's items without products the email only suggested: names found only in its suggestion blocks,
    and cut-off names (ending in "...") listed beside full ones, which is how store carousels show them."""
    if body:
        main, recs = split_recommendations(body)
        main_k = re.sub(r"[^a-z0-9]+", " ", main.lower())
        recs_k = re.sub(r"[^a-z0-9]+", " ", recs.lower())
        items = [i for i in items if not (_name_key(i["name"]) and _name_key(i["name"]) in recs_k
                                          and _name_key(i["name"]) not in main_k)]
    full = [i for i in items if not truncated(i.get("name"))]
    if full and len(full) < len(items):
        items = full
    return items


def compact(body):
    """The email text with what costs the model time but tells it nothing taken out: the empty cells and
    spacer rows receipt HTML leaves behind, repeated lines, and the legal footer at the end. Every token
    counts on a local model: it reads the whole prompt before it can answer."""
    lines, last = [], None
    for line in (body or "").splitlines():
        line = re.sub(r"(\s*\|)+\s*", " | ", line).strip(" |")
        line = re.sub(r"[ \t]{2,}", " ", line)
        # A repeated line with a number in it may be a second of the same item, so only wording repeats go.
        if not re.search(r"\w", line) or (line == last and not re.search(r"\d", line)):
            continue
        lines.append(line)
        last = line
    text = split_recommendations("\n".join(lines))[0]
    # Footers come after the order details; only cut one that starts in the back half of a long email.
    m = next((m for m in FOOTER.finditer(text) if m.start() > max(2000, len(text) // 2)), None)
    if m:
        text = text[:text.rfind("\n", 0, m.start()) + 1 or m.start()].rstrip()
    return text


def trim(text, limit):
    """At most `limit` characters: the start (items, order number) and the end (totals, address) of a long email."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    return text[:head].rstrip() + "\n[...]\n" + text[-(limit - head - 7):].lstrip()


# What a selling app says when YOU sold something or got paid ("Sold by: seller" on a purchase is not it).
SOLD_WORDS = re.compile(
    r"\b(you(?:'ve| have)? (?:just )?(?:sold|made (?:a|the|your first) sale)|(?:your|an) (?:item|listing|order)s? "
    r"(?:has |have |was |were |just )?(?:been )?sold|item sold|it'?s sold|(?:got|have) a (?:new )?sale|new sale|sold!|"
    r"congrat\w*,? (?:your|you)\b.{0,40}\bsold|ship (?:it|your item|the item|this item) (?:by|now|today)|"
    r"(?:payout|earnings|funds|money) (?:has been |have been |is |are )?(?:sent|initiated|issued|on (?:its|the) way|"
    r"available|released|transferred)|you(?:'ve| have)? been paid|cash(?:ed)? out|transferred to your (?:vinted |mercari )?balance|"
    r"(?:a )?buyer (?:has )?(?:paid|purchased|bought)|sale (?:confirmed|complete))", re.I)


def sale_signal(email, platforms=()):
    """The selling platform, when an email from one says you sold something or were paid out, else None.
    Turns such an email the model read as an order into a sale (eBay, Vinted, Mercari, StockX, GOAT, your own)."""
    named = platforms_named(email, platforms)
    if not named:
        return None
    head = f"{email.subject}\n{(email.body or '')[:1500]}"
    return named[0] if SOLD_WORDS.search(head) else None


def as_sale(raw, platform):
    """The model's order answer for an email that is really a sale: its total is the sale price."""
    out = dict(raw, kind="sale", platform=raw.get("platform") or platform)
    out.pop("shipping_status", None)
    if out.get("sale_price") is None and out.get("payout") is None and out.get("total") is not None:
        out["sale_price"] = out["total"]
    return out


def resale_note(named):
    return (f"\n\n(Resale products named: {', '.join(named)}. A purchase of them from any store, a warehouse or "
            "grocery store or an in-store, pickup or e-receipt included, is kind \"order\". On a receipt with other "
            "things too (groceries, household), list only the resale items. Bought in store means shipping_status "
            "\"delivered\". An ad or newsletter listing them for sale is \"other\".)")


RESALE_RECHECK = ("\n\n(Look again: this email shows a purchase that includes resale products. Answer kind \"order\" "
                  "with only the resale items and their prices, unless it is a botting tool receipt.)")


def email_prompt(email, max_body_chars=12000, platforms=(), resale=()):
    user = (
        f"From: {email.sender}\nSubject: {email.subject}\nDate: {email.date}\n\n"
        f"{trim(compact(email.body), max_body_chars)}"
    )
    signals = botting_signals(email)
    if signals:
        user += f"\n\n(Botting-related words found: {', '.join(signals)}. Decide from the content.)"
    named = platforms_named(email, platforms)
    if named:
        user += (f"\n\n(This comes from a selling platform: {', '.join(named)}. If it says you sold something or "
                 "were paid out, kind is \"sale\"; if you bought something, it's an \"order\".)")
    if resale and (named := resale_hits(email, resale)):
        user += resale_note(named)
    return user


def _rescuable(result, email):
    """A result that may be a resale purchase the model missed: "not relevant", or a supplies or other expense
    with nothing about botting tools in it (a grocery receipt with booster packs filed as supplies)."""
    if result["kind"] == "other":
        return True
    return result["kind"] == "botting_expense" and result.get("category") in ("supplies", "shipping", "other") \
        and not botting_signals(email)


def _receipt_order(email, resale):
    """A resale purchase the model wouldn't read as an order twice, built from the receipt's own lines."""
    from .resale import items_from_lines
    items = items_from_lines(email.body, resale) or [{"name": ", ".join(resale_hits(email, resale)), "quantity": 1,
                                                      "price": None}]
    priced = all(isinstance(i["price"], (int, float)) for i in items)
    text = f"{email.subject}\n{(email.body or '')[:20000]}"
    return {"kind": "order", "items": items,
            "total": round(sum(i["price"] * i["quantity"] for i in items), 2) if priced else None,
            "shipping_status": None if find_tracking(text)[0] or re.search(r"\bship", text, re.I) else "delivered"}


def resale_hits(email, resale):
    from .resale import hits
    return hits(email, resale) if resale else []


def rule_hints(rules):
    """What the rules read from the email's own labelled lines, for the model to start from: an order number,
    a total the summary adds up to, a tracking number. Empty when they found none of these."""
    found = []
    if rules.get("order_number"):
        found.append(f"order number {rules['order_number']}")
    if rules.get("total") is not None and rules.get("sum_ok"):
        found.append(f"total {rules['total']:.2f} (the summary lines add up to it)")
    if rules.get("tracking"):
        found.append(f"tracking number {rules['tracking']}")
    if not found:
        return ""
    return ("\n\n(Read from the email's labelled lines: " + "; ".join(found) + ". Use these unless the email "
            "clearly shows otherwise.)")


def _plain(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def disagrees(raw, rules):
    """[(field, what to check)] where the model's order answer contradicts what the rules read for sure: an
    order number labelled as one, or a total the summary lines add up to."""
    off = []
    mine = _plain(raw.get("order_number"))
    if mine and rules.get("order_number") and mine != _plain(rules["order_number"]) \
            and mine not in _plain(rules["order_number"]) and _plain(rules["order_number"]) not in mine:
        off.append(("order number", f"you said order number {raw['order_number']}, but the email labels "
                                    f"{rules['order_number']} as the order number"))
    total = _money(raw.get("total"))
    if total is not None and rules.get("total") is not None and rules.get("sum_ok") \
            and abs(total - rules["total"]) > 0.01:
        off.append(("total", f"you said the total is {total:.2f}, but the email's summary lines add up to "
                             f"{rules['total']:.2f}"))
    return off


def extract_raw(llm, email, max_body_chars=12000, examples=(), platforms=(), resale=(), hint="", book_label=None):
    """(the model's raw JSON, the cleaned result). resale: your resale product words (resale.words), so a purchase
    of them from any store is an order, and a mixed receipt keeps only them. hint: shared lessons for this store.
    book_label: what your bookkeeping sheet says emails like this one are (booktrain), e.g. "shipped"."""
    from . import rulefields

    def normalize(data, email):  # the sheet's word goes along, so a shipping notice never gets a made-up total
        return _normalize(dict(data, _book_label=book_label) if book_label else data, email)
    rules = rulefields.read(email)
    user = email_prompt(email, max_body_chars, platforms, resale) + (hint or "") + rule_hints(rules)

    def ask(text):
        return llm.chat_json(SYSTEM_PROMPT, text, examples=examples, schema=REPLY_SCHEMA)
    raw = ask(user)
    if raw.get("kind") == "order" and (off := disagrees(raw, rules)):
        # The model and the email's own labelled lines don't match: one more look, told where, instead of
        # quietly keeping one of them. normalize() still checks the second answer against the email.
        logger.info("model and rules disagree on %s; asking again: %s", ", ".join(k for k, _ in off),
                    email.subject[:80])
        again = ask(user + "\n\n(Check again: " + "; ".join(text for _, text in off) + ". Answer from what the "
                    "email itself shows.)")
        if again.get("kind") == "order":
            raw = again
    if raw.get("kind") == "order" and (platform := sale_signal(email, platforms)):
        return raw, normalize(as_sale(raw, platform), email)  # a "you sold it" read as a purchase
    result = normalize(raw, email)
    named = resale_hits(email, resale)
    proof = purchase_proof(email)
    rescued = False
    if named and proof and _rescuable(result, email) and not sale_signal(email, platforms) \
            and re.search(r"\d\.\d{2}\b", f"{email.subject}\n{(email.body or '')[:20000]}"):  # receipts often skip the $
        first = result["kind"]
        again = ask(user + RESALE_RECHECK)
        if again.get("kind") == "order":
            raw, result, rescued = again, normalize(again, email), True
        elif result["kind"] == "other" and again.get("kind") != "botting_expense":
            raw, result, rescued = again, normalize(_receipt_order(email, resale), email), True
        if rescued:
            logger.info("resale purchase (%s) the model first called %s: %s", ", ".join(named),
                        "not relevant" if first == "other" else "an expense", email.subject[:80])
    if result["kind"] == "order":
        if not proof:
            logger.info("not an order (no order number, receipt or payment, so an ad): %s | %s",
                        email.sender, email.subject[:80])
            return raw, {"kind": "other", "what": "ad or newsletter"}
        if named:
            from .resale import keep_resale
            result = keep_resale(result, resale, rescued)
    return raw, result


def extract(llm, email, max_body_chars=12000, examples=(), platforms=(), resale=(), hint="", book_label=None):
    return extract_raw(llm, email, max_body_chars, examples, platforms, resale, hint, book_label)[1]


def _normalize(data, email):
    return normalize(data, email)
