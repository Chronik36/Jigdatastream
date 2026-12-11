import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote

from flask import Flask, Response, flash, jsonify, redirect, render_template, request, url_for

from . import download_type
from . import address as A
from . import downloads
from . import accountkeys, addresscheck, filevault, backup, bases, dropdays, devmail, jigexpr, ordersheet, peersync, pricecheck, proxylogin, proxysessions, storeaccounts, browsers, undo, others
from . import (analysis, bankpages, cardcheck, cardlocks, browsertrack, carriers, db, discord, drop, lookup, emailbook, engines, expensepages, export,
               inbox, keywords, logs, manual, mobile, overview, parsers, products, profilebook, profilematch, profiles, recurring,
               market, packs, proxies, proxyaccounts, rafflewins, otherwins, review, sessionconvert, booktrain, stock, stuck, tasks, tracking, training, updater, wallet, webtrain)
from .config import Config, format_accounts, save_env
from .extract import STATUSES, carrier_for
from .llm import from_config as llm_for, installed_models
from . import mailserver, msauth
from . import search
from .mail import check_login, readable
from .orderstore import Store
from .sync import find_sales, quick_check as quick_check_inboxes, run_sync, summary

logger = logging.getLogger("jigstream.app")

# Statuses offered in the Orders dropdown, with how each status is shown.
# Every status picker: the order stages, then what else its emails can be (each moves the order off Orders).
STATUS_CHOICES = ["ordered", "in_transit", "out_for_delivery", "delivered", "cancelled", "returned", "not_an_order",
                  "expense", "sale"]
MOVES = ("not_an_order", "expense", "sale")
STATUS_LABELS = {"shipped": "In transit", "in_transit": "In transit", "out_for_delivery": "Out for delivery",
                 "not_an_order": "Not an order (remove)", "expense": "Botting expense (move to Expenses)",
                 "sale": "A sale / payout (move to Sales)", "not_mine": "Not my order (someone else's)",
                 "mine": "My order"}
# Whose order it is (others.py): in every status picker, under the statuses. Not a shipping status.
WHOSE = ("not_mine", "mine")
# Any carrier, when the email didn't say which: a free page that detects the carrier from the number.
ANY_CARRIER_URL = "https://parcelsapp.com/en/tracking/{}"

TRACK_URLS = {
    "UPS": "https://www.ups.com/track?tracknum={}",
    "USPS": "https://tools.usps.com/go/TrackConfirmAction?tLabels={}",
    "FedEx": "https://www.fedex.com/fedextrack/?trknbr={}",
    "DHL": "https://www.dhl.com/us-en/home/tracking/tracking-express.html?tracking-id={}",
    "OnTrac": "https://www.ontrac.com/tracking/?number={}",
}


class StopSync(Exception):
    """Someone pressed Stop sync (or an update is installing): skip the steps after reading emails."""


def create_app(db_path=None):
    app = Flask(__name__)
    app.secret_key = "local-only"
    app.config["DB_PATH"] = db_path
    path = db_path or db.DB_PATH
    had_data = os.path.exists(path) and os.path.getsize(path) > 0  # before this run makes the database
    mobile.init_app(app)
    accountkeys.init_app(app, had_data)
    filevault.init_app(app)
    undo.init_app(app)
    app.register_blueprint(stock.bp)
    app.register_blueprint(devmail.bp)
    app.register_blueprint(manual.bp)
    app.register_blueprint(keywords.bp)
    app.register_blueprint(products.bp)
    app.register_blueprint(market.bp)
    app.register_blueprint(proxies.bp)
    app.register_blueprint(cardlocks.bp)
    app.register_blueprint(tracking.bp)
    app.register_blueprint(bases.bp)
    app.register_blueprint(review.bp)
    app.register_blueprint(proxyaccounts.bp)
    app.register_blueprint(storeaccounts.bp)
    app.register_blueprint(browsers.bp)
    app.register_blueprint(proxylogin.bp)
    app.register_blueprint(proxysessions.bp)
    app.register_blueprint(pricecheck.bp)
    app.register_blueprint(peersync.bp)
    app.register_blueprint(ordersheet.bp)
    from . import resale
    app.register_blueprint(resale.bp)
    app.register_blueprint(backup.bp)
    from . import move
    app.register_blueprint(move.bp)
    from . import storage
    app.register_blueprint(storage.bp)
    app.register_blueprint(packs.bp)
    app.register_blueprint(sessionconvert.bp)
    app.register_blueprint(rafflewins.bp)
    app.register_blueprint(otherwins.bp)
    app.register_blueprint(others.bp)
    app.register_blueprint(booktrain.bp)
    app.register_blueprint(search.bp)
    downloads.init_app(app)

    @app.context_processor
    def nav_flags():
        return {"update": updater.state,
                "ai": app.config.get("AI_STATE"), "syncing": app.config["SYNC_STATE"],
                "whats_new": updater.whats_new_pending() is not None,
                "ui_theme": os.environ.get("UI_THEME", "dark"), "ui_reveal": os.environ.get("UI_REVEAL") == "1",
                "edit_statuses": STATUS_CHOICES, "whose_choices": WHOSE}

    @app.post("/prefs/theme")
    def set_theme():
        # Kept in .env as well as the page's own storage: the Mac window forgets its storage when it closes.
        theme = "light" if request.form.get("theme") == "light" else "dark"
        save_env({"UI_THEME": theme})
        return ("", 204)

    @app.post("/prefs/reveal")
    def set_reveal():
        # The "Reveal sensitive info" switch, kept across restarts for the same reason as the theme.
        save_env({"UI_REVEAL": "1" if request.form.get("reveal") == "1" else "0"})
        return ("", 204)

    def con():
        return db.connect(db_path)

    @app.before_request
    def _win_checks_off_drops():
        # Raffle win checks read as checkouts by older builds come off Drops, Stuck, Card check, Proxies, profile
        # counts and the dashboard before any page uses them (once per run).
        if not app.config.get("WIN_CHECKS_TIDIED"):
            app.config["WIN_CHECKS_TIDIED"] = True
            try:
                rafflewins.tidy_win_checks(con())
            except Exception:
                logger.exception("could not take raffle win checks off Drops")

    # Email sync calls the local model once per email, so it runs in the background.
    sync_state = {"running": False, "last": None, "full": False, "stop": threading.Event()}
    app.config["SYNC_STATE"] = sync_state
    mail_lock = threading.Lock()  # the full sync and the quick check never read the same email at once
    # An update stops a running sync and leaves this note, so the sync carries on after the restart.
    resume_note = Path(db_path or db.DB_PATH).with_name("resume-sync")

    def progress(text):
        sync_state["last"] = text

    def background_sync(full):
        config = Config.from_env()
        config.full_history = full
        parts = []
        try:
            if config.discord_bot_token and config.discord_channel_ids:
                progress("Reading Discord channels...")
                try:
                    d = discord.sync_channels(con(), discord.DiscordClient(config.discord_bot_token),
                                              config.discord_channel_ids, config.first_sync_days, log=progress)
                    parts.append(f"Discord: {d['checkouts']} new checkouts from {d['messages']} messages"
                                 + (f", {len(d['failed'])} channel(s) failed (see Setup)" if d["failed"] else "") + ".")
                except Exception as e:
                    logger.exception("Discord sync failed")
                    parts.append(f"Discord sync failed: {e}.")
                try:  # a bot's decline webhook for an order cancels it, even before any email says so
                    from . import cancels
                    cancels.reconcile(con())
                except Exception:
                    logger.exception("cancelling declined orders failed")
            if config.accounts:
                mail_lock.acquire()  # a quick check that's running finishes first (a few emails at most)
                try:
                    counts = run_sync(config, Store(con()), log=lambda *a, **k: None, progress=progress,
                                      stop=sync_state["stop"].is_set)
                    parts.append(f"Gmail{' (whole mailbox)' if full else ''}"
                                 f"{' stopped part way' if counts.get('stopped') else ''}: {summary(counts)}")
                    if counts.get("stopped"):
                        raise StopSync
                    try:
                        marked, merged = Store(con()).repair_cancels()
                        if marked or merged:
                            logger.info("cancel emails: %d order(s) marked cancelled, %d merged", marked, merged)
                    except Exception:
                        logger.exception("checking cancel emails failed")
                    try:
                        from . import resale
                        from .sync import clean_ad_orders, clean_food_orders, find_resale
                        progress("Taking ads out of Orders...")
                        clean_ad_orders(config, Store(con()), stop=sync_state["stop"].is_set)
                        progress("Taking food orders out of Orders...")
                        clean_food_orders(config, Store(con()), stop=sync_state["stop"].is_set)
                        if resale.needs_recheck(con()) and not sync_state["stop"].is_set():
                            progress("Re-checking old receipts for resale items...")
                            find_resale(config, Store(con()), stop=sync_state["stop"].is_set, progress=progress)
                    except Exception:
                        logger.exception("checking ads and resale receipts failed")
                    profilematch.match_orders(con())
                    progress("Finding missing expense amounts...")
                    try:
                        inbox.fill_missing_amounts(config, Store(con()))
                    except Exception:
                        logger.exception("filling missing expense amounts failed")
                    progress("Checking saved prices against their emails...")
                    try:
                        pricecheck.recheck(config, Store(con()), stop=sync_state["stop"].is_set)
                    except Exception:
                        logger.exception("re-checking saved prices failed")
                    try:
                        from .orderstore import drop_suggested_items
                        drop_suggested_items(con())
                    except Exception:
                        logger.exception("dropping suggested items failed")
                    progress("Finding product pictures...")
                    try:
                        ordersheet.backfill_pictures(config, Store(con()), stop=sync_state["stop"].is_set)
                    except Exception:
                        logger.exception("finding product pictures failed")
                    try:
                        recurring.refresh(con())  # new receipts move renewal dates forward
                    except Exception:
                        logger.exception("updating recurring expenses failed")
                    progress("Matching addresses to your base addresses...")
                    try:  # new jigs from this sync's orders and profiles; addresses already asked about are skipped
                        bases.match_with_ai(bases.ensure(con()), llm_for(config), stop=sync_state["stop"].is_set)
                    except Exception:
                        logger.exception("matching base addresses failed")
                except StopSync:
                    pass
                except Exception as e:
                    logger.exception("Gmail sync failed")
                    parts.append(f"Gmail sync failed: {e}")
                finally:
                    mail_lock.release()
            stopped = sync_state["stop"].is_set()
            if not stopped:
                try:  # market prices for new and day-old items, in the background after the sync
                    market.start(db_path or db.DB_PATH)
                except Exception:
                    logger.exception("starting market price lookups failed")
            sync_state["last"] = ("Sync stopped. Press Sync now to carry on where it left off. " if stopped
                                  else "Last sync. ") + " ".join(parts)
        finally:
            sync_state["running"] = False

    app.add_template_filter(parsers.tidy, "tidy")  # bot text: entities decoded, markdown links reduced to text
    app.add_template_filter(market.key, "mkey")  # an item's market row on Orders

    @app.template_filter("money")
    def money(amount, currency="USD"):
        if amount is None:
            return "-"
        return ("$" if currency in (None, "USD") else f"{currency} ") + f"{amount:,.2f}"

    @app.template_filter("track_url")
    def track_url(order):
        # Prefer the carrier link from the email itself, else build the carrier's public page.
        if order.get("tracking_url"):
            return order["tracking_url"]
        number = (order["tracking_number"] or "").strip()
        if not number:
            return None
        given = (order["carrier"] or "").lower()
        carrier = next((c for c in TRACK_URLS if c.lower() in given), None) or carrier_for(number)
        if carrier in TRACK_URLS:
            return TRACK_URLS[carrier].format(quote(number))
        from . import tracknum
        return tracknum.url_for(number) or ANY_CARRIER_URL.format(quote(number))

    @app.template_filter("cancel_why")
    def cancel_why(order):
        """What said the order was cancelled: "cancel email + Hayha decline + card refund"."""
        from . import cancels
        return " + ".join(cancels.reasons(dict(order)))

    @app.template_filter("address_label")
    def address_label(order):
        """The base address an order shipped to, for linking to everything at that address."""
        return lookup.label_of(drop.order_address(dict(order)))

    @app.template_filter("whose")
    def whose(who):
        """The tag on something that isn't yours: "Not mine", or "For Sam" when you gave a name."""
        return "Not mine" if not who or who == others.SOMEONE else f"For {who}"

    @app.template_filter("status_label")
    def status_label(status):
        status = status or "unknown"
        return STATUS_LABELS.get(status, status.replace("_", " ").capitalize())

    def status_counts(by_status):
        counts = {}
        for s, n in by_status.items():
            counts[status_group(s)] = counts.get(status_group(s), 0) + n
        return counts

    @app.template_filter("status_group")
    def status_group(status):
        return "in_transit" if status == "shipped" else (status or "unknown")

    @app.get("/")
    def dashboard():
        c = Store(con()).db
        years = overview.years(c)
        year = request.args.get("year") if request.args.get("year") in years else years[0]
        return render_template("dashboard.html", s=overview.summary(c, year), years=years)

    @app.get("/spend")
    def spend_page():
        c = Store(con()).db
        years = overview.years(c)
        year = request.args.get("year") if request.args.get("year") in years else years[0]
        return render_template("spend.html", s=overview.summary(c, year), b=overview.spend_breakdown(c, year),
                               years=years, statuses=STATUS_CHOICES, labels=STATUS_LABELS)

    @app.get("/imports")
    def imports_page():
        report, unmatched = analysis.failure_report(con())
        return render_template("imports.html", report=report, unmatched=unmatched, retail_sites=profiles.RETAIL_SITES)

    @app.get("/checkouts")
    def checkouts():
        status = request.args.get("status")
        q = "SELECT * FROM checkouts" + (" WHERE status=?" if status else " WHERE status != 'ignored'") + \
            " ORDER BY ts DESC LIMIT 500"
        c = con()
        rows = c.execute(q, (status,) if status else ()).fetchall()
        matched = stuck.cross_reference(Store(c).db)
        emails = {r["id"]: r for r in matched}
        history = stuck.decline_history(c, matched) if status in (None, "decline") else {}
        return render_template("checkouts.html", rows=rows, emails=emails, history=history)

    @app.get("/train")
    def train_page():
        c = con()
        cards = webtrain.queue(c)
        return render_template("train.html", tab="train", cards=cards[:40], more=max(0, len(cards) - 40),
                               left=sum(g["n"] for g in cards), counts=webtrain.counts(c), bots=webtrain.KNOWN_BOTS,
                               statuses=webtrain.STATUSES,
                               taught=c.execute("SELECT COUNT(*) FROM webhook_rules").fetchone()[0])

    @app.post("/train/<int:checkout_id>")
    def train_save(checkout_id):
        f = request.form
        bot = (f.get("bot_other") or "").strip()[:40] if f.get("bot") == "__other__" else f.get("bot") or None
        n = webtrain.teach(con(), checkout_id, bot, f.get("status") or None, just_this=bool(f.get("just_this")))
        logger.info("taught webhook %s: bot=%s status=%s (%d changed)", checkout_id, bot, f.get("status"), n)
        flash(f"Saved for {n} webhook{'s' if n != 1 else ''}." if n else "Pick the bot or what it is first.")
        return redirect(url_for("train_page"))

    @app.post("/train/forget")
    def train_forget():
        webtrain.forget(con())
        flash("Forgot everything taught on Things to train.")
        return redirect(url_for("train_page"))

    @app.get("/stuck")
    def stuck_page():
        rows = stuck.cross_reference(Store(con()).db)
        show = request.args.get("show", "stuck")
        keep = {"stuck": ("emailed", "no_email"), "emailed": ("emailed",), "no_email": ("no_email",),
                "cancelled": ("cancelled",), "not_order": ("not_order",)}.get(show)
        return render_template("stuck.html", rows=[r for r in rows if keep is None or r["state"] in keep],
                               counts=stuck.counts(rows), show=show)

    @app.get("/drop")
    def drop_page():
        a = request.args
        site, day, sort = a.get("site") or None, a.get("day") or None, a.get("sort")
        sort = sort if sort in drop.SORTS else "proxy"
        by, name = (a.get("by"), a.get("name")) if a.get("by") in drop.GROUPS and a.get("name") else (None, None)
        base = a.get("base") or None
        only = a.get("only") if a.get("only") in drop.OUTCOMES else None
        here = {"site": site, "day": day, "by": by, "name": name, "sort": sort, "base": base, "only": only}

        def link(**change):  # this page's address with some of its choices changed (None drops one)
            return url_for("drop_page", **{k: v for k, v in dict(here, **change).items() if v})
        return render_template("drop.html", r=drop.report(Store(con()).db, site, sort, day, by, name, base, only),
                               site=site, base=base, day=day, sort=sort, by=by, name=name, only=only, link=link)

    @app.get("/drop/cards")
    def card_check_page():
        return render_template("cardcheck.html", r=cardcheck.report(Store(con()).db), minutes=cardcheck.LINK_MINUTES)

    @app.get("/drop/<int:checkout_id>/sources")
    def drop_sources(checkout_id):
        found = drop.sources(Store(con()).db, checkout_id)
        if found is None:
            return "<p class='muted'>That checkout is gone.</p>", 404
        return render_template("_drop_sources.html", s=found, labels=inbox.LABELS)

    @app.post("/drop/<int:checkout_id>/verdict")
    def drop_verdict(checkout_id):
        verdict = request.form.get("verdict", "")
        store = Store(con())
        row = next((c for c in stuck.cross_reference(store.db) if c["id"] == checkout_id), None)
        back = mobile.back_url() or url_for("drop_page")
        if row is None or verdict not in ("good", "cancelled", "not_order", "auto", "not_mine", "mine"):
            flash("Couldn't save that.")
            return redirect(back)
        if verdict in WHOSE:  # whose checkout it is, kept apart from Good / Cancelled
            others.mark(store.db, "checkout", checkout_id, others.SOMEONE if verdict == "not_mine" else None)
            if row["order"]:
                others.set_order(store.db, row["order"]["id"], others.SOMEONE if verdict == "not_mine" else "")
            flash(f"{row['site'] or 'That'} checkout is " + ("not yours: left out of your checkout and order numbers."
                                                            if verdict == "not_mine" else "yours again."))
            return redirect(back)
        drop.set_verdict(store.db, checkout_id, verdict)
        o, said = row["order"], f"{row['site'] or 'That'} checkout"
        logger.info("checkout %s marked %s by hand", checkout_id, verdict)
        # When the order email said otherwise, correct the order too, so the AI learns from its emails.
        cancelled = o and (o["shipping_status"] or "") in stuck.CANCELLED
        if o and verdict == "cancelled" and not cancelled:
            relabel(store, o, "cancelled")
            flash(f"{said} marked cancelled. Its order is set to cancelled too, and its emails become training examples.")
        elif o and verdict == "good" and cancelled:
            relabel(store, o, "ordered")
            flash(f"{said} marked good. Its order is set back to ordered, and its emails become training examples.")
        else:
            flash(f"{said} marked {dict(auto='automatic', not_order='not an order').get(verdict, verdict)}.")
        return redirect(back)

    @app.get("/orders")
    def orders():
        store = Store(con())
        profilematch.match_orders(store.db)
        others.apply(store.db)
        config = Config.from_env()
        rows = store.orders()
        wrong = addresscheck.check(store.db, rows)
        # The page opens on one card per drop day; ?day= shows that day's orders, ?day=all every order.
        day = request.args.get("day", "")
        days = None
        if not any(request.args.get(k) for k in ("day", "show", "q", "status", "base", "product", "profile", "who")) and rows:
            days = dropdays.by_day(rows, wrong)
        elif day and day != "all":
            rows = [o for o in rows if dropdays.day_of(o) == day]
        stats = store.stats(orders=rows)
        stats["wrong_address"] = sum(1 for o in rows if o["id"] in wrong)
        # The cards at the top open their orders: ?show=spent|not_spent|moving|delivered|wrong_address.
        show = request.args.get("show", "")
        from .orderstore import NOT_SPENT
        # Orders for someone else (others.py) aren't in your numbers, so the tiles open only yours; "others" opens theirs.
        who = request.args.get("who", "")
        keep = {"spent": lambda o: o["shipping_status"] not in NOT_SPENT and not o["for_other"],
                "not_spent": lambda o: o["shipping_status"] in NOT_SPENT and not o["for_other"],
                "moving": lambda o: o["shipping_status"] in ("shipped", "in_transit", "out_for_delivery") and not o["for_other"],
                "delivered": lambda o: o["shipping_status"] == "delivered" and not o["for_other"],
                "wrong_address": lambda o: o["id"] in wrong,
                "others": lambda o: o["for_other"] and (not who or o["for_other"] == who)}.get(show)
        if keep:
            rows = [o for o in rows if keep(o)]
        # Filters by base address and product (status, profile and search are there too), all on this page.
        res = bases.Resolver(store.db)
        base_of = {o["id"]: res.of_order(o) for o in rows} if res.bases else {}
        products = {}
        for o in rows:
            for i in o["items"] or []:
                n = (i.get("name") or "").strip()
                if n:
                    products[n] = products.get(n, 0) + 1
        mk = market.chips(store.db)
        base_counts = {}
        for b in base_of.values():
            base_counts[b] = base_counts.get(b, 0) + 1
        return render_template("orders.html", rows=[] if days else rows, stats=stats, sync=sync_state,
                               show=show if keep else "", who=who if show == "others" else "", days=days, day=day, day_label=dropdays.label(day),
                               day_groups=dropdays.GROUPS, wrong=wrong,
                               bases=res.bases, base_of=base_of, base_counts=base_counts,
                               products=sorted(products.items(), key=lambda p: (-p[1], p[0].lower()))[:300],
                               profile_names=[r[0] for r in store.db.execute("SELECT name FROM profiles ORDER BY name")],
                               profile_counts=_profile_counts(rows),
                               accounts=store.accounts(), configured=bool(config.accounts),
                               training=config.training_mode, labels=store.labels(),
                               mk=mk, worth=market.orders_value(others.mine(rows), mk),
                               label_choices=STATUS_CHOICES, status_counts=status_counts(stats["by_status"]))

    def _profile_counts(rows):
        counts = {}
        for o in rows:
            key = o["profile_name"] or ("?" if o["profile_candidates"] else "")
            counts[key] = counts.get(key, 0) + 1
        return counts

    @app.post("/orders/<int:order_id>/address-ok")
    def order_address_ok(order_id):
        """"It's fine" on a wrong-address flag (or "Flag it again")."""
        addresscheck.set_ok(con(), order_id, request.form.get("ok", "1") == "1")
        return redirect(ordersheet._back(order_id))

    @app.post("/orders/<int:order_id>/profile")
    def order_profile(order_id):
        choice = request.form.get("profile", "")
        c = con()
        # "__auto__" hands the order back to matching; "" means it belongs to none of your profiles.
        profilematch.set_profile(c, order_id, None if choice == "__auto__" else choice)
        if choice == "__auto__":
            profilematch.match_orders(c)
        logger.info("order %s profile set to %r by hand", order_id, choice)
        return redirect(request.form.get("back") or url_for("orders") + f"#order-{order_id}")

    @app.get("/address")
    def address_page():
        store = Store(con())
        profilematch.match_orders(store.db)
        r = lookup.address(store.db, request.args.get("name", ""), store.orders())
        return render_template("address.html", r=r, name=request.args.get("name", ""))

    @app.get("/profile-orders")
    def profile_orders():
        store = Store(con())
        profilematch.match_orders(store.db)
        rows = store.orders()
        hist = profilematch.history(store.db, rows)
        a = request.args
        pick, site, group = a.get("profile") or None, a.get("site"), a.get("group")
        used = [h for h in hist.values() if h["orders"] or h["checkouts"]]
        sites = sorted({h["profile"].get("site") or "" for h in used}, key=lambda s: (not s, s.lower()))
        if site is not None:
            used = [h for h in used if (h["profile"].get("site") or "") == site]
        groups = sorted({h["profile"].get("group_name") or "" for h in used}, key=lambda g: (not g, g.lower()))
        if group is not None:
            used = [h for h in used if (h["profile"].get("group_name") or "") == group]
        used.sort(key=lambda h: (-len(h["orders"]), h["profile"]["name"].lower()))
        extra = {}
        if pick in hist:
            extra = {"pick_checkouts": lookup.profile_checkouts(store.db, pick),
                     "pick_address": lookup.profile_address(store.db, pick)}
        return render_template("profile_orders.html", hist=hist, used=used, pick=hist.get(pick), pick_name=pick, **extra,
                               sites=sites, groups=groups, site=site, group=group,
                               unmatched=[o for o in rows if not o["profile_name"]], total_profiles=len(hist))

    def background_rescan(label_id, order):
        config = Config.from_env()
        store = Store(con())
        try:
            llm = llm_for(config)
            training.rescan(config, store, llm, label_id, order)
        except Exception as e:
            logger.exception("rescan failed")
            store.set_rescan_state(label_id, f"Re-scan failed: {e}")

    def relabel(store, order, status):
        """Set an order's status by hand, then find its emails in the inboxes to learn from (training.rescan)."""
        label_id = store.set_status_manually(order["id"], status)
        logger.info("order %s (%s %s) set to %s by hand", order["id"], order["retailer"], order["order_number"], status)
        threading.Thread(target=background_rescan, args=(label_id, order), daemon=True).start()

    app.relabel = relabel

    @app.post("/orders/<int:order_id>/label")
    def label_order(order_id):
        status = request.form.get("status", "")
        store = Store(con())
        # The Profile orders page sends back=1 to stay where it was.
        back = mobile.back_url()  # stays on the page the fix was made on
        order = store.order(order_id)
        if order and status == "not_an_order":
            mails = store.dismiss_order(order_id)
            logger.info("order %s (%s %s) marked not an order; %d email(s)", order_id, order["retailer"],
                        order["order_number"], len(mails))
            config = Config.from_env()
            if mails and config.accounts:  # the AI re-reads them and learns they're neither order nor expense
                llm = llm_for(config)
                threading.Thread(target=inbox.label_emails, args=(config, Store(con()), llm, mails, "other"),
                                 daemon=True).start()
            flash(f"Removed {order['retailer'] or 'that order'} {order['order_number'] or ''}. Its emails are saved as "
                  "\"not an order\" examples so the AI learns to skip emails like it.")
            return redirect(back or url_for("orders"))
        if order and status in ("expense", "sale"):
            flash(ordersheet.move_out(store, order, status))
            return redirect(back or url_for("orders"))
        if order and status in WHOSE:
            others.set_order(store.db, order_id, "" if status == "mine" else (order.get("for_other") or others.SOMEONE))
            logger.info("order %s marked %s by hand", order_id, status)
            flash(f"{order['retailer'] or 'That order'} {order['order_number'] or ''} is "
                  + ("yours again: back in your numbers." if status == "mine"
                     else "not yours: it stays listed with a tag, but it's out of your spend, counts and market value."))
            return redirect(back or url_for("orders") + f"#order-{order_id}")
        if not order or status not in STATUSES:
            flash("Couldn't save that status.")
            return redirect(url_for("orders"))
        relabel(store, order, status)
        flash(f"{order['retailer']} {order['order_number'] or ''} set to {status}. Searching your inboxes for its "
              "emails to learn from; refresh in a minute.")
        return redirect(back or url_for("orders") + f"#order-{order_id}")

    @app.get("/training/export")
    def training_export():
        return Response(training.export_jsonl(Store(con())), mimetype=download_type("application/x-ndjson"),
                        headers={"Content-Disposition": "attachment; filename=order-tracker-training.jsonl"})

    @app.post("/training/<int:example_id>/delete")
    def training_delete(example_id):
        c = con()
        c.execute("DELETE FROM training_examples WHERE id = ?", (example_id,))
        c.commit()
        return redirect(url_for("email_training"))

    @app.post("/setup/training")
    def set_training():
        save_env({"TRAINING_MODE": "1" if request.form.get("training") else "0",
                  "USE_TRAINING_EXAMPLES": "1" if request.form.get("use_examples") else "0"})
        flash("Training settings saved.")
        return redirect(url_for("setup") + "#training")

    @app.get("/api/orders")
    def api_orders():
        return jsonify(Store(con()).orders())

    @app.get("/api/expenses")
    def api_expenses():
        return jsonify(Store(con()).expenses())

    @app.get("/profiles")
    def profile_list():
        c = con()
        group, site = request.args.get("group"), request.args.get("site")
        where, args = [], []
        if site is not None:
            where.append("COALESCE(p.site, '') = ?"), args.append(site)
        if group is not None:
            where.append("COALESCE(p.group_name, '') = ?"), args.append(group)
        q = ("SELECT p.*, c.brand AS linked_brand, c.last4 AS linked_last4, c.exp AS linked_exp, c.name AS linked_name"
             " FROM profiles p LEFT JOIN cards c ON c.id = p.card_id"
             + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY p.name")
        rows = [(p, analysis.profile_issues(p), export.same_address(p)) for p in c.execute(q, args)]
        sites = {}
        for s_, g_, n_ in c.execute("SELECT COALESCE(site, ''), COALESCE(group_name, ''), COUNT(*) FROM profiles"
                                    " GROUP BY 1, 2 ORDER BY COALESCE(site, '') = '', lower(COALESCE(site, '')),"
                                    " lower(COALESCE(group_name, ''))"):
            sites.setdefault(s_, []).append((g_, n_))
        groups, ungrouped = profilebook.groups(c)
        profilematch.match_orders(Store(c).db)
        order_counts = dict(c.execute("SELECT profile_name, COUNT(*) FROM tracked_orders WHERE profile_name IS NOT NULL"
                                      " GROUP BY profile_name").fetchall())
        addr_labels = {n: lookup.label_of(w) for n, w in drop.profile_addresses(c).items()}
        return render_template("profiles.html", order_counts=order_counts, addr_labels=addr_labels, email_groups=emailbook.groups(c)[0], rows=rows, bots=sorted(export.templates(c)), groups=groups,
                               ungrouped=ungrouped, group=group, site=site, sites=sites, total=c.execute("SELECT COUNT(*) FROM profiles").fetchone()[0],
                               fields=profilebook.DISTRIBUTE_FIELDS, expressions=jigexpr.EXPRESSIONS, addresses=profilebook.saved_addresses(c),
                               states=sorted(A.STATE_NAMES.items()), profiles_json=[dict(p) for p, _, _ in rows],
                               cards=wallet.cards(c))

    def _back_to_profiles():
        return redirect(request.form.get("back") or request.referrer or url_for("profile_list"))

    @app.post("/profiles/save")
    def profile_save():
        c = con()
        name, error = profilebook.save_profile(c, request.form, request.form.get("original") or None)
        flash(error or f"Saved {name}.")
        logger.info("profile %s %s", name, "edited" if request.form.get("original") else "created")
        return _back_to_profiles()

    @app.get("/profiles/<path:name>/edit")
    def profile_edit(name):
        return redirect(url_for("profile_list", edit=name))

    @app.post("/profiles/<path:name>/delete")
    def profile_delete(name):
        c = con()
        c.execute("DELETE FROM profiles WHERE name=?", (name,))
        c.commit()
        flash(f"Deleted {name}.")
        return _back_to_profiles()

    @app.post("/profiles/bulk")
    def profile_bulk():
        """Actions on the ticked profiles: move to a group, copy, delete, Mass Distribute."""
        c = con()
        names = request.form.getlist("names")
        action = request.form.get("action")
        if not names:
            flash("Tick one or more profiles first.")
        elif action == "move":
            group = request.form.get("new_group", "").strip() or request.form.get("group_name", "")
            profilebook.move(c, names, group)
            flash(f"Moved {len(names)} profile(s) to {group or 'no group'}.")
        elif action == "duplicate":
            count = max(1, min(100, int(request.form.get("count") or 1)))
            made = [n for name in names for n in profilebook.duplicate(c, name, count)]
            flash(f"Made {len(made)} copies.")
        elif action == "delete":
            c.executemany("DELETE FROM profiles WHERE name=?", [(n,) for n in names])
            c.commit()
            flash(f"Deleted {len(names)} profile(s).")
        elif action == "distribute":
            n, error = profilebook.distribute(c, names, request.form.get("field", ""),
                                              request.form.get("values", "").splitlines(),
                                              bool(request.form.get("billing")), bool(request.form.get("shipping")))
            flash(error or f"Updated {n} profile(s).")
        return _back_to_profiles()

    @app.get("/profiles/jig-stats")
    def jig_stats():
        """Cancel rate per jig style per store, from Drops, for the Expressions window."""
        from . import jigstats
        c = con()
        Store(c)
        return jsonify(jigstats.report(c))

    @app.post("/profiles/rewrite")
    def profile_rewrite():
        """Change a field on the ticked profiles with expressions or find & replace; preview=1 only shows what
        would change."""
        f = request.form
        preview = bool(f.get("preview"))
        changes, error = profilebook.rewrite(con(), f.getlist("names"), f.get("field", ""), f.get("mode", "template"),
                                             f.get("find", ""), f.get("replace", ""), bool(f.get("billing")),
                                             bool(f.get("shipping")), save=not preview)
        if preview:
            return jsonify({"error": error, "rows": [{"name": n, "before": b, "after": a} for n, b, a in changes[:8]],
                            "total": len(changes)})
        changed = sum(1 for _, b, a in changes if a != b)
        logger.info("profiles rewritten: %s field %s on %d profile(s)", f.get("mode"), f.get("field"), changed)
        flash(error or f"Changed {changed} field{'s' if changed != 1 else ''} on {len({n for n, _, _ in changes})} profile(s).")
        return _back_to_profiles()

    @app.post("/profiles/clear")
    def profiles_clear():
        """Delete every profile (asked for with a confirmation on the page). Cards and orders are kept."""
        c = con()
        n = c.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
        if request.form.get("confirm") != str(n):
            flash("Nothing was deleted: the profile count changed. Try again.")
            return _back_to_profiles()
        c.execute("DELETE FROM profiles")
        c.execute("UPDATE tracked_orders SET profile_name = NULL, profile_match = NULL, profile_candidates = NULL"
                  " WHERE COALESCE(profile_manual, 0) = 0")  # hand picks come back when the profile is imported again
        c.commit()
        logger.info("cleared all %d profiles", n)
        flash(f"Deleted all {n} profiles. Your cards and orders are kept; import profiles again on Imports.")
        return redirect(url_for("profile_list"))

    @app.post("/profiles/groups")
    def profile_groups():
        c = con()
        action, name = request.form.get("action"), request.form.get("name", "")
        if action == "add":
            profilebook.add_group(c, name)
        elif action == "rename":
            profilebook.rename_group(c, name, request.form.get("new_name", ""))
            return redirect(url_for("profile_list", group=request.form.get("new_name", "").strip()))
        elif action == "delete":
            profilebook.delete_group(c, name)
            return redirect(url_for("profile_list"))
        return redirect(url_for("profile_list", group=name.strip()) if action == "add" else url_for("profile_list"))

    @app.get("/cards")
    def cards_page():
        c = con()
        group = request.args.get("group")
        groups, ungrouped = wallet.groups(c)
        return render_template("cards.html", cards=wallet.cards(c, group), groups=groups, ungrouped=ungrouped,
                               group=group, total=c.execute("SELECT COUNT(*) FROM cards").fetchone()[0],
                               providers=wallet.PROVIDERS, types=wallet.CARD_TYPES,
                               profiles=[r[0] for r in c.execute("SELECT name FROM profiles ORDER BY name")])

    @app.post("/cards/add")
    def cards_add():
        c = con()
        parsed, problems = wallet.parse_lines(request.form.get("lines", ""))
        limit = request.form.get("spend_limit", "").replace("$", "").replace(",", "").strip()
        group = request.form.get("new_group", "").strip() or request.form.get("group_name", "").strip()
        added, dup = wallet.add_cards(c, parsed, request.form.get("provider") or "Other",
                                      request.form.get("card_type") or "Standard",
                                      float(limit) if limit.replace(".", "", 1).isdigit() else None, group or None)
        msg = f"Added {added} card(s)." + (f" {dup} were already saved." if dup else "")
        flash(msg + (" Skipped: " + "; ".join(problems[:5]) if problems else ""))
        return redirect(request.referrer or url_for("cards_page"))

    @app.get("/cards/<int:card_id>/reveal")
    def cards_reveal(card_id):
        details = wallet.reveal(con(), card_id)
        logger.info("card %s shown", card_id)  # never the number itself
        return jsonify(details or {"error": "not found"}), 200 if details else 404

    @app.post("/cards/bulk")
    def cards_bulk():
        c = con()
        ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
        action = request.form.get("action")
        if action == "link":
            wallet.link(c, ids[0], request.form.get("profile") or None) if ids else None
            flash("Card linked." if request.form.get("profile") else "Card unlinked.")
        elif not ids:
            flash("Tick one or more cards first.")
        elif action == "delete":
            wallet.delete(c, ids)
            flash(f"Deleted {len(ids)} card(s).")
        elif action == "move":
            group = request.form.get("new_group", "").strip() or request.form.get("group_name", "")
            if group:
                c.execute("INSERT OR IGNORE INTO card_groups VALUES (?)", (group,))
            c.executemany("UPDATE cards SET group_name=? WHERE id=?", [(group or None, i) for i in ids])
            c.commit()
            flash(f"Moved {len(ids)} card(s).")
        elif action in ("active", "inactive"):
            wallet.set_status(c, ids, action)
            flash(f"Marked {len(ids)} card(s) {action}.")
        return redirect(request.referrer or url_for("cards_page"))

    @app.post("/cards/groups")
    def card_groups():
        c = con()
        action, name = request.form.get("action"), request.form.get("name", "").strip()
        if action == "add" and name:
            c.execute("INSERT OR IGNORE INTO card_groups VALUES (?)", (name,))
        elif action == "rename" and request.form.get("new_name", "").strip():
            new = request.form["new_name"].strip()
            c.execute("INSERT OR IGNORE INTO card_groups VALUES (?)", (new,))
            c.execute("UPDATE cards SET group_name=? WHERE group_name=?", (new, name))
            c.execute("DELETE FROM card_groups WHERE name=?", (name,))
            name = new
        elif action == "delete":
            c.execute("UPDATE cards SET group_name=NULL WHERE group_name=?", (name,))
            c.execute("DELETE FROM card_groups WHERE name=?", (name,))
            name = None
        c.commit()
        return redirect(url_for("cards_page", group=name) if name else url_for("cards_page"))

    @app.get("/emails")
    def emails_page():
        c = con()
        group = request.args.get("group")
        groups, ungrouped = emailbook.groups(c)
        rows = emailbook.emails(c, group)
        return render_template("emails.html", emails=rows, groups=groups, ungrouped=ungrouped, group=group,
                               total=c.execute("SELECT COUNT(*) FROM saved_emails").fetchone()[0],
                               in_use=sum(1 for r in rows if r["profile"]))

    @app.post("/emails/add")
    def emails_add():
        text = request.form.get("lines", "")
        upload = request.files.get("file")
        if upload and upload.filename:
            text += "\n" + upload.read().decode("utf-8", errors="replace")
        found = emailbook.parse(text)
        group = request.form.get("new_group", "").strip() or request.form.get("group_name", "").strip()
        if not found:
            flash("No email addresses found in what you pasted.")
            return redirect(request.referrer or url_for("emails_page"))
        added, dup = emailbook.add(con(), group, found)
        flash(f"Added {added} address(es)" + (f" to {group}." if group else ".") + (f" {dup} were already there." if dup else ""))
        return redirect(url_for("emails_page", group=group))

    @app.post("/emails/<int:email_id>/edit")
    def emails_edit(email_id):
        error = emailbook.update(con(), email_id, request.form.get("address", "").strip())
        flash(error or "Saved.")
        return redirect(request.referrer or url_for("emails_page"))

    @app.post("/emails/bulk")
    def emails_bulk():
        c = con()
        ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
        action = request.form.get("action")
        if not ids:
            flash("Tick one or more addresses first.")
        elif action == "delete":
            emailbook.delete(c, ids)
            flash(f"Deleted {len(ids)} address(es).")
        elif action == "move":
            emailbook.move(c, ids, request.form.get("new_group", "").strip() or request.form.get("group_name", ""))
            flash(f"Moved {len(ids)} address(es).")
        return redirect(request.referrer or url_for("emails_page"))

    @app.post("/emails/groups")
    def email_groups():
        c = con()
        action, name = request.form.get("action"), request.form.get("name", "").strip()
        if action == "add" and name:
            c.execute("INSERT OR IGNORE INTO email_groups VALUES (?)", (name,))
            c.commit()
        elif action == "rename" and request.form.get("new_name", "").strip():
            name = request.form["new_name"].strip()
            emailbook.rename_group(c, request.form.get("name", "").strip(), name)
        elif action == "delete":
            emailbook.delete_group(c, name, keep_emails=request.form.get("emails") != "delete")
            name = None
        return redirect(url_for("emails_page", group=name) if name else url_for("emails_page"))

    @app.get("/emails/export")
    def emails_export():
        group = request.args.get("group", "")
        text = "\n".join(emailbook.addresses(con(), group, request.args.get("unused") == "1"))
        if request.args.get("download") == "0":
            return Response(text, mimetype="text/plain")
        return Response(text + "\n", mimetype=download_type("text/plain"), headers={
            "Content-Disposition": f'attachment; filename="{export.slug(group or "emails")}.txt"'})

    @app.post("/profiles/addresses")
    def profile_address_save():
        error = profilebook.save_address(con(), request.form)
        return jsonify({"error": error, "addresses": profilebook.saved_addresses(con())}), 400 if error else 200

    @app.post("/profiles/export")
    def profile_export():
        c = con()
        bot = request.form.get("bot", "")
        names = request.form.getlist("names")
        rows = c.execute("SELECT * FROM profiles ORDER BY name").fetchall()
        group = request.form.get("group")
        rows = [r for r in rows if r["name"] in names] if names else \
            [r for r in rows if group is None or (r["group_name"] or "") == group]
        fmt, template = export.templates(c).get(bot, ("json", export.GENERIC))
        texts = [f.read().decode("utf-8", "replace") for f in request.files.getlist("cards") if f.filename]
        cards = {r["name"]: {**wallet.reveal(c, r["card_id"]), "holder": r["card_holder"] or ""}
                 for r in rows if r["card_id"] and wallet.reveal(c, r["card_id"])}  # cards you linked
        cards.update(export.cards_from(texts))
        ext, text = export.export(rows, fmt, template, cards)
        logger.info("exported %d profiles for %s (%d card files used)", len(rows), bot or "generic", len(texts))
        return downloads.hold(text, f"{export.slug(bot or 'generic')}-profiles.{ext}",
                              "text/csv" if ext == "csv" else "application/json")

    @app.post("/upload/<kind>")
    def upload(kind):
        c = con()
        text = b"".join(f.read() for f in request.files.getlist("files")).decode("utf-8", "replace") \
            if kind == "profiles" else None
        try:
            if kind == "webhooks":
                n = sum(parsers.ingest(c, f.read().decode("utf-8", "replace")) for f in request.files.getlist("files"))
            elif kind == "profiles":
                f = request.form
                site = f.get("site_other", "").strip() if f.get("site") == "other" else f.get("site", "")
                n = profiles.ingest(c, text, f.get("bot", ""), site, f.get("group", ""))
                profilematch.match_orders(Store(c).db)  # tie existing orders to the new profiles now
            else:
                return "unknown", 404
            flash(f"Imported {n} {kind} records")
        except Exception as e:  # surface parse problems in the UI
            flash(f"Import failed: {e}")
        return redirect(url_for("imports_page"))

    def start_sync(full=False):
        """Start a background sync unless one is running. run.py also calls this on a timer."""
        config = Config.from_env()
        has_discord = bool(config.discord_bot_token and config.discord_channel_ids)
        ai = app.config.get("AI_STATE")
        if sync_state["running"] or not (config.accounts or has_discord) or (ai and not ai["ready"]) \
                or engines.compare_state["running"]:
            return False
        if resume_note.exists():  # carry on with the sync an update stopped
            full = full or resume_note.read_text().strip() == "full"
            resume_note.unlink(missing_ok=True)
        sync_state["running"] = True
        sync_state["full"] = full
        sync_state["stop"].clear()
        sync_state["last"] = "Starting Gmail sync..."
        threading.Thread(target=background_sync, args=(full,), daemon=True).start()
        return True

    def stop_sync(wait=0):
        """Ask a running sync to stop after the email it's reading. Waits up to `wait` seconds for it."""
        if not sync_state["running"]:
            return False
        sync_state["stop"].set()
        sync_state["last"] = "Stopping the sync after the email it's reading..."
        logger.info("sync stop requested")
        deadline = time.monotonic() + wait
        while sync_state["running"] and time.monotonic() < deadline:
            time.sleep(0.2)
        return True

    def pause_sync_for_update():
        """Updates restart BotTrack, so stop a running sync first and pick it up again after the restart.
        Emails already read are saved, so at most the one being read when it restarts is read again."""
        if not sync_state["running"]:
            return
        resume_note.write_text("full" if sync_state["full"] else "normal")
        stop_sync(wait=20)

    def quick_check():
        """Read the last day of email in each inbox (run.py and the Mac app call this every few minutes).
        Skipped while a full sync runs, which reads them anyway."""
        config = Config.from_env()
        ai = app.config.get("AI_STATE")
        if sync_state["running"] or not config.accounts or (ai and not ai["ready"]) \
                or engines.compare_state["running"] or not mail_lock.acquire(blocking=False):
            return None
        try:
            counts = quick_check_inboxes(config, Store(con()), newest=int(os.environ.get("QUICK_CHECK_NEWEST", 0)),
                                         stop=lambda: sync_state["running"])
            if counts["order"] or counts.get("sale") or counts["botting_expense"]:
                try:
                    Store(con()).repair_cancels()
                    profilematch.match_orders(con())
                    from .orderstore import drop_suggested_items
                    drop_suggested_items(con())
                except Exception:
                    logger.exception("tidying after the quick check failed")
            try:  # once: food orders saved before they were left out (runs here too, so no full sync is needed)
                from .sync import clean_food_orders
                clean_food_orders(config, Store(con()), stop=lambda: sync_state["running"])
            except Exception:
                logger.exception("taking food orders out failed")
            return counts
        except Exception:
            logger.exception("quick check failed")
            return None
        finally:
            mail_lock.release()

    find_state = {"running": False, "last": None, "progress": None}

    def start_find_sales():
        """Look back a year for sale and payout emails from selling platforms (Profit goal > Find sales)."""
        config = Config.from_env()
        if find_state["running"] or sync_state["running"] or not config.accounts:
            return False
        find_state.update(running=True, progress="Starting...")

        def work():
            with mail_lock:
                try:
                    counts = find_sales(config, Store(con()), stop=lambda: sync_state["running"],
                                        progress=lambda t: find_state.update(progress=t))
                    n = counts.get("sale", 0)
                    find_state["last"] = (f"Found {n} sale{'s' if n != 1 else ''}. " if n else "No new sales found. ") \
                        + summary(counts)
                except Exception as e:
                    logger.exception("find sales failed")
                    find_state["last"] = f"Finding sales failed: {e}"
                finally:
                    find_state.update(running=False, progress=None)

        threading.Thread(target=work, daemon=True).start()
        return True

    resale_state = {"running": False, "last": None, "progress": None}

    def start_find_resale(force=False):
        """Re-check a year of mail naming your resale words (Training > Resale products)."""
        from . import resale
        from .sync import find_resale
        config = Config.from_env()
        if resale_state["running"] or sync_state["running"] or find_state["running"] or not config.accounts:
            return False
        if force:
            resale.state(con(), "checked", "")
        resale_state.update(running=True, progress="Starting...")

        def work():
            with mail_lock:
                try:
                    counts = find_resale(config, Store(con()), stop=lambda: sync_state["running"],
                                         progress=lambda t: resale_state.update(progress=t))
                    n = counts.get("order", 0)
                    resale_state["last"] = (f"Found {n} order email{'s' if n != 1 else ''} with resale items. " if n
                                            else "No new receipts with resale items. ") + summary(counts)
                    if n:
                        profilematch.match_orders(con())
                except Exception as e:
                    logger.exception("resale re-check failed")
                    resale_state["last"] = f"Re-checking failed: {e}"
                finally:
                    resale_state.update(running=False, progress=None)

        threading.Thread(target=work, daemon=True).start()
        return True

    app.start_find_resale = start_find_resale
    app.resale_state = resale_state
    app.start_find_sales = start_find_sales
    app.find_state = find_state
    app.start_sync = start_sync
    app.quick_check = quick_check
    app.stop_sync = stop_sync
    app.pause_sync_for_update = pause_sync_for_update
    app.sync_state = sync_state  # the phone's Update button checks it too

    @app.get("/inbox")
    def inbox_page():
        config = Config.from_env()
        filt = request.args.get("f", "Purchases" if "q" not in request.args else "")
        return render_template("inbox.html", q=request.args.get("q", ""), filt=filt, filters=inbox.QUICK_FILTERS,
                               labels=inbox.LABELS, configured=bool(config.accounts))

    @app.get("/inbox/rows")
    def inbox_rows():
        config = Config.from_env()
        filt = request.args.get("f", "Purchases" if "q" not in request.args else "")
        query = request.args.get("q", "").strip() or inbox.QUICK_FILTERS.get(filt) or ""
        store = Store(con())
        try:
            after = json.loads(request.args.get("after") or "null")
        except ValueError:
            after = None
        if filt == inbox.SKIPPED and not request.args.get("q", "").strip():
            rows, nxt = inbox.skipped(store, offset=after if isinstance(after, int) else 0)
            errors = []
        elif config.accounts:
            rows, errors, nxt = inbox.search(config, query, after=after if isinstance(after, dict) else None)
        else:
            rows, errors, nxt = [], [], None
        ids = [r["message_id"] for r in rows]
        decided, marked = {}, {}
        for i in range(0, len(ids), 500):  # only the emails on screen, not every email ever read
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            decided.update(store.db.execute("SELECT message_id, kind FROM emails WHERE message_id IN (%s)"
                                            % marks, chunk).fetchall())
            marked.update((r["message_id"], dict(r)) for r in store.db.execute(
                "SELECT * FROM inbox_labels WHERE message_id IN (%s)" % marks, chunk))
        return render_template("_inbox_rows.html", rows=rows, errors=errors, labels=inbox.LABELS, marked=marked,
                               decided=decided, configured=bool(config.accounts), more=nxt is not None,
                               next=json.dumps(nxt), first=after is None)

    @app.get("/inbox/view")
    def inbox_view():
        email = inbox.open_email(Config.from_env(), request.args.get("account", ""), request.args.get("id", ""))
        if not email:
            return jsonify({"error": "That email couldn't be found in Gmail."}), 404
        return jsonify({"subject": email.subject, "sender": email.sender, "date": email.date,
                        "body": readable(email.body)[:60000]})

    @app.post("/inbox/label")
    def inbox_label():
        label = request.form.get("label", "")
        picks = [json.loads(p) for p in request.form.getlist("pick")]
        if label not in inbox.LABELS or not picks:
            flash("Tick one or more emails and choose a label.")
            return redirect(request.referrer or url_for("inbox_page"))
        config = Config.from_env()
        store = Store(con())
        for row in picks:
            store.set_inbox_label(row, label, "queued")
        llm = llm_for(config)
        threading.Thread(target=inbox.label_emails, args=(config, Store(con()), llm, picks, label), daemon=True).start()
        flash(f"Labelling {len(picks)} email(s) as {inbox.LABELS[label][0]}. The AI re-reads each one and learns "
              "from your answer; refresh in a minute to see the result.")
        return redirect(request.referrer or url_for("inbox_page"))

    @app.get("/api/ai")
    def ai_status():
        return jsonify(app.config.get("AI_STATE") or {"ready": True})

    @app.post("/sync/gmail")
    def sync():
        full = request.form.get("full") == "1"
        config = Config.from_env()
        if not config.accounts and not (config.discord_bot_token and config.discord_channel_ids):
            flash("Add a Gmail inbox or Discord channels first.")
            return redirect(url_for("setup"))
        if start_sync(full):
            flash("Whole-mailbox backfill started. It can take hours; already processed mail is skipped, "
                  "so it is safe to stop and run again." if full else
                  "Gmail sync started. Refresh to see progress.")
        elif app.config.get("AI_STATE") and not app.config["AI_STATE"]["ready"]:
            flash("The AI model is still getting ready; syncing starts by itself when it is.")
        return redirect(url_for("orders"))

    @app.post("/sync/all")
    def sync_all():
        """Everything that comes in by itself, now: Gmail, Discord, linked banks and carrier tracking."""
        started = app.start_sync()
        extra = [name for name, run in app.config.get("SYNC_ALL", []) if run()]
        if carriers.available(os.environ):
            threading.Thread(target=carriers.run, args=(con(), dict(os.environ)), daemon=True).start()
            extra.append("package tracking")
        if started:
            flash("Syncing everything: email and Discord" + (", " + ", ".join(extra) if extra else "") + ".")
        elif sync_state["running"]:
            flash("A sync is already running" + ("; also started " + ", ".join(extra) if extra else "") + ".")
        elif app.config.get("AI_STATE") and not app.config["AI_STATE"]["ready"]:
            flash("The AI model is still getting ready; email syncing starts by itself when it is.")
        elif extra:
            flash("Started " + ", ".join(extra) + ".")
        else:
            flash("Nothing to sync yet. Add an inbox, Discord channels or a bank on Setup.")
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/sync/stop")
    def sync_stop():
        if stop_sync():
            flash("Stopping the sync after the email it's reading. Everything read so far is kept; "
                  "Sync now carries on from there.")
        return redirect(request.referrer or url_for("orders"))

    # The bot's name and channel list come from Discord's API; asking on every Setup visit made the page slow.
    discord_cache = {}

    def discord_info(token):
        hit = discord_cache.get(token)
        if hit and time.monotonic() - hit[0] < 300 and not request.args.get("refresh"):
            return hit[1]
        client = discord.DiscordClient(token)
        me = client.me()
        info = (me.get("username"), me.get("id"), client.channels())
        discord_cache.clear()
        discord_cache[token] = (time.monotonic(), info)
        return info

    @app.get("/setup")
    def setup():
        config = Config.from_env()
        models = installed_models(config.llm_base_url)
        bot, bot_id, channels, discord_error = None, None, [], None
        if config.discord_bot_token:
            try:
                bot, bot_id, channels = discord_info(config.discord_bot_token)
            except discord.DiscordError as e:
                discord_error = str(e)
        return render_template("setup.html", accounts=[a for a, _ in config.accounts], config=config,
                               servers={a: mailserver.server_for(config, a) for a, _ in config.accounts},
                               signed_in={a for a, p in config.accounts if p == mailserver.OAUTH_MICROSOFT},
                               providers=mailserver.NAMES, provider_help=mailserver.HELP, ms_ok=msauth.available(),
                               models=models, synced={a["address"]: a for a in Store(con()).accounts()},
                               bot=bot, bot_id=bot_id, channels=channels, discord_error=discord_error,
                               chosen=set(config.discord_channel_ids), channel_states=discord.channel_states(con()),
                               version=updater.installed_version(), update_settings=updater.settings(),
                               can_update=updater.can_self_update(), backups=updater.backups(),
                               ollama_choices=engines.OLLAMA_CANDIDATES, mlx_choices=engines.mlx_choices(),
                               mlx_ok=engines.mlx_available(), compare=engines.compare_state,
                               best=engines.best(engines.compare_state["results"]),
                               labelled=len(Store(con()).examples()),
                               carrier_keys={c: bool(os.environ.get(k) and os.environ.get(v))
                                             for c, (k, v) in carriers.KEYS.items()},
                               tracking=carriers.state, page_reader=browsertrack._reader is not None,
                               page_tracking=os.environ.get("BROWSER_TRACKING", "1") != "0",
                               can_track=bool(carriers.available(os.environ)),
                               computers=[p["name"] for p in peersync.peers(con())],
                               **mobile.setup_context())

    @app.post("/setup/discord/token")
    def set_discord_token():
        token = request.form.get("token", "").strip()
        if token.lower().startswith("bot "):
            token = token[4:].strip()
        try:
            name = discord.DiscordClient(token).me().get("username")
        except discord.DiscordError as e:
            flash(str(e))
            return redirect(url_for("setup") + "#discord")
        save_env({"DISCORD_BOT_TOKEN": token})
        logger.info("Discord bot connected: %s", name)
        flash(f"Connected as {name}. Now tick the channels your bots post checkouts to.")
        return redirect(url_for("setup") + "#discord")

    @app.post("/setup/discord/channels")
    def set_discord_channels():
        ids = [i for i in request.form.getlist("channel") if i.isdigit()]
        save_env({"DISCORD_CHANNEL_IDS": ",".join(ids)})
        discord_cache.clear()
        logger.info("Discord channels set: %s", ids)
        flash(f"Reading {len(ids)} channel(s). The first pull covers the last year of messages.")
        start_sync()
        return redirect(url_for("setup") + "#discord")

    @app.post("/setup/discord/remove")
    def remove_discord():
        save_env({"DISCORD_BOT_TOKEN": "", "DISCORD_CHANNEL_IDS": ""})
        discord_cache.clear()
        logger.info("Discord disconnected")
        flash("Discord disconnected. Checkouts already read stay on the dashboard.")
        return redirect(url_for("setup"))

    @app.post("/setup/inbox")
    def add_inbox():
        config = Config.from_env()
        address = request.form.get("address", "").strip()
        password = request.form.get("password", "").replace(" ", "").strip()
        if "@" not in address or not password:
            flash("Enter the email address and its app password.")
            return redirect(url_for("setup"))
        server, problem = mailserver.from_form(request.form, address)
        if problem:
            flash(f"{address}: {problem}")
            return redirect(url_for("setup"))
        error = check_login(config, address, password, server)
        if error:
            flash(f"{address}: {error}")
            return redirect(url_for("setup"))
        _keep_inbox(config, address, password, server)
        flash(f"Added {address} ({server.label}). The first sync reads the last year of mail and runs in the background.")
        start_sync()
        return redirect(url_for("orders"))

    def _keep_inbox(config, address, password, server):
        accounts = [a for a in config.accounts if a[0].lower() != address.lower()] + [(address, password)]
        mailserver.save(address, server)
        save_env({"GMAIL_ACCOUNTS": format_accounts(accounts)})
        logger.info("inbox added: %s on %s", address, server.host)
        os.environ.pop("GMAIL_ADDRESS", None)
        os.environ.pop("GMAIL_APP_PASSWORD", None)

    @app.post("/setup/inbox/microsoft")
    def microsoft_start():
        """Sign in with Microsoft (Outlook.com, Hotmail, Microsoft 365). In BotTrack's own window Microsoft's page opens
        in the normal browser and comes back here by itself; from a phone (or "Use a code instead") it shows a code
        to type at microsoft.com/link. The address is optional: it comes from the account that signs in."""
        from .mobile import from_this_mac
        address = request.form.get("address", "").strip()
        try:
            if from_this_mac() and request.form.get("way") != "code":
                port = request.host.rsplit(":", 1)[-1] if ":" in request.host else "80"
                started = msauth.browser_start(port, address)
                opened = False
                if app.config.get("OPEN_BROWSER"):
                    import webbrowser
                    opened = webbrowser.open(started["url"])
                return render_template("inbox_microsoft.html", address=address, browser=started, opened=opened)
            started = msauth.start(address)
        except RuntimeError as e:
            flash(str(e))
            return redirect(url_for("setup") + "#inboxes")
        return render_template("inbox_microsoft.html", address=address, s=started)

    def _microsoft_inbox(address):
        """Open the mailbox with the new sign-in and keep it; returns a problem to show, or None."""
        config = Config.from_env()
        server = mailserver.server_for(config, address)
        server = server if server.provider == "outlook" else mailserver.PRESETS["outlook"]
        error = check_login(config, address, mailserver.OAUTH_MICROSOFT, server)
        if error:
            msauth.forget(address)
            return f"Signed in, but the mailbox didn't open: {error}"
        _keep_inbox(config, address, mailserver.OAUTH_MICROSOFT, server)
        start_sync()
        return None

    @app.get(msauth.REDIRECT_PATH)
    def microsoft_done():
        """Microsoft sends the browser back here after the person allows mail access."""
        state = request.args.get("state", "")
        try:
            address = msauth.browser_finish(state, request.args.get("code", ""),
                                            request.args.get("error", "") or request.args.get("error_subcode", ""))
        except RuntimeError as e:
            return render_template("inbox_microsoft_done.html", error=str(e))
        error = _microsoft_inbox(address)
        msauth.browser_set(state, {"state": "failed", "error": error} if error else {"state": "done", "address": address})
        if not error:
            logger.info("inbox added with Microsoft sign-in (browser)")
        return render_template("inbox_microsoft_done.html", error=error, address=address)

    @app.post("/setup/inbox/microsoft/check")
    def microsoft_check():
        result = msauth.browser_result(request.form.get("state", ""))
        if not result or result["state"] == "signed_in":
            return jsonify(state="waiting")
        if result["state"] == "done":
            flash(f"Added {result['address']} with Microsoft sign-in. The first sync reads the last year of mail.")
            return jsonify(state="done", next=url_for("orders"))
        return jsonify(state="failed", error=result.get("error", "Sign-in failed."))

    @app.post("/setup/inbox/microsoft/poll")
    def microsoft_poll():
        device = request.form.get("device", "")
        try:
            state = msauth.poll(device)
        except RuntimeError as e:
            return jsonify(state="failed", error=str(e))
        if state != "done":
            return jsonify(state=state)
        address = msauth.address_for(device)
        error = _microsoft_inbox(address)
        if error:
            return jsonify(state="failed", error=error)
        flash(f"Added {address} with Microsoft sign-in. The first sync reads the last year of mail.")
        return jsonify(state="done", next=url_for("orders"))

    @app.post("/setup/microsoft-app")
    def set_microsoft_app():
        value = request.form.get("client_id", "").strip()
        if value and not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", value):
            flash("That isn't an Application (client) ID. It looks like 1a2b3c4d-1234-5678-9abc-1234567890ab.")
        else:
            save_env({"MS_CLIENT_ID": value})
            flash("Sign in with Microsoft is ready." if value else "Microsoft app ID removed.")
        return redirect(url_for("setup") + "#inboxes")

    @app.post("/setup/inbox/remove")
    def remove_inbox():
        address = request.form.get("address", "")
        accounts = [a for a in Config.from_env().accounts if a[0] != address]
        save_env({"GMAIL_ACCOUNTS": format_accounts(accounts)})
        mailserver.forget(address)
        msauth.forget(address)
        logger.info("inbox removed: %s", address)
        flash(f"Removed {address}. Orders already found from it stay on the dashboard.")
        return redirect(url_for("setup"))

    @app.post("/setup/model")
    def set_model():
        model = request.form.get("model", "").strip()
        if model:
            save_env({"LLM_MODEL": model})
            logger.info("model set to %s", model)
            flash(f"Using {model} for new emails.")
        return redirect(url_for("setup"))

    @app.post("/setup/carriers")
    def set_carrier_keys():
        carrier = request.form.get("carrier")
        if carrier not in carriers.KEYS:
            return redirect(url_for("setup") + "#tracking")
        key_name, secret_name = carriers.KEYS[carrier]
        if request.form.get("action") == "remove":
            save_env({key_name: "", secret_name: ""})
            flash(f"Removed the {carrier} key.")
            return redirect(url_for("setup") + "#tracking")
        key, secret = request.form.get("key", "").strip(), request.form.get("secret", "").strip()
        if not key or not secret:
            flash(f"Paste both the {carrier} key and its secret.")
            return redirect(url_for("setup") + "#tracking")
        carriers._tokens.pop(carrier, None)
        try:
            carriers._token(carrier, {key_name: key, secret_name: secret})
        except carriers.CarrierError as e:
            flash(f"{carrier} didn't accept that key: {e}")
            return redirect(url_for("setup") + "#tracking")
        save_env({key_name: key, secret_name: secret})
        logger.info("%s tracking key saved", carrier)
        flash(f"{carrier} key works. Checking your open {carrier} packages now.")
        threading.Thread(target=carriers.run, args=(con(), dict(os.environ)), daemon=True).start()
        return redirect(url_for("setup") + "#tracking")

    @app.post("/setup/page-tracking")
    def set_page_tracking():
        on = request.form.get("on") == "1"
        save_env({"BROWSER_TRACKING": "1" if on else "0"})
        logger.info("key-free tracking turned %s", "on" if on else "off")
        flash("Key-free tracking is on." if on else "Key-free tracking is off.")
        return redirect(url_for("setup") + "#tracking")

    @app.post("/tracking/check")
    def check_tracking():
        if not carriers.available(os.environ):
            flash("Turn on key-free tracking or add a USPS, UPS or FedEx key on the Setup page first.")
            return redirect(url_for("setup") + "#tracking")
        threading.Thread(target=carriers.run, args=(con(), dict(os.environ)), daemon=True).start()
        flash("Checking every open package with its carrier. Refresh in a minute.")
        return redirect(request.referrer or url_for("orders"))

    @app.post("/setup/compare")
    def compare_models():
        config = Config.from_env()
        picks = [c.split("|", 1) for c in request.form.getlist("candidate") if "|" in c]
        if not picks:
            flash("Tick at least one model to compare.")
        elif sync_state["running"]:
            flash("A sync is running. Compare models once it finishes.")
        elif engines.start_compare(Store(con()), picks, Path("models").resolve(),
                                   (config.llm_engine, config.llm_model) if app.config.get("AI_STATE") else None):
            flash("Comparing models. Models not downloaded yet are fetched first, so this can take a while; "
                  "syncing pauses until it's done.")
        return redirect(url_for("setup") + "#compare")

    @app.get("/api/compare")
    def compare_status():
        return jsonify(engines.compare_state)

    @app.post("/setup/engine")
    def set_engine():
        engine, model = request.form.get("engine", "ollama"), request.form.get("model", "").strip()
        if engine not in ("ollama", "mlx") or not model:
            return redirect(url_for("setup"))
        save_env({"LLM_ENGINE": engine, "LLM_MODEL": model, "LLM_ADAPTER": ""})
        logger.info("default AI set to %s on %s", model, engine)
        if app.config.get("AI_STATE"):  # the Mac app restarts its engine with the new model
            updater.restart_soon()
            return render_template("restarting.html", what=f"Switched to {model}")
        flash(f"Using {model} for new emails.")
        return redirect(url_for("setup"))

    @app.get("/logs")
    def show_logs():
        files = logs.log_files()
        name = request.args.get("file", "app.log")
        if name not in files:
            name = files[0] if files else "app.log"
        return render_template("logs.html", files=files, name=name, text=logs.tail(name, 400), sends=logs.recent_sends())

    @app.get("/logs/download")
    def download_logs():
        return Response(logs.zip_logs(), mimetype="application/zip",
                        headers={"Content-Disposition": "attachment; filename=order-tracker-logs.zip"})

    def logs_about():
        c = Config.from_env()
        return logs.about(updater.installed_version(), c.llm_engine, c.llm_model)

    @app.get("/logs/send")
    def send_logs_page(note="", error=None):
        files = logs.log_files()
        sizes = {f: (logs.LOG_DIR / f).stat().st_size for f in files if (logs.LOG_DIR / f).exists()}
        return render_template("logs_send.html", files=files, sizes=sizes, about=logs_about(), note=note, error=error,
                               min_chars=logs.NOTE_MIN_CHARS, to=logs.developer_email(), sends=logs.recent_sends(),
                               accounts=[a for a, _ in Config.from_env().accounts])

    @app.post("/logs/send")
    def send_logs():
        note = request.form.get("note", "")[:4000]
        error = logs.note_problem(note)
        if not error and request.form.get("consent") != "yes":
            error = "Tick the box to confirm what's being sent first."
        accounts = dict(Config.from_env().accounts)
        sender = request.form.get("sender") or next(iter(accounts), "")
        if not error and sender not in accounts:
            error = "Connect a Gmail inbox on Setup first: the logs are sent from it."
        if error:  # show the page again with what they typed
            return send_logs_page(note, error)
        try:
            if not mobile.from_this_mac():  # so the developer knows where it was seen
                note += f"\n\n(Sent from a phone: {request.headers.get('User-Agent', '')[:200]})"
            to = logs.send_logs(sender, accounts[sender], note, logs_about())
        except Exception as e:  # SMTP errors and the like; never include the password
            logger.warning("sending logs failed: %s", logs.redact(str(e)))
            logs.record_send(sender, logs.developer_email(), e)
            return send_logs_page(note, f"Couldn't send the logs: {logs.redact(str(e))}. "
                                        "You can download them and send them yourself.")
        logger.info("logs sent to the developer (%s) from %s", to, sender)
        logs.record_send(sender, to)
        flash(f"Logs sent to {to} from {sender}. A copy is in that Gmail's Sent folder. Thanks, that helps fix things faster.")
        return redirect(url_for("show_logs") if mobile.from_this_mac() else url_for("mobile.app_page"))

    @app.post("/update/check")
    def update_check():
        s = updater.check()
        if s["error"]:
            flash(f"Couldn't check for updates: {s['error']}")
        elif s["available"]:
            flash("An update is available. Press Update now to install it.")
        else:
            flash("You're on the latest version.")
        return redirect(request.referrer or url_for("setup"))

    @app.post("/update/install")
    def update_install():
        if not updater.can_self_update():
            flash("This copy runs from a git checkout, so it doesn't update itself. Use git pull.")
            return redirect(url_for("setup"))
        pause_sync_for_update()
        try:
            updater.install()
        except Exception as e:
            logger.exception("update failed")
            start_sync()  # nothing changed, so carry on with the sync the update stopped
            flash(f"Update failed, nothing was changed: {e}")
            return redirect(url_for("setup"))
        updater.restart_soon()
        return render_template("restarting.html", what="Updated")

    @app.get("/whats-new")
    def whats_new():
        """Patch notes for every build since the one BotTrack was updated from."""
        old = updater.whats_new_pending()
        if old is None:
            return jsonify(releases=[])
        try:
            rels = updater.release_notes(updater.build_number(old), updater.build_number(updater.installed_version()))
        except Exception as e:
            logger.warning("couldn't read the patch notes: %s", e)
            return jsonify(releases=[], error="Couldn't load the patch notes right now.")
        return jsonify(releases=rels)

    @app.post("/whats-new/seen")
    def whats_new_seen():
        updater.seen_whats_new()
        return ("", 204)

    @app.post("/update/rollback")
    def update_rollback():
        try:
            updater.rollback()
        except Exception as e:
            flash(f"Couldn't go back: {e}")
            return redirect(url_for("setup"))
        updater.restart_soon()
        return render_template("restarting.html", what="Restored the previous version")

    @app.post("/setup/github")
    def set_github_token():
        save_env({"GITHUB_TOKEN": request.form.get("token", "").strip()})
        updater.check()
        flash("GitHub token saved." if not updater.state["error"] else f"Saved, but the check failed: {updater.state['error']}")
        return redirect(url_for("setup") + "#updates")

    tasks.register(app, db_path)  # Training page: custom tasks, examples and local fine-tuning
    bankpages.register(app, db_path)  # Bank page: statement imports, Plaid, matching charges
    app.register_blueprint(expensepages.pages)  # Expenses: overview, ledger
    return app
