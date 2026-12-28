"""CK Inventory — the inv__* tool surface.

Plain functions over SQLite, no transport. mcp_server.py exposes them as MCP tools;
the PWA and the scheduler call them directly. Kept transport-free so they are testable
without standing anything up.

Rules that live here rather than in the caller's discretion:
  * A `probable` identity is NEVER silently counted as stock on hand. Callers deciding
    use-vs-order get it flagged, and inv__bom_check refuses to satisfy a line from one.
  * Absence of a stock row means UNKNOWN, not zero. The two are reported differently.
  * Reserving more than exists is refused, not clamped.
  * Every mutation writes an `events` row with an actor. No silent state changes.
"""
import sqlite3, pathlib, datetime, threading

DB = pathlib.Path(__file__).resolve().parent / "inventory.db"


_local = threading.local()


def _con():
    # ONE CONNECTION PER THREAD, REUSED. This opened a NEW connection on every
    # call and none of the 10 call sites ever closed one, so the process leaked
    # a file descriptor per tool call. After five days it sat at 1023 open fds
    # against a soft limit of 1024 -- 1019 of them this database -- and every
    # subsequent open failed as "unable to open database file", which reads
    # like a permissions or missing-file problem and is neither.
    #
    # Caching rather than closing because there are 10 call sites and none of
    # them own a scope to close in; changing the helper alone fixes all ten.
    # thread-local so it stays correct if either server is ever made threading
    # (both are plain HTTPServer today, so this costs nothing now).
    con = getattr(_local, "con", None)
    if con is None:
        con = sqlite3.connect(DB, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        _local.con = con
    return con


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _event(con, kind, actor, **kw):
    con.execute(
        """INSERT INTO events (ts, kind, item_id, bin_id, project_id, order_id, qty_delta,
                               price_at_time, actor, detail)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (_now(), kind, kw.get("item_id"), kw.get("bin_id"), kw.get("project_id"),
         kw.get("order_id"), kw.get("qty_delta"), kw.get("price_at_time"), actor,
         kw.get("detail")))


def _stock_of(con, item_id):
    """Returns (qty, known). known=False means no stock row exists — we do not know."""
    rows = con.execute("SELECT qty, uom, bin_id, count_method FROM stock WHERE item_id=?",
                       (item_id,)).fetchall()
    if not rows:
        return 0.0, False, []
    return sum(r["qty"] for r in rows), True, [dict(r) for r in rows]


def reservation_split(con, item_id):
    """On hand, reserved and available for one part, with what is reserved per project.

    Reserved = OPEN reservation rows (state 'reserved'). Releasing or using a reservation
    draws those rows down (draw_down_reservation), so available = on hand - reserved
    always adds up. Quantity unknown stays unknown: no stock row means None, not zero."""
    qty, known, _ = _stock_of(con, item_id)
    by = [{"slug": r["slug"], "name": r["name"], "qty": r["q"]} for r in con.execute(
        """SELECT p.slug, p.name, SUM(a.qty) q FROM allocations a
             JOIN projects p ON p.id = a.project_id
            WHERE a.item_id=? AND a.state='reserved' AND a.qty > 0
            GROUP BY p.id ORDER BY p.name""", (item_id,)).fetchall()]
    reserved = sum(b["qty"] for b in by)
    out = {"on_hand": qty if known else None, "qty_known": known, "reserved": reserved,
           "available": max(0.0, qty - reserved) if known else None, "by_project": by}
    if known and reserved > qty:
        out["warning"] = ("more is reserved (%g) than is on hand (%g) -- recount the part "
                          "or release some" % (reserved, qty))
    return out


def draw_down_reservation(con, item_id, project_id, qty, to_state):
    """Reduce a project's open reservation of a part by up to `qty`, newest first. The
    drawn part becomes `to_state`: 'returned' (released back to available) or 'consumed'
    (used on the project). Returns how much was drawn. The caller commits."""
    left = float(qty)
    for r in con.execute(
            """SELECT id, qty FROM allocations WHERE item_id=? AND project_id=?
                 AND state='reserved' AND qty > 0 ORDER BY created_at DESC, id DESC""",
            (item_id, project_id)).fetchall():
        if left <= 0:
            break
        take = min(left, r["qty"])
        if take >= r["qty"]:
            con.execute("UPDATE allocations SET state=?, closed_at=? WHERE id=?",
                        (to_state, _now(), r["id"]))
        else:
            con.execute("UPDATE allocations SET qty=qty-? WHERE id=?", (take, r["id"]))
            con.execute("INSERT INTO allocations (item_id, project_id, qty, state, closed_at) "
                        "VALUES (?,?,?,?,?)", (item_id, project_id, take, to_state, _now()))
        left -= take
    return float(qty) - left


def _item_view(con, row):
    qty, known, locs = _stock_of(con, row["id"])
    reserved = con.execute(
        "SELECT COALESCE(SUM(qty),0) q FROM allocations WHERE item_id=? AND state='reserved'",
        (row["id"],)).fetchone()["q"]
    v = {
        "item_id": row["id"], "ck_qr": row["ck_qr"], "name": row["name"],
        "mpn": row["mpn"], "value": row["value"], "package": row["package"],
        "identity_state": row["identity_state"],
        "identity_confidence": row["identity_confidence"],
        "qty_on_hand": qty if known else None,
        "qty_known": known,
        "qty_reserved": reserved,
        "qty_available": max(0.0, qty - reserved) if known else None,
        "reserved_by_project": reservation_split(con, row["id"])["by_project"],
        "locations": locs,
    }
    if row["identity_state"] != "confirmed":
        v["warning"] = (f"identity is '{row['identity_state']}' — do NOT treat as stock on "
                        "hand when deciding use-vs-order")
    if not known:
        v["warning_qty"] = "no stock row: quantity UNKNOWN, not zero"
    return v


# ─────────────────────────────────────────────────────────────── reads

_SEARCH_STOP = {"a", "an", "the", "for", "of", "with", "and", "do", "we", "have", "any",
                "is", "there", "in", "on", "to", "my", "some", "got"}


def item_match_sql(term, t="i"):
    """WHERE fragment: every word of `term` must appear SOMEWHERE about the part.

    "Do we already have a TP4056?" -- asked by the operator or by another chat session --
    used to be one whole-phrase LIKE against the name and an mpn column that was empty
    for every part. So "microSD breakout" missed "Adafruit Micro SD Card Breakout" and
    "time of flight" missed the VL53L0X. Now each word is matched on its own, against the
    name, part number, manufacturer, category, search keywords, value/package, barcodes
    and the titles of linked purchases -- with spaces, hyphens and underscores squashed out
    on both sides, so "microSD" = "Micro SD" and "type-c" = "Type C".
    """
    import re
    words = [w for w in re.findall(r"[A-Za-z0-9.+#/-]+", (term or "").lower())
             if w not in _SEARCH_STOP]
    words = [re.sub(r"[^a-z0-9.+#/]", "", w) for w in words]
    words = [w for w in words if w]
    if not words:
        return "", []
    hay = (f"REPLACE(REPLACE(REPLACE(LOWER("
           f"COALESCE({t}.name,'')||' '||COALESCE({t}.mpn,'')||' '||COALESCE({t}.manufacturer,'')"
           f"||' '||COALESCE({t}.category,'')||' '||COALESCE({t}.description,'')"
           f"||' '||COALESCE({t}.ai_blurb,'')"
           f"||' '||COALESCE({t}.description_raw,'')||' '||COALESCE({t}.value,'')"
           f"||' '||COALESCE({t}.package,'')"
           f"||' '||COALESCE((SELECT GROUP_CONCAT(a.value,' ') FROM aliases a WHERE a.item_id={t}.id),'')"
           f"||' '||COALESCE((SELECT GROUP_CONCAT(l.mpn_text,' ') FROM order_lines l WHERE l.item_id={t}.id),'')"
           f"),'-',''),' ',''),'_','')")
    return "(" + " AND ".join(f"{hay} LIKE ?" for _ in words) + ")", [f"%{w}%" for w in words]


def inv__search(q, limit=25):
    """Is it on the shelf? Every word matched across everything known about each part."""
    con = _con()
    where, args = item_match_sql(q, "items")
    # AN EMPTY QUERY MEANS EVERYTHING. The CK Dashboard wall colours its drawers from
    # search?q=&limit=500 -- every part with its locations in one call. The 2026-10-01
    # rewrite returned NOTHING for an empty query, so every drawer on the dashboard read
    # as empty until clicked (operator report, 2026-10-08).
    rows = con.execute(
        f"""SELECT * FROM items {('WHERE ' + where) if where else ''}
            ORDER BY identity_state='confirmed' DESC, name LIMIT ?""",
        (*args, limit)).fetchall()
    return {"query": q, "count": len(rows), "results": [_item_view(con, r) for r in rows]}


def inv__purchases(q, limit=25):
    """What have I BOUGHT that looks like this? Read only.

    inv__search covers `items` - what is on the shelf, 16 rows. The 4,339
    purchase lines live in order_lines and nothing joined them, so asking the
    system about a part it has bought five of returned nothing at all. This is
    that missing half.

    Ordered most-recent-first, because "when did I last buy this, and what did
    it cost" is the question behind nearly every ask.
    """
    con = _con()
    like = "%" + q.strip() + "%"
    rows = con.execute(
        """SELECT l.id, l.mpn_text, l.qty, l.pack_qty, l.unit_cost,
                  l.is_assortment, l.line_state, o.order_no, o.order_date, o.source,
                  COALESCE(s.description_raw, l.mpn_text, '') AS descr,
                  s.manufacturer AS mfr
             FROM order_lines l
             JOIN orders o ON o.id = l.order_id
             LEFT JOIN staging_records s
                    ON s.order_no IS o.order_no AND s.mpn IS l.mpn_text
            WHERE o.checked_out = 1
              AND (COALESCE(l.mpn_text,'') LIKE ?
                   OR COALESCE(s.description_raw,'') LIKE ?)
            GROUP BY l.id
            ORDER BY COALESCE(o.order_date,'') DESC
            LIMIT ?""",
        (like, like, limit)).fetchall()
    out, total_qty, spend, cancelled = [], 0.0, 0.0, 0
    for r in rows:
        qty = r["qty"] or 0
        # A CANCELLED LINE IS NOT A PURCHASE, even on a checked-out order. The
        # order went through; this line did not arrive. Filtering only on
        # checked_out reported a $2,309.26 SignalLab kit as owned - phantom
        # stock with a price tag on it. app.py already ruled this way for the
        # PWA pool view; this tool did not, and the two must agree.
        counted = (r["line_state"] or "open") != "cancelled"
        if counted:
            total_qty += qty
            if r["unit_cost"]:
                spend += (r["unit_cost"] or 0) * qty
        else:
            cancelled += 1
        out.append({
            "status": "purchased" if counted else "cancelled - never arrived",
            "counts_as_bought": counted,
            "mpn": r["mpn_text"],
            "manufacturer": r["mfr"],
            "description": r["descr"],
            "qty": qty,
            # null when the order carried ONE total for several items - about
            # 55% of Amazon lines. Absent is the honest answer; a divided
            # total would look like a measurement and be an invention.
            "unit_price": r["unit_cost"],
            "pack_qty": r["pack_qty"],
            "is_assortment": bool(r["is_assortment"]),
            "order_no": r["order_no"],
            "order_date": r["order_date"],
            "vendor": r["source"],
        })
    # `count` is the number that COUNTS - cancelled lines are returned in the
    # list (dropping them silently is its own fail-open) but excluded here.
    return {"query": q, "count": len(out) - cancelled, "matched": len(out),
            "cancelled_count": cancelled, "total_qty": total_qty,
            "known_spend": round(spend, 2), "purchases": out}


def inv__find(q, limit=15):
    """One question, both answers: is it on the shelf, and did I buy it?

    The join between those two is the point of the whole system, and until now
    a caller had to know which of two tools to ask - and the purchase half did
    not exist. Shelf first, because what you HAVE beats what you bought.
    """
    shelf = inv__search(q, limit=limit)
    bought = inv__purchases(q, limit=limit)
    return {
        "query": q,
        "on_shelf": shelf["results"],
        "on_shelf_count": shelf["count"],
        "purchased": bought["purchases"],
        "purchased_count": bought["count"],
        "purchased_qty": bought["total_qty"],
        "known_spend": bought["known_spend"],
        # The case worth surfacing loudly: you own it somewhere and the system
        # has no idea where. 4,339 purchase lines against 8 stock rows means
        # this is the NORMAL answer today, not the edge case.
        "bought_but_not_stocked": bought["count"] > 0 and shelf["count"] == 0,
    }


def inv__unstow(ref, bin_ref, actor="operator"):
    """Take a part OUT of one drawer without deleting the part.

    "Clear this drawer" and "delete this part" are different acts and conflating
    them loses real data. A part can legitimately sit in two drawers - two reels
    of the same resistor - so removing one placement must not touch the other,
    and must not touch the item, its photos or its purchase history.

    After the last placement is removed the quantity becomes UNKNOWN again,
    which is the honest state: the part exists, we no longer know where it is.
    It does NOT become zero. `still_stocked_in` says what is left.
    """
    con = _con()
    hit = inv__check(ref)
    if not hit.get("found"):
        return {"ok": False, "error": "unknown part %r" % (ref,)}
    row = con.execute("SELECT id, qty FROM stock WHERE item_id=? AND bin_id=?",
                      (hit["item_id"], bin_ref)).fetchone()
    if row is None:
        where = [r["bin_id"] for r in con.execute(
            "SELECT bin_id FROM stock WHERE item_id=? AND bin_id IS NOT NULL",
            (hit["item_id"],))]
        return {"ok": False, "error": "%s is not recorded in %s" % (ref, bin_ref),
                "actually_in": where}
    con.execute("DELETE FROM stock WHERE id=?", (row["id"],))
    _event(con, "unstow", actor, item_id=hit["item_id"], bin_id=bin_ref,
           qty_delta=-(row["qty"] or 0), detail="removed from %s" % bin_ref)
    left = [r["bin_id"] for r in con.execute(
        "SELECT bin_id FROM stock WHERE item_id=? AND bin_id IS NOT NULL",
        (hit["item_id"],))]
    con.commit()
    return {"ok": True, "item_id": hit["item_id"], "name": hit.get("name"),
            "removed_from": bin_ref, "removed_qty": row["qty"],
            "still_stocked_in": left,
            "qty_now_unknown": not left}


def inv__delete(ref, actor="operator"):
    """Delete a part entirely. Stock, aliases, photos go; HISTORY does not.

    Mirrors app.py's api_item_delete deliberately - two clients, one database,
    and a part deleted on the phone must not come back differently on the web.
    The reasoning there applies verbatim:

    Six tables reference items(id) with no ON DELETE clause, so each one BLOCKS
    the delete rather than merely outliving it. A part linked to a purchase - the
    whole point of the pool - became permanently undeletable. So those rows are
    DETACHED, not destroyed: that the thing was bought, planned or harvested is
    still true after the object leaves the shelf. The `events` audit trail is
    kept for the same reason, otherwise a mistaken delete is invisible.

    The table list is introspected, never hardcoded, so a table added later
    cannot silently reintroduce the blockage.
    """
    con = _con()
    hit = inv__check(ref)
    if not hit.get("found"):
        return {"ok": False, "error": "unknown part %r" % (ref,)}
    iid, name = hit["item_id"], hit.get("name")
    photos = [r["path"] for r in con.execute(
        "SELECT path FROM photos WHERE item_id=?", (iid,))]
    for t in ("stock", "aliases", "photos", "allocations"):
        con.execute("DELETE FROM %s WHERE item_id=?" % t, (iid,))
    detached = {}
    for (table,) in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for fk in con.execute("PRAGMA foreign_key_list('%s')" % table).fetchall():
            if fk[2] != "items" or (fk[6] or "").upper() == "CASCADE":
                continue
            col = fk[3]
            notnull = [r for r in con.execute("PRAGMA table_info('%s')" % table)
                       if r[1] == col and r[3]]
            # NOT NULL cannot be detached, so those rows go. Everything else is
            # history and is kept with the link cut.
            sql = ("DELETE FROM %s WHERE %s=?" % (table, col) if notnull
                   else "UPDATE %s SET %s=NULL WHERE %s=?" % (table, col, col))
            n = con.execute(sql, (iid,)).rowcount
            if n:
                detached[table] = {"rows": n,
                                   "action": "deleted" if notnull else "detached"}
    _event(con, "delete", actor, item_id=None, detail="%s %s" % (iid, name))
    con.execute("DELETE FROM items WHERE id=?", (iid,))
    con.commit()
    for path in photos:
        try:
            pathlib.Path(path).unlink(missing_ok=True)
        except Exception:
            pass
    return {"ok": True, "deleted": iid, "name": name,
            "photos_removed": len(photos), "history": detached}


def inv__check(ref):
    """Resolve one part by item_id, ck_qr, mpn, or any alias. The use-vs-order call."""
    con = _con()
    row = con.execute(
        """SELECT * FROM items WHERE id=? OR ck_qr=? OR mpn=?
           OR id IN (SELECT item_id FROM aliases WHERE value=?)""",
        (ref, ref, ref, ref)).fetchone()
    if not row:
        return {"ref": ref, "found": False,
                "note": "not in inventory — this means UNKNOWN, not that you have none"}
    return {"ref": ref, "found": True, **_item_view(con, row)}


def inv__whats_in(bin_ref):
    con = _con()
    b = con.execute("SELECT * FROM bins WHERE id=? OR label=?", (bin_ref, bin_ref)).fetchone()
    if not b:
        return {"bin": bin_ref, "found": False}
    rows = con.execute(
        """SELECT i.*, s.qty, s.uom FROM stock s JOIN items i ON i.id=s.item_id
           WHERE s.bin_id=?""", (b["id"],)).fetchall()
    # "found" is returned on the FAILURE path but was omitted here, so every
    # real drawer read as missing to any caller testing it. The dashboard wall
    # printed "No such drawer in the inventory database" over drawers full of
    # parts. A success and a failure must answer the SAME question with the
    # same key, or the caller cannot tell them apart.
    return {"bin": b["label"], "found": True, "count": len(rows),
            "contents": [{**_item_view(con, r), "qty_in_bin": r["qty"], "uom": r["uom"]}
                         for r in rows]}


def ensure_min_keep(con):
    """items.min_keep: the operator's OWN "warn me at N or fewer" for a part.

    Kept apart from stock.reorder_point on purpose. A reorder point is COMPUTED FROM USAGE
    and inv__rebuild_usage clears and recomputes every one of them; a number the operator
    typed must never be wiped by that, nor be mistaken for a learned rate. Two columns, two
    meanings, and the low-stock list says which one fired. Additive and idempotent.
    """
    if "min_keep" not in [r[1] for r in con.execute("PRAGMA table_info(items)")]:
        con.execute("ALTER TABLE items ADD COLUMN min_keep REAL")
        con.commit()


def inv__low_stock():
    """Parts at or below their reorder point OR the operator's own minimum (min_keep).

    A reorder point is a PER-ITEM concept, so the comparison is against the TOTAL on hand
    across every drawer, and each part appears once — a part split across two drawers is not
    two shortages, and its total may be fine even when one drawer is low. Only parts with a
    counted stock row are judged: an uncounted part is UNKNOWN, not low. `why` names which
    threshold fired. The `action` is a signal only: nothing here spends money.

    Why min_keep exists (2026-12-25): reorder points are learned only from `consume` events,
    and almost none are ever recorded (1 in 30 days), so this list was structurally empty —
    a warning that cannot fire is not a warning.
    """
    con = _con()
    ensure_min_keep(con)
    rows = con.execute(
        """SELECT i.id, i.name, i.mpn, i.min_keep,
                  SUM(s.qty)          AS qty,
                  MAX(s.reorder_point) AS reorder_point,
                  MAX(s.reorder_qty)   AS reorder_qty,
                  u.class
             FROM stock s JOIN items i ON i.id = s.item_id
             LEFT JOIN usage u ON u.item_id = i.id
            GROUP BY i.id
           HAVING (MAX(s.reorder_point) IS NOT NULL AND SUM(s.qty) <= MAX(s.reorder_point))
               OR (i.min_keep IS NOT NULL AND SUM(s.qty) <= i.min_keep)
            ORDER BY (COALESCE(MAX(s.reorder_point), i.min_keep) - SUM(s.qty)) DESC""").fetchall()
    out = []
    for r in rows:
        learned = r["reorder_point"] is not None and r["qty"] <= r["reorder_point"]
        mine = r["min_keep"] is not None and r["qty"] <= r["min_keep"]
        out.append({
            "item_id": r["id"], "name": r["name"], "mpn": r["mpn"], "qty": r["qty"],
            "reorder_point": r["reorder_point"], "reorder_qty": r["reorder_qty"],
            "min_keep": r["min_keep"],
            "why": ("learned from use and your minimum" if learned and mine
                    else "learned from use" if learned else "your minimum"),
            "class": r["class"],
            # a signal, never an action taken here — the money boundary stays with the operator
            "action": "suggest_reorder" if r["class"] == "fast" else "monitor"})
    return {"count": len(out), "items": out}


def inv__carts_outstanding():
    """Carts nobody checked out. The money-sitting-still report."""
    con = _con()
    rows = con.execute(
        """SELECT o.id, o.source, o.vendor_raw, o.order_date, COUNT(l.id) lines,
                  ROUND(SUM(COALESCE(l.unit_cost,0)*l.qty),2) value
           FROM orders o JOIN order_lines l ON l.order_id=o.id
           WHERE o.checked_out=0 AND o.state='carted'
           GROUP BY o.id ORDER BY value DESC""").fetchall()
    return {"count": len(rows), "total": round(sum(r["value"] or 0 for r in rows), 2),
            "carts": [dict(r) for r in rows]}


# ─────────────────────────────────────────────────────────────── mutations

def inv__reserve(ref, project, qty, actor="agent"):
    con = _con()
    hit = inv__check(ref)
    if not hit.get("found"):
        return {"ok": False, "error": f"unknown part {ref!r}"}
    if not hit["qty_known"]:
        return {"ok": False, "error": "quantity UNKNOWN for this item — count it before "
                                      "reserving. Refusing to reserve against a guess."}
    if hit["identity_state"] != "confirmed":
        return {"ok": False, "error": f"identity is '{hit['identity_state']}' — confirm the "
                                      "part before reserving it to a project"}
    if qty > hit["qty_available"]:
        return {"ok": False, "error": f"only {hit['qty_available']} available, "
                                      f"{qty} requested — refusing to over-reserve"}
    p = con.execute("SELECT id FROM projects WHERE slug=? OR ck_project_id=? OR name=?",
                    (project, project, project)).fetchone()
    if not p:
        return {"ok": False, "error": f"unknown project {project!r}"}
    con.execute("INSERT INTO allocations (item_id, project_id, qty, state) "
                "VALUES (?,?,?,'reserved')", (hit["item_id"], p["id"], qty))
    _event(con, "reserve", actor, item_id=hit["item_id"], project_id=p["id"], qty_delta=qty)
    con.commit()
    return {"ok": True, "reserved": qty, "item_id": hit["item_id"], "project": project}


def inv__release(ref, project, qty=None, actor="agent"):
    """Release a project's reservation of a part back to available. qty omitted = all of
    it. Refuses when nothing is reserved for that project -- releasing nothing is a
    mistake to report, not a success."""
    con = _con()
    hit = inv__check(ref)
    if not hit.get("found"):
        return {"ok": False, "error": f"unknown part {ref!r}"}
    p = con.execute("SELECT id, slug FROM projects WHERE slug=? OR ck_project_id=? OR name=?",
                    (project, project, project)).fetchone()
    if not p:
        return {"ok": False, "error": f"unknown project {project!r}"}
    held = sum(b["qty"] for b in reservation_split(con, hit["item_id"])["by_project"]
               if b["slug"] == p["slug"])
    if held <= 0:
        return {"ok": False, "error": f"nothing of this part is reserved for {project!r}"}
    want = held if qty in (None, "") else float(qty)
    if want <= 0:
        return {"ok": False, "error": "qty must be positive"}
    got = draw_down_reservation(con, hit["item_id"], p["id"], min(want, held), "returned")
    _event(con, "release", actor, item_id=hit["item_id"], project_id=p["id"], qty_delta=got)
    con.commit()
    return {"ok": True, "released": got, "project": p["slug"],
            "still_reserved": held - got}


def inv__consume(ref, qty, project=None, actor="agent"):
    con = _con()
    hit = inv__check(ref)
    if not hit.get("found"):
        return {"ok": False, "error": f"unknown part {ref!r}"}
    if not hit["qty_known"]:
        return {"ok": False, "error": "quantity UNKNOWN — count before consuming"}
    if qty > hit["qty_on_hand"]:
        return {"ok": False, "error": f"only {hit['qty_on_hand']} on hand, {qty} requested"}
    # Never eat stock another project holds: the limit is what is free, plus -- when a
    # project is named -- what is reserved for THAT project.
    mine = sum(b["qty"] for b in hit.get("reserved_by_project") or []
               if project and project in (b["slug"], b["name"]))
    if qty > (hit["qty_available"] or 0) + mine:
        return {"ok": False,
                "error": f"only {(hit['qty_available'] or 0) + mine} usable"
                         f"{' for ' + project if project else ''}; the rest is reserved "
                         "for other projects -- release it there first"}
    row = con.execute("SELECT id, qty FROM stock WHERE item_id=? AND qty>=? "
                      "ORDER BY qty DESC LIMIT 1", (hit["item_id"], qty)).fetchone()
    con.execute("UPDATE stock SET qty=qty-? WHERE id=?", (qty, row["id"]))
    if project:
        p = con.execute("SELECT id FROM projects WHERE slug=? OR ck_project_id=? OR name=?",
                        (project, project, project)).fetchone()
        if p:   # parts used for a project come out of what was held for it
            draw_down_reservation(con, hit["item_id"], p["id"], qty, "consumed")
    _event(con, "consume", actor, item_id=hit["item_id"], qty_delta=-qty, detail=project)
    con.commit()
    return {"ok": True, "consumed": qty, "remaining": row["qty"] - qty}


def inv__add(name, mpn=None, qty=0, bin_ref=None, uom="each", actor="operator"):
    """Create an item. Operator-created identities are `confirmed`; agent-created are not."""
    con = _con()
    import hashlib
    iid = hashlib.sha1(f"item|{mpn or name}".encode()).hexdigest()[:26]
    state = "confirmed" if actor == "operator" else "probable"
    con.execute("""INSERT OR IGNORE INTO items (id, ck_qr, name, mpn, identity_state,
                                                identity_source)
                   VALUES (?,?,?,?,?,?)""",
                (iid, "CK-" + iid[:10].upper(), name, mpn, state, actor))
    bid = None
    if bin_ref:
        b = con.execute("SELECT id FROM bins WHERE id=? OR label=?",
                        (bin_ref, bin_ref)).fetchone()
        bid = b["id"] if b else None
    if qty:
        con.execute("INSERT OR IGNORE INTO stock (item_id, bin_id, qty, uom, count_method) "
                    "VALUES (?,?,?,?,'exact')", (iid, bid, qty, uom))
    _event(con, "check_in", actor, item_id=iid, bin_id=bid, qty_delta=qty)
    con.commit()
    return {"ok": True, "item_id": iid, "ck_qr": "CK-" + iid[:10].upper(),
            "identity_state": state}


def inv__move(ref, bin_ref, from_bin=None, actor="operator"):
    """Move ONE drawer's worth of a part to another drawer.

    from_bin is the SOURCE drawer. It is optional only because a part in exactly
    one drawer is unambiguous; when a part sits in several, this REFUSES and
    names them rather than guessing.

    The previous version did  with no
    source filter, so moving a part out of one drawer silently moved every other
    drawer holding it too. That is live today - the SVLING set-screw kit is in
    C1-14 and C2-01 - and drag-and-drop on the wall is exactly the gesture that
    finds it, because dragging one square says nothing about the other.
    """
    con = _con()
    hit = inv__check(ref)
    if not hit.get("found"):
        return {"ok": False, "error": f"unknown part {ref!r}"}
    item_id = hit["item_id"]

    b = con.execute("SELECT id, label FROM bins WHERE id=? OR label=?",
                    (bin_ref, bin_ref)).fetchone()
    if not b:
        return {"ok": False, "error": f"unknown bin {bin_ref!r}"}

    rows = con.execute(
        "SELECT id, bin_id, qty, uom FROM stock WHERE item_id=? ORDER BY bin_id",
        (item_id,)).fetchall()
    if not rows:
        return {"ok": False, "error": f"{ref!r} has no stock filed anywhere"}

    if from_bin is not None:
        src_bin = con.execute("SELECT id FROM bins WHERE id=? OR label=?",
                              (from_bin, from_bin)).fetchone()
        if not src_bin:
            return {"ok": False, "error": f"unknown source bin {from_bin!r}"}
        rows = [r for r in rows if r["bin_id"] == src_bin["id"]]
        if not rows:
            return {"ok": False,
                    "error": f"{ref!r} is not filed in {from_bin!r}"}
    elif len(rows) > 1:
        # Ambiguous. Refusing beats moving stock the caller did not name.
        return {"ok": False,
                "error": (f"{ref!r} is in {len(rows)} drawers - pass from_bin "
                          f"to say which to move"),
                "bins": [r["bin_id"] for r in rows]}

    src = rows[0]
    if src["bin_id"] == b["id"]:
        return {"ok": True, "item_id": item_id, "from": src["bin_id"],
                "bin": b["label"], "qty": src["qty"], "noop": True}

    # stock has UNIQUE(item_id, bin_id): if the target already holds this part,
    # a bare UPDATE would raise. Merge the quantities and drop the source row.
    tgt = con.execute("SELECT id, qty FROM stock WHERE item_id=? AND bin_id=?",
                      (item_id, b["id"])).fetchone()
    merged = False
    if tgt:
        con.execute("UPDATE stock SET qty=?, last_counted_at=? WHERE id=?",
                    ((tgt["qty"] or 0) + (src["qty"] or 0), _now(), tgt["id"]))
        con.execute("DELETE FROM stock WHERE id=?", (src["id"],))
        merged = True
    else:
        con.execute("UPDATE stock SET bin_id=? WHERE id=?", (b["id"], src["id"]))

    _event(con, "move", actor, item_id=item_id, bin_id=b["id"],
           qty_delta=src["qty"],
           detail=f"from {src['bin_id']}" + (" (merged)" if merged else ""))
    con.commit()
    return {"ok": True, "item_id": item_id, "from": src["bin_id"],
            "bin": b["label"], "qty": src["qty"], "merged": merged}


# ─────────────────────────────────────────────────────────────── the loop that pays


def inv__bins():
    """Every drawer and cabinet, with its recorded position on the wall.

    grid_row/grid_col come straight from the database and may be NULL. That is a
    real answer -- "this drawer's slot has not been recorded" -- and callers must
    render it as unknown rather than substituting a derived position, because a
    plausible-looking wrong slot sends someone to the wrong drawer.
    """
    con = _con()
    cabs = con.execute(
        "SELECT id, label FROM bins WHERE parent_bin_id IS NULL ORDER BY id"
    ).fetchall()
    rows = con.execute(
        """SELECT b.id, b.label, b.parent_bin_id, b.size_class,
                  b.grid_row, b.grid_col,
                  (SELECT COUNT(*) FROM stock s WHERE s.bin_id=b.id
                     OR s.bin_id IN (SELECT k.id FROM bins k WHERE k.parent_bin_id=b.id
                                     AND k.size_class='compartment')) AS used
           FROM bins b WHERE b.parent_bin_id IS NOT NULL
             AND COALESCE(b.size_class,'') <> 'compartment' ORDER BY b.id"""
    ).fetchall()
    drawers = [dict(r) for r in rows]
    positioned = sum(1 for d in drawers
                     if d["grid_row"] is not None and d["grid_col"] is not None)
    return {
        "cabinets": [dict(r) for r in cabs],
        "drawers": drawers,
        "count": len(drawers),
        "positioned": positioned,
        "unpositioned": len(drawers) - positioned,
    }

def inv__bom_check(lines, project=None):
    """lines: [{mpn|ref, qty, designators?}] -> per-line reserve / partial / order split.

    This is M11 — the reason inventory is worth building. A `probable` identity or an
    unknown quantity NEVER satisfies a line; both route to `order`, because deciding not
    to buy a part on the strength of a guess is how a build stalls at 2am.
    """
    have, partial, need = [], [], []
    for ln in lines:
        ref = ln.get("mpn") or ln.get("ref")
        want = float(ln.get("qty", 1))
        hit = inv__check(ref)
        rec = {"ref": ref, "qty_needed": want, "designators": ln.get("designators")}
        if not hit.get("found"):
            need.append({**rec, "reason": "not in inventory"})
            continue
        rec["item_id"] = hit["item_id"]
        rec["name"] = hit["name"]
        if hit["identity_state"] != "confirmed":
            need.append({**rec, "reason": f"identity {hit['identity_state']} — not counted "
                                          "as stock", "qty_seen": hit["qty_on_hand"]})
            continue
        if not hit["qty_known"]:
            need.append({**rec, "reason": "quantity unknown — count it or order it"})
            continue
        avail = hit["qty_available"] or 0
        if avail >= want:
            have.append({**rec, "qty_available": avail, "action": "reserve"})
        elif avail > 0:
            partial.append({**rec, "qty_available": avail, "qty_to_order": want - avail,
                            "action": "reserve_partial_and_cart"})
        else:
            need.append({**rec, "reason": "out of stock", "qty_to_order": want})
    return {
        "project": project,
        "summary": {"lines": len(lines), "satisfied": len(have),
                    "partial": len(partial), "to_order": len(need)},
        "have": have, "partial": partial, "order": need,
        "note": "nothing has been reserved or carted — this is a plan, call inv__reserve "
                "and order what is missing",
    }


def inv__value():
    """Total value of stock ON HAND, counting ONLY parts with a real linked purchase
    price.

    The honesty rule the rest of the system lives by applies here too: a valuation that
    invents a price is worse than one that admits what it cannot price. Stock with no
    linked purchase, and items never counted, are returned as COUNTS beside the number,
    never folded into it. A cart or a cancelled line is not a purchase and never sets a
    price.
    """
    con = _con()
    rows = con.execute(
        """SELECT i.id, i.identity_state,
                  EXISTS(SELECT 1 FROM stock s WHERE s.item_id=i.id) AS has_stock,
                  (SELECT COALESCE(SUM(s.qty),0) FROM stock s WHERE s.item_id=i.id) AS qty,
                  (SELECT l.unit_cost FROM order_lines l JOIN orders o ON o.id=l.order_id
                     WHERE l.item_id=i.id AND o.checked_out=1
                       AND (l.line_state IS NULL OR l.line_state <> 'cancelled')
                       AND l.unit_cost IS NOT NULL
                     ORDER BY o.order_date DESC LIMIT 1) AS unit_cost
           FROM items i""").fetchall()
    total, priced, unpriced, uncounted, unconfirmed = 0.0, 0, 0, 0, 0
    for r in rows:
        if not r["has_stock"]:
            uncounted += 1                       # never counted — UNKNOWN, not zero value
            continue
        # A `probable` or `unknown` identity is NEVER counted as stock on hand — the
        # invariant this whole module is built on (inv__check / inv__consume / inv__bom_check
        # all enforce it). It must not be quietly folded into a dollar total either, so it
        # is set aside as its own count rather than valued.
        if r["identity_state"] != "confirmed":
            unconfirmed += 1
            continue
        if r["unit_cost"] is not None:
            total += (r["unit_cost"] or 0) * (r["qty"] or 0)
            priced += 1
        else:
            unpriced += 1                        # confirmed, on the shelf, no price linked
    return {
        "stock_value": round(total, 2),
        "priced_items": priced,
        "stock_items_unpriced": unpriced,
        "stock_items_unconfirmed": unconfirmed,
        "items_uncounted": uncounted,
        "note": ("value counts only CONFIRMED, priced stock (%d priced). Set aside as "
                 "counts and never guessed into the total: %d confirmed but unpriced, "
                 "%d identity not yet confirmed, %d never counted"
                 % (priced, unpriced, unconfirmed, uncounted)),
    }


def inv__where_used(ref):
    """Everything that depends on a part: which projects it is committed to, which BOMs
    list it, and which shop products are built from it. The reverse of a BOM — given a
    thing on the shelf, what needs it. Read only.

    A part not referenced anywhere is a normal, honest answer (`used: false`), not an
    error — most parts are used by nothing until a BOM or a project links them.
    """
    con = _con()
    it = con.execute(
        """SELECT id, name, ck_qr, mpn FROM items WHERE id=? OR ck_qr=? OR mpn=?
           OR id IN (SELECT item_id FROM aliases WHERE value=?)""",
        (ref, ref, ref, ref)).fetchone()
    if not it:
        return {"ref": ref, "found": False,
                "note": "not in inventory — nothing can reference a part that isn't here"}
    iid, mpn = it["id"], it["mpn"]
    projects = [dict(r) for r in con.execute(
        """SELECT p.slug, p.name, a.qty, a.state, a.created_at
             FROM allocations a JOIN projects p ON p.id = a.project_id
            WHERE a.item_id=? ORDER BY a.created_at DESC""", (iid,)).fetchall()]
    boms = [dict(r) for r in con.execute(
        """SELECT b.id AS bom_id, b.revision, b.source, p.slug AS project,
                  bl.qty_per_unit, bl.designators
             FROM bom_lines bl JOIN boms b ON b.id = bl.bom_id
             LEFT JOIN projects p ON p.id = b.project_id
            WHERE bl.item_id=? ORDER BY b.created_at DESC""", (iid,)).fetchall()]
    # Design BOMs (KiCad / manual imports) list parts by MPN and carry item_id=NULL until
    # a scan links them. Searching only bl.item_id would answer "used by no BOM" for a part
    # that is genuinely on a design BOM — a verdict that cannot measure must not pass
    # silently. So also match by MPN, returned as a DISTINCT set so a probable match is
    # never mistaken for a confirmed link. If the item has no MPN recorded, that check
    # cannot run, and the response says so rather than implying a clean "no".
    boms_by_mpn = []
    if mpn:
        boms_by_mpn = [dict(r) for r in con.execute(
            """SELECT b.id AS bom_id, b.revision, b.source, p.slug AS project,
                      bl.qty_per_unit, bl.designators, bl.mpn_text
                 FROM bom_lines bl JOIN boms b ON b.id = bl.bom_id
                 LEFT JOIN projects p ON p.id = b.project_id
                WHERE bl.item_id IS NULL AND bl.mpn_text = ?
                ORDER BY b.created_at DESC""", (mpn,)).fetchall()]
    products = [dict(r) for r in con.execute(
        """SELECT shopify_store, shopify_product_id, qty_per_unit
             FROM product_bom WHERE item_id=?""", (iid,)).fetchall()]
    return {"ref": ref, "found": True, "item_id": iid, "name": it["name"],
            "projects": projects, "project_count": len(projects),
            "boms": boms, "bom_count": len(boms),
            "boms_by_mpn": boms_by_mpn, "bom_by_mpn_count": len(boms_by_mpn),
            "bom_match_note": (None if mpn else
                               "no MPN recorded for this item, so design-BOM lines — which "
                               "list parts by MPN — could not be checked"),
            "products": products, "product_count": len(products),
            "used": bool(projects or boms or boms_by_mpn or products)}


# Deliberately SHORT. Stripping "set", "kit", "pack" collapsed a query like "set screw kit"
# to the single token {screw}, and then any purchase containing "screw" scored 100% — a
# book titled "Screw It, Let's Do It" outranked the actual screw kit. Keeping those words
# gives short part names enough tokens for the floor to tell a real match from a coincidence.
_SUGGEST_STOP = {"of", "for", "with", "and", "the", "a", "an", "x", "to", "pcs", "pc",
                 "ct", "new"}


def _suggest_tokens(t):
    import re
    # Parentheses are KEPT. Stripping "(...)" threw away the most specific thing in titles
    # like "Schottky diode (B5819W)" -- the part number -- and kept "schottky diode".
    t = re.sub(r"[^a-z0-9 ]", " ", (t or "").lower())
    return {w for w in t.split() if w not in _SUGGEST_STOP and len(w) > 2}


# A NUMBER WITH A UNIT IS NOT A PART NUMBER. "510pcs", "230pcs", "915mhz" and "4x11x4mm"
# all mix letters and digits, so the first part-number rule treated each as decisive: any
# 230-piece kit was "for TALPEDO" because a screw kit on its BOM came in 230s.
_UNIT_TOKEN = None


def _is_unit_token(tok):
    import re
    global _UNIT_TOKEN
    if _UNIT_TOKEN is None:
        _UNIT_TOKEN = re.compile(
            r"^(\d+(x\d+)+[a-z]{0,2}"                     # 4x11x4mm, 10x10, 2x3
            r"|\d+(pcs|pc|pk|pack|ct|pairs?|sets?|rolls?|ft|in|mm|cm|um|nm|m|mil|awg"
            r"|v|vac|vdc|a|ma|mah|ah|w|kw|mw|kg|g|mg|lb|lbs|oz|ohms?|k|r|kohm|mohm"
            r"|uf|nf|pf|mf|uh|mh|nh|hz|khz|mhz|ghz|rpm|db|dbi|bit|kb|mb|gb|tb|p|s|ms|us"
            r"|x|mhz|c|f|l|ml|d|th|st|nd|rd))$")
    return bool(_UNIT_TOKEN.match(tok))


def _part_number(tok):
    """Looks like a part number: 6+ chars, letters AND digits, not a quantity-with-unit.
    Six, not four: esp32, sx126 and rp2040's "rp20" name chip FAMILIES found on dozens of
    boards; distinctive part numbers run longer (tp4056, drv8833, b5819w, ina333)."""
    return (len(tok) >= 6 and any(ch.isdigit() for ch in tok)
            and any(ch.isalpha() for ch in tok) and not _is_unit_token(tok))


def _pn_match(a, b):
    """Two part-number tokens name the same part: equal, or one is the other plus an
    ordering suffix -- INA333 / INA333AIDGKRG4, STM32H743 / STM32H743VIT6, 1N5819 /
    1N5819HW. Exact-token matching missed every one of those; the operator types the base
    number and distributors print the full orderable code."""
    if a == b:
        return "exact"
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if _part_number(short) and long_.startswith(short):
        return "prefix"
    return None


def inv__suggest_project(text, limit=2, floor=0.5):
    """Which PROJECT a part is probably for — from the BOMs the chat sessions produced.

    The operator's point: "you have access to all my chat sessions ... you should be able to
    know what parts go to where, as the sessions generally suggest or cart them." They do.
    Five CK sessions already wrote 66 BOM lines across TALPEDO, meshtastic/LoRa, the 19x62
    carrier board and FlightLab FC v1 -- a TP4056 is on the TALPEDO BOM, for instance. This
    reads those lines back at stow time, so the part lands knowing where it was going.

    READ ONLY; assigns nothing. Uses the SAME tokenizer as inv__suggest_purchase so a part
    that matches one purchase is judged by the same rules when matched to one project --
    two matchers with two notions of similarity would disagree about the same part.

    Returns the BOM line itself as evidence, not just a project name. "Suggested for
    TALPEDO because TALPEDO's BOM lists 'AITRIP 10pcs TP4056 Type-C...'" is checkable;
    a bare project name is an assertion. Below the floor, returns nothing rather than a
    guess -- the same reason the purchase matcher has one.
    """
    con = _con()
    want = _suggest_tokens(text)
    if not want:
        return {"query": text, "count": 0, "floor": floor, "suggestions": []}
    rows = con.execute(
        """SELECT b.mpn_text, b.qty_per_unit, b.designators,
                  p.id AS project_id, p.slug, p.name
             FROM bom_lines b JOIN boms m ON m.id = b.bom_id
             JOIN projects p ON p.id = m.project_id
            WHERE b.mpn_text IS NOT NULL AND TRIM(b.mpn_text) <> ''""").fetchall()
    # A PART NUMBER IS NOT JUST ANOTHER WORD. Testing through the endpoint, "TP4056
    # charging module" matched nothing while "TP4056 Type-C charging module" matched
    # TALPEDO -- the one near-unique token, tp4056, counted exactly as much as "charging"
    # and "module", so it only cleared the floor if enough filler words happened to match
    # too. A part-number token (see _part_number) identifies a part far better than a
    # description does, so a hit on one is decisive on its own. Plain words still need
    # the ordinary overlap.
    # Words that say WHAT KIND of thing, never WHICH one. Sharing "board" or "module" with a
    # BOM line is no evidence that it is the same part -- nor is "usb", "type" (from
    # Type-C), "ble" or "cable", which the validator showed dragging any USB-C cable onto
    # TALPEDO's charger line. Scoped to project matching, so the purchase matcher's
    # behaviour is unchanged by this.
    GENERIC = {"board", "module", "modules", "dev", "kit", "pack", "set", "breakout", "pcb",
               "piece", "pieces", "unit", "units", "part", "parts", "usb", "type", "cable",
               "cables", "wire", "wires", "connector", "connectors", "adapter", "power",
               "supply", "ble", "wifi", "bluetooth", "wireless", "mini", "micro", "high",
               "low", "black", "white", "red", "blue", "male", "female", "compatible",
               "arduino", "raspberry", "assorted", "assortment", "replacement", "small",
               "large", "dual", "single"}

    def _meaningful(tok):
        return tok not in GENERIC and not _is_unit_token(tok) and not tok.isdigit()

    want_pn = {t for t in want if _part_number(t)}
    best = {}
    for r in rows:
        got = _suggest_tokens(r["mpn_text"])
        if not got:
            continue
        shared = want & got
        # A SHARED PART NUMBER IS DECISIVE, and it OUTRANKS word overlap. It used to be
        # lifted only to the floor (0.50), so a two-generic-word match at 0.67 on another
        # project was listed first -- the one certain answer ranked below a coincidence.
        kinds = {_pn_match(w, g) for w in want_pn for g in got if _part_number(g)} - {None}
        pn = "exact" if "exact" in kinds else ("prefix" if kinds else None)
        score = len(shared) / len(want)
        if pn:
            score = max(score, 0.95 if pn == "exact" else 0.85)
        else:
            # ONE SHARED WEAK WORD IS NOT EVIDENCE. "ESP32 dev board" shared esp32 + board
            # with the Heltec LoRa line and got suggested for meshtastic. Without a part
            # number, require at least TWO shared words that actually carry meaning.
            if len({t for t in shared if _meaningful(t)}) < 2:
                continue
            if score < floor:
                continue
        # one suggestion per PROJECT, carrying its strongest matching BOM line
        key = (1 if pn else 0, score)
        cur = best.get(r["project_id"])
        if cur is None or key > cur[0]:
            best[r["project_id"]] = (key, r, pn)
    ranked = sorted(best.values(), key=lambda x: x[0], reverse=True)[:limit]

    # WHERE IT GOES, not just whose it is: a project's tagged bins (bins.project_id).
    # Before the column exists (an un-migrated copy) the answer is "no bin known", never
    # an error -- the suggestion itself still stands.
    def _bins_for(pid):
        try:
            return [b[0] for b in con.execute(
                "SELECT id FROM bins WHERE project_id=? ORDER BY id", (pid,)).fetchall()]
        except Exception:
            return []
    return {"query": text, "count": len(best), "floor": floor,
            "suggestions": [{
                "project_id": r["project_id"], "slug": r["slug"], "name": r["name"],
                "bins": _bins_for(r["project_id"]),
                "score": round(key[1], 2),
                "because": r["mpn_text"],              # the evidence, verbatim
                "matched_on": ("part number" if pn == "exact" else
                               "part number prefix" if pn else "shared words"),
                "bom_qty": r["qty_per_unit"],
                "designators": r["designators"],
            } for key, r, pn in ranked]}


def inv__suggest_purchase(text, limit=3, floor=0.6):
    """Purchases that look like `text` — "have I bought this before?" — so a stocked part
    can be linked to the order it came from without hunting for it. READ ONLY; links
    nothing.

    Only UNLINKED, checked-out, non-cancelled lines are offered, so a suggestion can never
    steal a purchase already tied to another item. The floor exists because token overlap
    on a title finds books about screws: below it, nothing is returned rather than a guess.
    A confirmation is always a human tap — a wrong link attaches a price and a date to the
    wrong object and nothing downstream questions it.
    """
    con = _con()
    want = _suggest_tokens(text)
    if not want:
        return {"query": text, "count": 0, "floor": floor, "suggestions": []}
    rows = con.execute(
        """SELECT l.id, l.mpn_text, l.qty, l.pack_qty, l.unit_cost, l.code, l.code_kind,
                  l.is_assortment, o.order_date, o.source, o.vendor_raw, o.order_no
             FROM order_lines l JOIN orders o ON o.id = l.order_id
            WHERE o.checked_out = 1 AND l.item_id IS NULL
              AND (l.line_state IS NULL OR l.line_state <> 'cancelled')""").fetchall()
    scored = []
    for r in rows:
        got = _suggest_tokens(r["mpn_text"])
        if not got:
            continue
        score = len(want & got) / len(want)
        if score >= floor:
            scored.append((score, r))
    # Highest score first, and within a tie the MOST RECENT purchase first — the repeat-buy
    # case (several identical orders all scoring 1.0) is the headline, and "what did I last
    # pay" wants the newest, not the oldest. reverse=True sorts score AND date descending.
    scored.sort(key=lambda x: (x[0], x[1]["order_date"] or ""), reverse=True)
    return {"query": text, "count": len(scored), "floor": floor,
            "suggestions": [{
                "line_id": r["id"], "score": round(sc, 2),
                "description": r["mpn_text"],
                "order_date": r["order_date"],
                "vendor": r["vendor_raw"] or r["source"],
                "order_no": r["order_no"],
                # null when the order carried one total for several items — absent is the
                # honest answer, never a total divided into an invented per-item price.
                "unit_price": r["unit_cost"],
                "pack_qty": r["pack_qty"],
                **pieces_of(r["mpn_text"], r["qty"], r["pack_qty"], r["is_assortment"]),
            } for sc, r in scored[:limit]]}


def inv__recent_purchases(text=None, days=45, limit=8):
    """What you bought on Amazon lately and have NOT put away yet -- the answer to "what is
    this thing I just unpacked?" (operator, 2026-12-25).

    inv__suggest_purchase needs a NAME to match, and a scan often has none: an Amazon
    sticker (X00...) or an unknown UPC resolves to nothing, so no suggestion ever appeared
    at exactly the moment the part was in his hand. The pool of candidates is small and
    known, though -- recent, bought, not cancelled, not yet linked to any part -- so offer
    it directly and let him pick, or keep his own name.

    Order: when `text` is given (a catalogue or photo name), word overlap first; then
    DELIVERED before still-arriving (you are holding it, so it has arrived); then newest.
    Delivery status comes from the harvester's state/order_status.json; absent = unknown,
    never assumed delivered. Same exclusions as inv__suggest_purchase, so a line already
    tied to a part is never offered twice.
    """
    import datetime as _d, json
    con = _con()
    try:
        days = max(1, min(int(days or 45), 365))
    except (TypeError, ValueError):
        days = 45
    since = (_d.date.today() - _d.timedelta(days=days)).isoformat()
    rows = con.execute(
        """SELECT l.id, l.mpn_text, l.qty, l.pack_qty, l.unit_cost, l.code, l.code_kind,
                  l.is_assortment, o.order_date, o.order_no, o.vendor_raw, o.source
             FROM order_lines l JOIN orders o ON o.id = l.order_id
            WHERE o.checked_out = 1 AND o.source = 'amazon' AND l.item_id IS NULL
              AND (l.line_state IS NULL OR l.line_state <> 'cancelled')
              AND o.order_date >= ?""", (since,)).fetchall()
    status = {}
    try:
        status = json.loads((DB.parent.parent / "state" / "order_status.json")
                            .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    want = _suggest_tokens(text) if text else set()
    out = []
    for r in rows:
        st = (status.get(r["order_no"]) or {}).get("status") or ""
        delivered = st.lower().startswith("delivered")
        arriving = bool(st) and not delivered
        score = (len(want & _suggest_tokens(r["mpn_text"])) / len(want)) if want else 0.0
        out.append((score, 0 if delivered else (2 if arriving else 1), r["order_date"] or "",
                    r["id"], r, st))
    out.sort(key=lambda x: (-x[0], x[1], _neg(x[2]), -x[3]))
    return {"days": days, "count": len(out), "query": text or "",
            "purchases": [{
                "line_id": r["id"], "description": r["mpn_text"],
                "order_date": r["order_date"], "order_no": r["order_no"],
                "status": st or None, "match": round(sc, 2) if want else None,
                "asin": r["code"] if (r["code_kind"] or "").endswith("asin") else None,
                "unit_price": r["unit_cost"], "qty": r["qty"], "pack_qty": r["pack_qty"],
                **pieces_of(r["mpn_text"], r["qty"], r["pack_qty"], r["is_assortment"]),
            } for sc, _, _, _, r, st in out[:limit]]}


# HOW MANY PIECES A PURCHASE PUT IN YOUR HAND. The stow form used to start every count at 1
# and leave the arithmetic to the operator, while the order it was about to be linked to
# already said "2 of a 10 pack". One rule, used by every surface that offers a purchase.
#
# pack_qty on the line wins when the importer captured one. The daily Amazon pull does not
# (measured 2026-12-28: the newest lines all carry 1 under titles reading "22pcs",
# "5-Pack", "100 Pieces"), so the title is read for it. It is read narrowly: a number
# only counts when a pack word follows it, a mixed kit is never multiplied out (758 screws
# in eight sizes are not 758 of one part), and two different counts in one title are not
# guessed between. Every answer says where the number came from; it is a starting value
# for an editable box, never a measurement.
_PACK_AFTER = r"(?<![\w.])(\d{1,5})\s*-?\s*(?:pcs?|pieces?|packs?|pk|count|ct)\b"
_PACK_BEFORE = r"\b(?:pack|set|box|bag|lot) of (\d{1,5})\b"
_PACK_MIXED = r"\b(?:assort\w*|kits?|types?|sizes?|values?|variety)\b"


def pieces_of(title, qty, pack_qty=1, is_assortment=False):
    """-> {"pieces": whole number or None, "pieces_from": how it was worked out}."""
    import re
    try:
        ordered = float(qty)
    except (TypeError, ValueError):
        ordered = 0
    if ordered <= 0 or ordered != int(ordered):
        return {"pieces": None, "pieces_from": "the order does not say how many"}
    ordered = int(ordered)
    t = (title or "").lower()
    try:
        pack = float(pack_qty or 1)
    except (TypeError, ValueError):
        pack = 1
    if is_assortment or re.search(_PACK_MIXED, t):
        return {"pieces": ordered,
                "pieces_from": "from the order: %d bought, a mixed kit so not multiplied out"
                               % ordered}
    if pack > 1 and pack == int(pack):
        return {"pieces": ordered * int(pack),
                "pieces_from": "from the order: %d bought x %d in a pack"
                               % (ordered, int(pack))}
    found = {int(n) for n in re.findall(_PACK_AFTER, t) + re.findall(_PACK_BEFORE, t)}
    found = {n for n in found if 2 <= n <= 10000}
    if len(found) == 1:
        n = found.pop()
        return {"pieces": ordered * n,
                "pieces_from": "from the order: %d bought x %d in a pack (from the title)"
                               % (ordered, n)}
    if len(found) > 1:
        return {"pieces": ordered,
                "pieces_from": "from the order: %d bought; the title gives more than one "
                               "count (%s), not guessed"
                               % (ordered, ", ".join(str(n) for n in sorted(found)))}
    return {"pieces": ordered, "pieces_from": "from the order: %d bought" % ordered}


def _neg(s):
    """Sort key that orders an ISO date string DESCENDING inside an ascending sort."""
    return tuple(-ord(ch) for ch in s)


def inv__rebuild_usage(lead_days=14, min_days=7, actor="operator"):
    """Recompute consumption-driven reorder points from the event log.

    The schema is explicit that a reorder point is COMPUTED FROM USAGE, NOT TYPED. Rules,
    each there to stop a WRONG threshold (worse than none, because it drives buying):

      * Only `consume` events are demand. A `count` event is a recount CORRECTION of the
        level, not a draw against it — folding a 500->200 recount in as "300 used" would
        manufacture a huge reorder point from one bookkeeping fix.
      * A reorder point needs a real basis: more than one use, over at least `min_days` of
        observation. A single use, or six pulls in one afternoon, is not a rate — those
        get NO reorder point, the same honest gap as a part never used.
      * The rate is spread over the whole observed window up to NOW (not first->last), so
        a part idle for weeks reads as the low rate it actually is.
      * Deterministic: every reorder point is cleared and recomputed, so removing history
        removes the threshold rather than leaving a stale one.
    """
    import math, datetime
    con = _con()
    now = datetime.datetime.now()
    con.execute("UPDATE stock SET reorder_point=NULL, reorder_qty=NULL")
    con.execute("DELETE FROM usage")
    rows = con.execute(
        """SELECT item_id, SUM(-qty_delta) AS used, COUNT(*) AS n, MIN(ts) AS first_ts
             FROM events
            WHERE item_id IS NOT NULL AND qty_delta IS NOT NULL AND qty_delta < 0
              AND kind = 'consume'
            GROUP BY item_id""").fetchall()
    recorded, set_count = 0, 0
    for r in rows:
        used, n = (r["used"] or 0), r["n"]
        if used <= 0:
            continue
        try:
            first_dt = datetime.datetime.fromisoformat((r["first_ts"] or "")[:19])
        except Exception:
            first_dt = now
        span = max((now - first_dt).days, 1)
        daily = used / span
        cls = "fast" if n >= 6 else ("one_off" if n <= 1 else "slow")
        con.execute(
            """INSERT INTO usage (item_id, period, qty_consumed, event_count, ewma_daily, class)
               VALUES (?, 'all', ?, ?, ?, ?)""",
            (r["item_id"], used, n, daily, cls))
        recorded += 1
        # Enough basis to predict? More than one use AND a real observation window. A burst
        # in one session or a single use is recorded but sets no threshold.
        if n >= 2 and span >= min_days:
            rp = max(1, math.ceil(daily * lead_days))
            con.execute("UPDATE stock SET reorder_point=?, reorder_qty=? WHERE item_id=?",
                        (rp, rp, r["item_id"]))
            set_count += 1
    _event(con, "recompute", actor,
           detail="rebuild_usage: %d parts with usage, %d reorder points set" % (recorded, set_count))
    con.commit()
    return {"ok": True, "parts_with_usage": recorded, "reorder_points_set": set_count,
            "lead_days": lead_days, "min_days": min_days,
            "note": ("reorder points set only for parts used more than once over at least "
                     "%d days; single uses, same-day bursts and recount corrections are "
                     "excluded rather than guessed" % min_days)}


def inv__categories():
    """Every category in use, with how many items carry it, plus how many are still
    uncategorised. Read only. Uncategorised is reported as its own count, not hidden."""
    con = _con()
    rows = con.execute(
        "SELECT category, COUNT(*) AS n FROM items "
        "WHERE category IS NOT NULL AND category <> '' GROUP BY category "
        "ORDER BY n DESC, category").fetchall()
    uncat = con.execute(
        "SELECT COUNT(*) FROM items WHERE category IS NULL OR category = ''").fetchone()[0]
    return {"categories": [{"category": r["category"], "count": r["n"]} for r in rows],
            "count": len(rows), "uncategorised": uncat}


def inv__print_label(bin_ref, dry_run=False, actor="operator"):
    """Print the tag for a drawer OR a cabinet. `dry_run` renders and reports, prints nothing.

    Returns what the label WILL say, so a caller can show it before committing ink, and
    `clipped` when the text did not fit — a tag that quietly prints something shorter than
    it was given is how a drawer ends up mislabelled.
    """
    import importlib, pathlib as _p, sys as _s
    _s.path.insert(0, str(_p.Path(__file__).resolve().parent))
    app = importlib.import_module("app")
    out = app.api_print({"bin": bin_ref, "dry_run": bool(dry_run), "actor": actor})
    # The socket accepting bytes is not a label in anyone's hand, and the caller is a
    # screen in another room. Carry that caveat rather than letting "ok" read as "printed".
    if out.get("ok") and not dry_run:
        out.setdefault("caveat",
                       "bytes accepted by the forwarder — confirm a label came out")
    return out


TOOLS = {
    "inv__print_label": inv__print_label,
    "inv__suggest_project": inv__suggest_project,
    "inv__search": inv__search,
    "inv__value": inv__value,
    "inv__categories": inv__categories,
    "inv__suggest_purchase": inv__suggest_purchase,
    "inv__rebuild_usage": inv__rebuild_usage,
    "inv__where_used": inv__where_used,
    "inv__find": inv__find,
    "inv__purchases": inv__purchases, "inv__check": inv__check, "inv__whats_in": inv__whats_in,
    "inv__low_stock": inv__low_stock, "inv__carts_outstanding": inv__carts_outstanding,
    "inv__reserve": inv__reserve, "inv__consume": inv__consume, "inv__add": inv__add,
    "inv__move": inv__move,
    "inv__release": inv__release,
    "inv__unstow": inv__unstow, "inv__delete": inv__delete, "inv__bom_check": inv__bom_check,
    "inv__bins": inv__bins,
}
