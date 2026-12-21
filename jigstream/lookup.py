"""One place, everything tied to it: the profiles that ship to a base address (jig units and prefixes dropped),
the checkouts sent there and the order emails that shipped there. Opened from any address on Drops, Orders or
Profiles."""
from . import drop


def address(con, label, orders):
    place = drop.label_cluster(label)
    if not place:
        return None
    homes = drop.profile_addresses(con)
    names = {n for n, w in homes.items() if drop.cluster(w) == place}
    checkouts = [c for c in drop.rows(con) if c.get("where") and drop.cluster(c["where"]) == place]
    shipped = [o for o in orders if (w := drop.order_address(o)) and drop.cluster(w) == place]
    profiles = sorted((dict(p, full=homes[p["name"]]["full"]) for p in
                       map(dict, con.execute("SELECT name, site, group_name FROM profiles")) if p["name"] in names),
                      key=lambda p: p["name"].lower())
    return {"label": label, "profiles": profiles, "checkouts": sorted(checkouts, key=lambda c: c["ts"] or "", reverse=True),
            "orders": shipped, "tally": drop.tally(checkouts), "full_addresses": drop.full_addresses(checkouts),
            "spend": sum(o["total"] or 0 for o in shipped if (o["shipping_status"] or "") not in
                         ("cancelled", "returned", "refunded", "not_an_order"))}


def label_of(w):
    return f"{w['base']} · {w['zip']}" if w and w["zip"] else (w or {}).get("base", "")
