"""Orders you checked out for someone else: taken out of BotTrack, and kept out.

jacob 2026-12-22: an order marked "Not my order" leaves BotTrack altogether, in every user's BotTrack. It's taken
out of Orders (remove_theirs), and its emails, order number and the order itself are kept in not_mine_orders, so a
later sync, quick check or fresh start never brings it back (blocked). The Not my orders page lists them, with
"It's mine" to put one back.

(Before that, marked orders stayed listed with a "For <name>" tag and were only left out of your own numbers. The
tag code below still decides WHO an order is for; remove_theirs then takes it out.)

An order is someone else's when you mark it so on its sheet, or when it went to an account email (the To address,
or the inbox it came in) or a bot profile you said belongs to someone else. Rules live in for_others; each order keeps
who it's for in tracked_orders.for_other (empty = yours). A hand pick on one order (for_other_manual = 1) wins over
the rules either way, and "Automatic" hands the order back to them.

Every money and order count of your own (Orders tiles, drop-day spend, Dashboard, Spend, Profit goal, Market value)
reads MINE. Raffle wins on an account that is someone else's carry the same tag.
"""
import logging
import re
from datetime import datetime, timezone

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request

from . import db
from .profilematch import norm_email

logger = logging.getLogger("jigstream.others")
bp = Blueprint("others", __name__)

KINDS = {"email": "Account email", "profile": "Bot profile"}
SOMEONE = "Someone else"
# SQL: an order that is yours (use with the tracked_orders columns, optionally prefixed "o.").
MINE = "COALESCE(for_other, '') = ''"


def mine_sql(alias=""):
    return f"COALESCE({alias + '.' if alias else ''}for_other, '') = ''"


def _setup(con):
    con.execute("CREATE TABLE IF NOT EXISTS for_others (kind TEXT NOT NULL, value TEXT NOT NULL, who TEXT NOT NULL,"
                " created_at TEXT, PRIMARY KEY (kind, value))")
    have = {r[1] for r in con.execute("PRAGMA table_info(tracked_orders)")}
    if have:  # orderstore makes the table; its MIGRATIONS add these too
        for col, decl in (("for_other", "TEXT"), ("for_other_manual", "INTEGER DEFAULT 0")):
            if col not in have:
                con.execute(f"ALTER TABLE tracked_orders ADD COLUMN {col} {decl}")
    con.commit()


def ensure(con):
    db.setup_once(con, "others", _setup)
    db.setup_once(con, "not_mine", lambda c: c.executescript(NOT_MINE_SCHEMA))
    return con


# Orders taken out as not yours: the row as it was (for It's mine), and what keeps it out (its emails, its number).
NOT_MINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS not_mine_orders (id INTEGER PRIMARY KEY, who TEXT, retailer TEXT, order_number TEXT,
    number_key TEXT, message_ids TEXT, row TEXT, removed_at TEXT);
CREATE INDEX IF NOT EXISTS not_mine_orders_number ON not_mine_orders (number_key);
CREATE TABLE IF NOT EXISTS not_mine_mail (message_id TEXT PRIMARY KEY, removed_id INTEGER);
"""


def _number_key(number):
    return re.sub(r"[^a-z0-9]", "", (number or "").lower())


def remove_theirs(con, ids=None):
    """Take every order marked someone else's (or only `ids`) out of BotTrack and keep it out. Returns how many."""
    import json
    from . import fresh
    ensure(con)
    where = "COALESCE(for_other, '') != ''"
    if ids is not None:
        if not ids:
            return 0
        where += " AND id IN (%s)" % ",".join(str(int(i)) for i in ids)
    rows = [dict(r) for r in con.execute(f"SELECT * FROM tracked_orders WHERE {where}")]
    if not rows:
        return 0
    for r in rows:
        mids = json.loads(r.get("message_ids") or "[]")
        cur = con.execute("INSERT INTO not_mine_orders (who, retailer, order_number, number_key, message_ids, row,"
                          " removed_at) VALUES (?,?,?,?,?,?,?)",
                          (r["for_other"], r["retailer"], r["order_number"], _number_key(r["order_number"]) or None,
                           json.dumps(mids), json.dumps(r), now()))
        con.executemany("INSERT OR REPLACE INTO not_mine_mail (message_id, removed_id) VALUES (?, ?)",
                        [(m, cur.lastrowid) for m in mids])
    gone = [r["id"] for r in rows]
    fresh.let_go(con, gone)
    con.execute("DELETE FROM tracked_orders WHERE id IN (%s)" % ",".join(str(i) for i in gone))
    con.commit()
    logger.info("%d order(s) not yours taken out of BotTrack", len(gone))
    return len(gone)


def blocked(con, email, result=None):
    """Whether this email belongs to an order you said isn't yours: one of its emails, or the same order number."""
    ensure(con)
    if con.execute("SELECT 1 FROM not_mine_mail WHERE message_id = ?", (email.message_id,)).fetchone():
        return True
    key = _number_key((result or {}).get("order_number"))
    return bool(len(key) >= 4 and con.execute("SELECT 1 FROM not_mine_orders WHERE number_key = ?", (key,)).fetchone())


def block_mail(con, email, result):
    """A later email (shipped, delivered) of an order taken out: kept out with it."""
    key = _number_key((result or {}).get("order_number"))
    row = con.execute("SELECT id FROM not_mine_orders WHERE number_key = ?", (key,)).fetchone() if key else None
    con.execute("INSERT OR IGNORE INTO not_mine_mail (message_id, removed_id) VALUES (?, ?)",
                (email.message_id, row[0] if row else None))


def apply_to_email(con, email):
    """After an email was saved as an order: when that order is someone else's by your account or profile marks
    (or a raffle win you said isn't yours), it goes out at once, not at the next Orders visit."""
    ensure(con)
    if not con.execute("SELECT 1 FROM for_others LIMIT 1").fetchone():
        return 0
    import json
    row = con.execute("SELECT id, recipient_email, account, profile_name, for_other_manual FROM tracked_orders"
                      " WHERE message_ids LIKE ?", ("%" + json.dumps(email.message_id) + "%",)).fetchone()
    if not row or row["for_other_manual"]:
        return 0
    who = who_by_rule(_index(con), row["recipient_email"], row["account"], row["profile_name"])
    if not who:
        return 0
    con.execute("UPDATE tracked_orders SET for_other = ? WHERE id = ?", (who, row["id"]))
    return remove_theirs(con, [row["id"]])


def removed(con):
    ensure(con)
    return [dict(r) for r in con.execute("SELECT id, who, retailer, order_number, removed_at FROM not_mine_orders"
                                         " ORDER BY removed_at DESC")]


def put_back(con, removed_id):
    """It's mine after all: the order comes back as it was, yours, and its emails are no longer kept out."""
    import json
    ensure(con)
    row = con.execute("SELECT * FROM not_mine_orders WHERE id = ?", (removed_id,)).fetchone()
    if not row:
        return None
    order = json.loads(row["row"])
    order.pop("id", None)
    order.update(for_other=None, for_other_manual=1)  # yours by hand: the rules don't take it again
    have = {r[1] for r in con.execute("PRAGMA table_info(tracked_orders)")}
    order = {k: v for k, v in order.items() if k in have}
    if con.execute("SELECT 1 FROM tracked_orders WHERE merge_key = ?", (order.get("merge_key"),)).fetchone():
        order["merge_key"] = f"{order.get('merge_key')}:back{removed_id}"
    cur = con.execute(f"INSERT INTO tracked_orders ({', '.join(order)}) VALUES ({', '.join('?' * len(order))})",
                      list(order.values()))
    con.execute("DELETE FROM not_mine_mail WHERE removed_id = ?", (removed_id,))
    con.execute("DELETE FROM not_mine_orders WHERE id = ?", (removed_id,))
    con.commit()
    return cur.lastrowid


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_who(who):
    who = re.sub(r"\s+", " ", (who or "")).strip()[:60]
    return who or SOMEONE


def norm(kind, value):
    if kind == "email":
        return norm_email(value)
    return re.sub(r"\s+", " ", (value or "")).strip()


def rules(con):
    ensure(con)
    return [dict(r) for r in con.execute("SELECT kind, value, who, created_at FROM for_others WHERE kind IN ('email', 'profile')"
                                         " ORDER BY lower(who), kind, value")]


def _index(con):
    return {(r["kind"], r["value"]): r["who"] for r in rules(con)}


def who_by_rule(index, email=None, account=None, profile=None):
    """Who an order (or win, or checkout) is for by the rules alone, else None."""
    for e in (email, account):
        w = index.get(("email", norm_email(e))) if norm_email(e) else None
        if w:
            return w
    return index.get(("profile", norm("profile", profile))) if profile else None


def who_for_email(con, email):
    return who_by_rule(_index(con), email=email)


def apply(con):
    """Bring every order not picked by hand in line with the rules. Returns how many changed."""
    ensure(con)
    index = _index(con)
    # A raffle win you said isn't yours takes the order it was bought with along, also one found later.
    won = {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'raffle_wins'").fetchone():
        wins = marks(con, "win")
        for w in con.execute("SELECT id, order_id FROM raffle_wins WHERE order_id IS NOT NULL"):
            if w["id"] in wins:
                won[w["order_id"]] = wins[w["id"]]
    changed = 0
    for o in con.execute("SELECT id, recipient_email, account, profile_name, for_other FROM tracked_orders"
                         " WHERE COALESCE(for_other_manual, 0) = 0").fetchall():
        want = won.get(o["id"]) or (who_by_rule(index, o["recipient_email"], o["account"], o["profile_name"]) if index else None)
        if (o["for_other"] or None) != want:
            con.execute("UPDATE tracked_orders SET for_other = ? WHERE id = ?", (want, o["id"]))
            changed += 1
    if changed:
        con.commit()
    remove_theirs(con)  # someone else's: out of BotTrack
    return changed


def add_rule(con, kind, value, who):
    if kind not in KINDS:
        raise ValueError("kind")
    value = norm(kind, value)
    if not value:
        raise ValueError("value")
    ensure(con)
    con.execute("INSERT INTO for_others (kind, value, who, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(kind, value) DO UPDATE SET who = excluded.who", (kind, value, clean_who(who), now()))
    con.commit()
    return apply(con)


def remove_rule(con, kind, value):
    ensure(con)
    con.execute("DELETE FROM for_others WHERE kind = ? AND value = ?", (kind, norm(kind, value)))
    con.commit()
    return apply(con)


def set_order(con, order_id, who):
    """who: a name (someone else's), "" (yours, whatever the rules say) or None (back to automatic)."""
    ensure(con)
    if who is None:
        con.execute("UPDATE tracked_orders SET for_other_manual = 0 WHERE id = ?", (order_id,))
        con.commit()
        apply(con)
    else:
        con.execute("UPDATE tracked_orders SET for_other = ?, for_other_manual = 1 WHERE id = ?",
                    (clean_who(who) if who else None, order_id))
        con.commit()
        if who:
            remove_theirs(con, [order_id])


def mark(con, kind, item_id, who):
    """A checkout ("checkout") or raffle win ("win") marked not yours (who) or yours again (None)."""
    ensure(con)
    if who is None:
        con.execute("DELETE FROM for_others WHERE kind = ? AND value = ?", (kind, str(item_id)))
    else:
        con.execute("INSERT INTO for_others (kind, value, who, created_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(kind, value) DO UPDATE SET who = excluded.who", (kind, str(item_id), clean_who(who), now()))
    con.commit()


def marks(con, kind):
    """{checkout or win id: who} for the ones marked not yours."""
    ensure(con)
    return {int(r[0]): r[1] for r in con.execute("SELECT value, who FROM for_others WHERE kind = ?", (kind,))
            if str(r[0]).isdigit()}


def mine(orders):
    return [o for o in orders if not o.get("for_other")]


def theirs(orders):
    return [o for o in orders if o.get("for_other")]


def people(con):
    """Names used so far, for the name box: [(who, orders, spend)]."""
    ensure(con)
    from .orderstore import NOT_SPENT
    marks = ",".join("?" * len(NOT_SPENT))
    out = {}
    for r in con.execute("SELECT who FROM for_others"):
        out.setdefault(r[0], [0, 0.0])
    for r in con.execute(f"SELECT for_other, COUNT(*), COALESCE(SUM(CASE WHEN COALESCE(shipping_status, '') NOT IN ({marks})"
                         " THEN total END), 0) FROM tracked_orders WHERE COALESCE(for_other, '') != ''"
                         " GROUP BY for_other", NOT_SPENT):
        out[r[0]] = [r[1], r[2]]
    return sorted(((w, n, s) for w, (n, s) in out.items()), key=lambda p: (-p[1], p[0].lower()))


# ---- pages ----

def _con():
    c = db.connect(current_app.config.get("DB_PATH"))
    from .orderstore import Store
    Store(c)
    return ensure(c)


def _back(default="/others"):
    from .mobile import back_url
    ref = request.form.get("back") or ""
    if not (ref.startswith("/") and not ref.startswith("//")):
        ref = back_url() or request.referrer or default
    return ref


@bp.post("/orders/<int:order_id>/for-other")
def order_for_other(order_id):
    """The order sheet's "For someone else": this order only, or every order to its account email or profile."""
    from .orderstore import Store
    c = _con()
    o = Store(c).order(order_id)
    if o is None:
        flash("That order is gone.")
        return redirect(_back("/orders"))
    f = request.form
    scope = f.get("scope", "order")
    if scope == "mine":
        set_order(c, order_id, "")
        flash("Counted as yours again.")
    elif scope == "auto":
        set_order(c, order_id, None)
        flash("This order follows your someone-else list again.")
    else:
        who = clean_who(f.get("who"))
        set_order(c, order_id, who)
        said = "Not your order: taken out of BotTrack. Not my orders has It's mine if you change your mind."
        email = o.get("recipient_email") or o.get("account")
        if scope == "email" and norm_email(email):
            n = add_rule(c, "email", email, who)
            said += f" Every order to {norm_email(email)} is too ({n} more changed)."
        elif scope == "profile" and o.get("profile_name"):
            n = add_rule(c, "profile", o["profile_name"], who)
            said += f" Every order on profile {o['profile_name']} is too ({n} more changed)."
        flash(said)
    logger.info("order %s for-other scope %s", order_id, scope)
    return redirect(_back("/orders"))


@bp.post("/others/rule")
def rule_add():
    c = _con()
    kind, value = request.form.get("kind", ""), request.form.get("value", "")
    try:
        n = add_rule(c, kind, value, request.form.get("who"))
    except ValueError:
        if request.headers.get("X-Requested-With"):
            return jsonify(ok=False), 400
        flash("Type an account email or pick a profile.")
        return redirect(_back())
    if request.headers.get("X-Requested-With"):
        return jsonify(ok=True, changed=n)
    flash(f"Saved. {n} order{'s' if n != 1 else ''} changed.")
    return redirect(_back())


@bp.post("/others/rule/delete")
def rule_delete():
    c = _con()
    n = remove_rule(c, request.form.get("kind", ""), request.form.get("value", ""))
    if request.headers.get("X-Requested-With"):
        return jsonify(ok=True, changed=n)
    flash(f"Removed. {n} order{'s' if n != 1 else ''} counted as yours again.")
    return redirect(_back())


@bp.post("/others/<int:removed_id>/mine")
def mine_after_all(removed_id):
    c = _con()
    oid = put_back(c, removed_id)
    flash("It's back in Orders as yours." if oid else "That order is already back.")
    return redirect(f"/orders#order-{oid}" if oid else "/others")


@bp.get("/others")
def page():
    c = _con()
    apply(c)
    profiles = [r[0] for r in c.execute("SELECT name FROM profiles ORDER BY lower(name)")]
    by_hand = c.execute("SELECT COUNT(*) FROM tracked_orders WHERE for_other_manual = 1"
                        " AND COALESCE(for_other, '') != ''").fetchone()[0]
    return render_template("others.html", rules=rules(c), people=people(c), kinds=KINDS, profiles=profiles,
                           by_hand=by_hand, removed=removed(c))
