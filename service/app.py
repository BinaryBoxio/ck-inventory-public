"""CK Inventory — bench server. Stdlib only.

    python app.py              → http://0.0.0.0:8077
    tailscale serve --bg 8077  → HTTPS on the tailnet, which is what the iPhone camera needs

Serves the scan PWA and the small REST surface behind it. Deliberately separate from
mcp_server.py: agents get MCP, the bench gets HTTP, both over the same tools.py.
"""
import json, sqlite3, pathlib, mimetypes, datetime, hashlib, socket, re, urllib.request
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

HERE = pathlib.Path(__file__).resolve().parent
DB   = HERE / "inventory.db"
PWA  = HERE / "pwa"

# ── auth ─────────────────────────────────────────────────────────────────────
# On a LAN this is belt-and-braces. Behind Cloudflare it is the only thing between the
# operator's inventory and anyone who guesses the URL, so it is on by default and the
# service refuses to start without a token rather than quietly running open.
TOKEN_FILE = HERE / "token.txt"


def _token():
    if not TOKEN_FILE.exists():
        import secrets
        TOKEN_FILE.write_text(secrets.token_urlsafe(24), encoding="utf-8")
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


TOKEN = _token()
NO_AUTH = False                 # module-level default; --no-auth flips it in __main__
MIRROR = False                  # --mirror: read-only copy kept current by a sync job

# The SHELL is open; the DATA is not.
#
# Gating the page itself looked stricter and was actually broken: the QR carries ?k=, the
# page stores the token and strips it from the URL, and then every RETURN visit — reload,
# bookmark, home-screen icon — asks for "/" with no token and gets a 401. It worked
# exactly once per device, which is the worst kind of broken.
#
# The shell is HTML and JS with no data in it. Everything that reads or writes the
# inventory stays gated, and the page surfaces a clear "not authorised" if its stored
# token is missing or stale.
OPEN_PATHS = {"/cert", "/", "", "/index.html", "/favicon.ico",
              "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png",
              "/apple-touch-icon-120x120.png",
              "/apple-touch-icon-120x120-precomposed.png"}
OPEN_PREFIXES = ("/vendor/",   # the vendored ZXing decoder — public library code
                 "/b/")        # bin-label landing: it only REDIRECTS to /?bin=,
                               # carries no data, and must work from a phone camera
                               # that has never seen a token. The app behind it is
                               # still gated, so this exposes nothing.


_THREAD_CONNS = threading.local()


def con():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    # Remembered per thread so the request (or background pass) that opened it closes it
    # when it ends -- see _close_thread_conns. Most handlers never call close() and relied
    # on garbage collection, which on a quiet server almost never ran: 510 connections
    # leaked over 10 days and the service died at its 1,024 file limit (2026-11-24).
    lst = getattr(_THREAD_CONNS, "open", None)
    if lst is None:
        lst = _THREAD_CONNS.open = []
    lst.append(c)
    return c


def _close_thread_conns():
    """Close every connection this thread opened through con(). Uncommitted work rolls
    back, which is right: a handler that wanted it kept has already committed."""
    for c in getattr(_THREAD_CONNS, "open", None) or []:
        try:
            c.close()
        except Exception:
            pass
    _THREAD_CONNS.open = []


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


# ─────────────────────────────────────────────────────────────── api

def api_bins(_):
    c = con()
    rows = c.execute("""SELECT b.id, b.label, b.parent_bin_id,
                               (SELECT COUNT(*) FROM stock s WHERE s.bin_id=b.id) used
                        FROM bins b WHERE b.parent_bin_id IS NOT NULL ORDER BY b.id""").fetchall()
    cabs = c.execute("""SELECT id, label FROM bins WHERE parent_bin_id IS NULL
                        ORDER BY id""").fetchall()
    return {"cabinets": [dict(r) for r in cabs], "drawers": [dict(r) for r in rows]}


def api_lookup(q):
    """Resolve a scanned code. Not-found is a normal answer, not an error."""
    code = (q.get("code") or [""])[0].strip()
    if not code:
        return {"error": "no code"}
    c = con()
    row = c.execute(
        """SELECT * FROM items WHERE ck_qr=? OR mpn=? OR id=?
           OR id IN (SELECT item_id FROM aliases WHERE value=?)""",
        (code, code, code, code)).fetchone()
    if not row:
        # NOT ON THE SHELF IS NOT THE END OF THE QUESTION. Eleven years of purchases sit
        # in order_lines, keyed by the vendor's own code, and a scan that ignores them
        # throws away the best answer we have: "you bought this before, here is what it
        # was and what you paid". This is exactly what the pool was built for and nothing
        # was asking it.
        #
        # Reported as found_in="history", never as stock. A purchase is not a thing on a
        # shelf, and conflating them is the error the pool model exists to prevent.
        pool = c.execute(
            """SELECT l.id, l.mpn_text, l.qty, l.pack_qty, l.is_assortment, l.unit_cost,
                      l.code, l.code_kind,
                      l.line_state, o.source, o.vendor_raw, o.order_no, o.order_date,
                      o.checked_out
               FROM order_lines l JOIN orders o ON o.id = l.order_id
               WHERE l.code = ? COLLATE NOCASE
               ORDER BY o.checked_out DESC, o.order_date DESC LIMIT 1""",
            (code,)).fetchone()
        if pool:
            url, exact = _pool_link(pool["code"], pool["code_kind"],
                                    pool["source"], pool["mpn_text"])
            bought = bool(pool["checked_out"]) and pool["line_state"] != "cancelled"
            return {"code": code, "found": False, "found_in": "history",
                    "suggest_name": pool["mpn_text"],
                    "line_id": pool["id"],
                    "last_paid": pool["unit_cost"],
                    "last_bought_on": pool["order_date"],
                    "vendor": pool["vendor_raw"] or pool["source"],
                    "order_no": pool["order_no"],
                    "counts_as_bought": bought,
                    # a starting count for the stow form, only for a real purchase
                    **(_T.pieces_of(pool["mpn_text"], pool["qty"], pool["pack_qty"],
                                    pool["is_assortment"]) if bought else {}),
                    "url": url, "url_exact": exact,
                    "note": ("you bought this before — not on a shelf yet"
                             if bought else
                             "this was only ever in a cart, never bought")}
        return {"code": code, "found": False}
    loc = c.execute("""SELECT s.qty, s.uom, s.bin_id FROM stock s WHERE s.item_id=?""",
                    (row["id"],)).fetchall()
    # The part's own codes (UPC, ASIN, Amazon FNSKU, distributor numbers) and its newest
    # photo, so a pick from the queue shows WHAT it is without a scan (operator, 12-23).
    codes = [dict(r) for r in c.execute(
        "SELECT kind, value FROM aliases WHERE item_id=? ORDER BY id", (row["id"],))]
    ph = c.execute("SELECT id FROM photos WHERE item_id=? ORDER BY captured_at DESC LIMIT 1",
                   (row["id"],)).fetchone()
    return {"code": code, "found": True, "item_id": row["id"], "name": row["name"],
            "mpn": row["mpn"], "ck_qr": row["ck_qr"],
            "identity_state": row["identity_state"],
            "codes": codes, "photo_url": f"/photos/{ph['id']}.jpg" if ph else None,
            "min_keep": row["min_keep"] if "min_keep" in row.keys() else None,
            "stock": [dict(r) for r in loc]}


ACTORS = ("operator", "audit", "importer", "quartermaster")


def actor_of(body):
    """Who is doing this. Defaults to the operator, because the phone sends nothing.

    Restricted to a known set: an audit must be able to say it is an audit, but this must
    never become a free-text field that lets any caller sign an event as anyone.
    """
    a = (body or {}).get("actor")
    return a if a in ACTORS else "operator"


def api_stow(body):
    # Same rule as api_item_update: an exception part-way through a stow must not leave an
    # abandoned write holding the database lock until garbage collection.
    c = con()
    try:
        return _stow(c, body)
    finally:
        try:
            c.rollback()
        finally:
            c.close()


def _stow(c, body):
    """The whole point: put a scanned thing in a drawer and get it off the desk.

    Operator-scanned identity is `confirmed` — a human looked at the physical object.
    That is the ONLY path in this system that produces a confirmed identity.
    """
    code = (body.get("code") or "").strip()
    name = (body.get("name") or "").strip()
    binid = (body.get("bin") or "").strip()
    qty = float(body.get("qty") or 0)
    kind = body.get("code_kind") or "upc"
    if not name and not code:
        return {"ok": False, "error": "need a name or a code"}
    # A barcode is not a name. Stowing with a code and no name produced an item literally
    # called "012345678905" -- confirmed identity, permanent, and meaningless in every
    # later search. If we have nothing better, look in the purchase history before
    # inventing junk, and mark it UNKNOWN rather than confirmed if we still have nothing.
    if binid and not c.execute("SELECT 1 FROM bins WHERE id=?", (binid,)).fetchone():
        return {"ok": False, "error": f"no drawer {binid}"}

    existing = None
    if code:
        # `id` too: a part picked from the queue that has no CK code is sent by its id, and
        # missing it here would mint a duplicate part named after the id.
        existing = c.execute(
            "SELECT * FROM items WHERE ck_qr=? OR mpn=? OR id=? "
            "OR id IN (SELECT item_id FROM aliases WHERE value=?)",
            (code, code, code, code)).fetchone()
    else:
        # A name-only stow of something already stowed by name lands on the same id --
        # it is the same part, and must hit the add-or-recount question below rather than
        # sail past it as "new".
        existing = c.execute("SELECT * FROM items WHERE id=?", (
            hashlib.sha1(f"item|{name}".encode()).hexdigest()[:26],)).fetchone()

    # Only a NEW item needs a name invented for it. This used to run before the lookup, so
    # topping up a KNOWN part with the name box empty renamed it "Unidentified part
    # (code)" -- and stamped that placeholder `confirmed`. Caught by the stow test.
    named_from = "operator" if name else None
    if not name and code and not existing:
        hist = c.execute(
            """SELECT l.mpn_text FROM order_lines l JOIN orders o ON o.id = l.order_id
               WHERE l.code = ? COLLATE NOCASE AND l.mpn_text IS NOT NULL
               ORDER BY o.checked_out DESC, o.order_date DESC LIMIT 1""", (code,)).fetchone()
        if hist:
            name, named_from = hist["mpn_text"], "history"
        else:
            name, named_from = "Unidentified part (%s)" % code, "unknown"

    # "3" is ambiguous when 10 are already in the drawer: a recount, or three more
    # arriving? The server used to default to "set", so any client path that forgot to
    # ask -- a map pick, a stale flag, a name-only repeat -- silently replaced a count.
    # Now: when the part already has a row in THIS drawer and the caller did not say which,
    # nothing is written and the caller is told to ask. Checked before any write.
    mode = (body.get("mode") or "").strip().lower()
    if mode and mode not in ("add", "set"):
        return {"ok": False, "error": f"mode must be add or set, not {mode!r}"}
    prior = None
    if binid and existing:
        prior = c.execute("SELECT id, qty FROM stock WHERE item_id=? AND bin_id=?",
                          (existing["id"], binid)).fetchone()
        if prior and not mode:
            return {"ok": False, "needs_mode": True, "bin": binid,
                    "item_id": existing["id"], "name": existing["name"],
                    "current_qty": prior["qty"],
                    "error": (f"{existing['name']} already has {prior['qty']:g} in {binid} "
                              "-- add to it, or replace the count?")}

    # A DIFFERENT part already in this drawer. Sharing is allowed (two brands of the same
    # thing), but it has to be a decision: the stow picker advances on its own, and a part
    # landing on top of another one unnoticed is how drawers got "overwritten" (operator,
    # 2026-12-23). Opt-in via guard_shared so other callers of /api/stow are unchanged.
    # Not asked when this part is ALREADY in the drawer (`prior`): topping it up is not a
    # new decision to share -- that was made when it first went in.
    if binid and body.get("guard_shared") and not body.get("share") and not prior:
        me = existing["id"] if existing else \
            hashlib.sha1(f"item|{code or name}".encode()).hexdigest()[:26]
        others = c.execute("""SELECT i.name, s.qty FROM stock s JOIN items i ON i.id=s.item_id
                              WHERE s.bin_id=? AND s.item_id<>? ORDER BY s.qty DESC""",
                           (binid, me)).fetchall()
        if others:
            return {"ok": False, "needs_share": True, "bin": binid,
                    "others": [{"name": r["name"], "qty": r["qty"]} for r in others],
                    "error": f"{binid} already holds {others[0]['name']} -- share the drawer?"}

    # Does this drawer already carry a RIGHT tag? Measured BEFORE the write. A drawer that
    # holds something now has a tag naming it. An EMPTY drawer's old tag names whatever
    # was in it when that tag printed: right only when that was this same part (refilled),
    # stale otherwise -- C8-22's tag still said "SunnySky" after the motors moved out, a
    # lever-nut stow there printed nothing, and the Print button then hit the next drawer
    # (operator, 2026-12-28). The phone auto-prints when this is false; the Print button
    # still prints on demand. A compartment counts as tagged when its drawer is.
    tag_bins = [binid]
    if binid:
        pr = c.execute("SELECT parent_bin_id FROM bins WHERE id=? AND size_class=?",
                       (binid, COMPARTMENT)).fetchone()
        if pr:
            tag_bins.append(pr["parent_bin_id"])
    stowing = existing["id"] if existing else None

    def _tag_fits(tb):
        if c.execute("SELECT 1 FROM stock WHERE bin_id=? LIMIT 1", (tb,)).fetchone():
            return True
        last = c.execute("SELECT id FROM events WHERE kind='label_print' AND bin_id=? "
                         "ORDER BY id DESC LIMIT 1", (tb,)).fetchone()
        if not last or not stowing:
            return False
        named = c.execute("SELECT item_id FROM events WHERE kind IN ('check_in','move') "
                          "AND bin_id=? AND id<? ORDER BY id DESC LIMIT 1",
                          (tb, last["id"])).fetchone()
        return bool(named) and named["item_id"] == stowing
    drawer_labelled = bool(binid) and any(_tag_fits(tb) for tb in tag_bins)

    if existing:
        iid = existing["id"]
        if name and name != existing["name"]:
            c.execute("UPDATE items SET name=?, identity_state='confirmed', "
                      "identity_source='operator', confirmed_at=? WHERE id=?",
                      (name, now(), iid))
        elif name:
            # The operator typed the name it already has: that IS a confirmation. With the
            # box empty nobody confirmed anything, so identity is left exactly as it was.
            c.execute("UPDATE items SET identity_state='confirmed', "
                      "identity_source='operator', confirmed_at=? WHERE id=?", (now(), iid))
    else:
        iid = hashlib.sha1(f"item|{code or name}".encode()).hexdigest()[:26]
        # `confirmed` means A HUMAN LOOKED AT THE OBJECT AND SAID WHAT IT IS. That is only
        # true when the operator typed the name. A name recovered from purchase history is
        # PROBABLE, and a placeholder built from a barcode is UNKNOWN. Stamping all three
        # as confirmed at 1.0 is the system asserting a fact nobody established -- and it
        # would hide exactly the parts most in need of a second look.
        state, conf, src = {
            "operator": ("confirmed", 1.0, "operator"),
            "history":  ("probable", 0.6, "import"),
            "unknown":  ("unknown", None, "operator"),
        }[named_from]
        c.execute("""INSERT OR IGNORE INTO items
                     (id, ck_qr, name, identity_state, identity_confidence,
                      identity_source, confirmed_at)
                     VALUES (?,?,?,?,?,?,?)""",
                  (iid, "CK-" + iid[:10].upper(), name,
                   state, conf, src, now() if state == "confirmed" else None))
        if code and not c.execute("SELECT 1 FROM aliases WHERE kind=? AND value=?",
                                  (kind, code)).fetchone():
            # explicit, not OR IGNORE — a bad alias kind must raise, not vanish
            c.execute("INSERT INTO aliases (item_id, kind, value) VALUES (?,?,?)",
                      (iid, kind, code))

    # COMBINE: a new barcode scanned for a part already in the system (the operator picked
    # the existing part from the name search). Keep the scanned code as an alias of that
    # part, so the next scan of it resolves straight here instead of reading "new".
    alias = (body.get("alias") or "").strip()
    alias_note = None
    if alias and existing:
        akind = body.get("alias_kind") or "upc"
        if akind not in ("upc", "datamatrix_mpn"):
            akind = "upc"
        owner = c.execute("SELECT id FROM items WHERE ck_qr=? OR mpn=? OR id IN "
                          "(SELECT item_id FROM aliases WHERE value=?)",
                          (alias, alias, alias)).fetchone()
        if owner and owner["id"] != iid:
            alias_note = f"barcode {alias} belongs to another part -- not moved"
        elif owner:
            alias_note = None   # already this part's code: nothing to say
        else:
            c.execute("INSERT INTO aliases (item_id, kind, value) VALUES (?,?,?)",
                      (iid, akind, alias))
            alias_note = f"barcode {alias} now finds this part"

    # Identifiers from the naming step (part number, maker, category, search keywords),
    # written only into fields the part does not have yet. This is what lets the part be
    # FOUND later -- by the operator or another session asking "do we have one?".
    for f, v in _ident_updates(c, iid, body.get("ident")).items():
        c.execute("UPDATE items SET %s=? WHERE id=?" % ("description" if f == "keywords" else f),
                  (v, iid))

    # qty_delta is what CHANGED. The add path used to log the new total as the delta, so
    # "3 more into a drawer of 10" read as 13 arriving in every history view.
    delta, detail = qty, code or None
    if binid:
        r = prior or c.execute("SELECT id, qty FROM stock WHERE item_id=? AND bin_id=?",
                               (iid, binid)).fetchone()
        if r:
            if mode == "add":
                qty = (r["qty"] or 0) + qty
            else:
                delta = qty - (r["qty"] or 0)
                detail = f"{code} recount" if code else "recount"
            c.execute("UPDATE stock SET qty=?, count_method='exact', last_counted_at=? "
                      "WHERE id=?", (qty, now(), r["id"]))
        else:
            # A part waiting in the queue keeps its stock on a row with NO drawer. Stowing it
            # MOVES that row into the drawer with the counted quantity -- inserting a second
            # row would count it twice, once "unbinned" and once in the drawer.
            waiting = c.execute("SELECT id, qty FROM stock WHERE item_id=? AND bin_id IS NULL",
                                (iid,)).fetchone() if existing else None
            if waiting:
                delta = qty - (waiting["qty"] or 0)
                detail = (f"{code} " if code else "") + "from the queue"
                c.execute("UPDATE stock SET bin_id=?, qty=?, count_method='exact', "
                          "last_counted_at=? WHERE id=?", (binid, qty, now(), waiting["id"]))
            else:
                c.execute("""INSERT INTO stock (item_id, bin_id, qty, uom, count_method,
                                                last_counted_at)
                             VALUES (?,?,?,?, 'exact', ?)""",
                          (iid, binid, qty, body.get("uom") or "each", now()))
        # In a drawer now, so no longer "kept outside a drawer".
        c.execute("UPDATE items SET no_bin_ack=0 WHERE id=?", (iid,))
    c.execute("""INSERT INTO events (ts, kind, item_id, bin_id, qty_delta, actor, detail)
                 VALUES (?, 'check_in', ?, ?, ?, ?, ?)""",
              (now(), iid, binid or None, delta, actor_of(body), detail))
    c.commit()
    row = c.execute("SELECT ck_qr, name FROM items WHERE id=?", (iid,)).fetchone()
    return {"ok": True, "item_id": iid, "ck_qr": row["ck_qr"], "name": row["name"],
            "bin": binid, "qty": qty, "delta": delta, "mode": mode or None,
            "new": existing is None,
            "drawer_labelled": drawer_labelled,
            "alias_note": alias_note,
            "named_from": named_from,
            "needs_naming": named_from == "unknown"}


def api_recent(_):
    c = con()
    rows = c.execute("""SELECT e.ts, e.qty_delta, e.bin_id, i.name, i.ck_qr
                        FROM events e JOIN items i ON i.id=e.item_id
                        WHERE e.kind='check_in' AND e.actor='operator'
                        ORDER BY e.id DESC LIMIT 25""").fetchall()
    return {"count": len(rows), "events": [dict(r) for r in rows]}


def api_stats(_):
    c = con()
    q = lambda s: c.execute(s).fetchone()[0]
    return {
        "items": q("SELECT COUNT(*) FROM items"),
        "confirmed": q("SELECT COUNT(*) FROM items WHERE identity_state='confirmed'"),
        "stowed": q("SELECT COUNT(*) FROM stock WHERE bin_id IS NOT NULL"),
        "drawers_used": q("""SELECT COUNT(DISTINCT CASE WHEN b.size_class='compartment'
                                    THEN b.parent_bin_id ELSE s.bin_id END)
                               FROM stock s LEFT JOIN bins b ON b.id = s.bin_id
                               WHERE s.bin_id IS NOT NULL"""),
        "drawers_total": q("SELECT COUNT(*) FROM bins WHERE parent_bin_id IS NOT NULL "
                           "AND COALESCE(size_class,'')<>'compartment'"),
    }


def api_search(q):
    """Free-text fallback for when a barcode won't scan or isn't in the DB.

    A distributor label almost always prints a human description above the barcode. If the
    code is unreadable or unknown, that text is the next best identifier — so the scanner
    falls through to it rather than dead-ending on a failed decode.
    """
    term = (q.get("q") or [""])[0].strip()
    if len(term) < 2:
        return {"q": term, "count": 0, "results": []}
    c = con()
    like = f"%{term}%"
    rows = c.execute(
        """SELECT i.id, i.name, i.mpn, i.ck_qr, i.identity_state,
                  (SELECT GROUP_CONCAT(s.bin_id || ' x' || CAST(s.qty AS INT), ', ')
                     FROM stock s WHERE s.item_id = i.id) AS where_
           FROM items i
           WHERE i.name LIKE ? OR i.mpn LIKE ? OR i.description_raw LIKE ?
              OR i.id IN (SELECT item_id FROM aliases WHERE value LIKE ?)
           ORDER BY (i.identity_state='confirmed') DESC, LENGTH(i.name) LIMIT 8""",
        (like, like, like, like)).fetchall()
    return {"q": term, "count": len(rows), "results": [dict(r) for r in rows]}


PHOTOS = HERE / "photos"


def api_photo(body):
    """Capture now, identify later.

    The photo is saved and queued regardless of whether any vision model is reachable.
    That is the point: clearing the bench must never wait on a credential, and a photo of
    a part you had in your hand is evidence worth keeping even if nothing has looked at it
    yet. Identification is a separate, resumable pass.
    """
    import base64
    # rebind an already-saved photo to an item once the operator names and stows it
    if body.get("photo_id") and not body.get("image_b64"):
        c = con()
        pid, item_id = body["photo_id"], (body.get("item_id") or "").strip() or None
        if not c.execute("SELECT 1 FROM photos WHERE id=?", (pid,)).fetchone():
            return {"ok": False, "error": "no such photo"}
        c.execute("UPDATE photos SET item_id=? WHERE id=?", (item_id, pid))
        row = c.execute("SELECT path FROM photos WHERE id=?", (pid,)).fetchone()
        if item_id:
            c.execute("UPDATE items SET image_path=? WHERE id=? AND image_path IS NULL",
                      (row["path"], item_id))
        c.commit()
        if item_id:
            _auto_name_bg(item_id)      # names it only if it is still a placeholder
        return {"ok": True, "photo_id": pid, "item_id": item_id, "bound": True}

    raw = body.get("image_b64") or ""
    if "," in raw[:64]:                       # strip a data: URL prefix if present
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"bad image data: {e}"}
    if len(blob) < 500:
        return {"ok": False, "error": "image too small to be real"}

    PHOTOS.mkdir(exist_ok=True)
    pid = hashlib.sha1(blob).hexdigest()[:20]
    path = PHOTOS / f"{pid}.jpg"
    if not path.exists():
        path.write_bytes(blob)

    c = con()
    item_id = (body.get("item_id") or "").strip() or None
    if item_id and not c.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
        item_id = None
    c.execute("""INSERT OR IGNORE INTO photos (id, item_id, path, bytes, captured_at)
                 VALUES (?,?,?,?,?)""", (pid, item_id, str(path), len(blob), now()))
    if item_id:
        c.execute("UPDATE photos SET item_id=? WHERE id=?", (item_id, pid))
        c.execute("UPDATE items SET image_path=? WHERE id=? AND image_path IS NULL",
                  (str(path), item_id))
    c.execute("""INSERT INTO events (ts, kind, item_id, actor, detail)
                 VALUES (?, 'photo', ?, ?, ?)""", (now(), item_id, actor_of(body), pid))
    c.commit()
    if item_id:
        _auto_name_bg(item_id)          # names it only if it is still a placeholder
    pending = c.execute("SELECT COUNT(*) FROM photos WHERE identify_state='pending'").fetchone()[0]
    return {"ok": True, "photo_id": pid, "bytes": len(blob), "url": f"/photos/{pid}.jpg",
            "item_id": item_id, "queued_for_id": pending}


def api_photos(q):
    state = (q.get("state") or ["pending"])[0]
    c = con()
    rows = c.execute(
        """SELECT p.id, p.item_id, p.captured_at, p.identify_state, p.candidate,
                  p.confidence, p.reasoning, i.name
           FROM photos p LEFT JOIN items i ON i.id = p.item_id
           WHERE (? = 'all' OR p.identify_state = ?)
           ORDER BY p.captured_at DESC LIMIT 50""", (state, state)).fetchall()
    return {"state": state, "count": len(rows),
            "photos": [{**dict(r), "url": f"/photos/{r['id']}.jpg"} for r in rows]}


# Where a part came from, reconstructed from whatever identifier survived. This is the
# whole reason to capture the bag's barcode BEFORE binning it: the bag is the last physical
# link between a pile of screws in a drawer and the page you bought them on. Scan it once
# and the drawer label carries that link forever, so the bag becomes disposable.
REORDER = {
    "amazon_asin": "https://www.amazon.com/dp/{v}",
    "lcsc_pn":     "https://www.lcsc.com/search?q={v}",
    "mouser_pn":   "https://www.mouser.com/c/?q={v}",
    "dk_pn":       "https://www.digikey.com/en/products/result?keywords={v}",
    "mcmaster_pn": "https://www.mcmaster.com/{v}/",
    "upc":         "https://www.amazon.com/s?k={v}",
    "ean":         "https://www.amazon.com/s?k={v}",
}
SEARCH_BY_MPN = {
    "mouser":  "https://www.mouser.com/c/?q={v}",
    "digikey": "https://www.digikey.com/en/products/result?keywords={v}",
    "lcsc":    "https://www.lcsc.com/search?q={v}",
}


# A pool line has no item and therefore no aliases, so _reorder_for cannot serve it.
# The operator asked to "see what the part cost, when it was purchased, and have a link to
# the original item". A stored vendor code gives an EXACT link; without one the best honest
# answer is a search on the vendor it came from, and the two are labelled differently so a
# search is never mistaken for the actual listing.
POOL_URL = {
    "asin":     "https://www.amazon.com/dp/{v}",
    "upc":      "https://www.amazon.com/s?k={v}",
    "ean":      "https://www.amazon.com/s?k={v}",
    "lcsc":     "https://www.lcsc.com/search?q={v}",
    "lcsc_pn":  "https://www.lcsc.com/search?q={v}",
    "mouser":   "https://www.mouser.com/c/?q={v}",
    "mouser_pn":"https://www.mouser.com/c/?q={v}",
    "dk":       "https://www.digikey.com/en/products/result?keywords={v}",
    "dk_pn":    "https://www.digikey.com/en/products/result?keywords={v}",
    "mcmaster_pn": "https://www.mcmaster.com/{v}/",
}
VENDOR_SEARCH = {
    "amazon":  "https://www.amazon.com/s?k={v}",
    "mouser":  "https://www.mouser.com/c/?q={v}",
    "digikey": "https://www.digikey.com/en/products/result?keywords={v}",
    "lcsc":    "https://www.lcsc.com/search?q={v}",
}


def _pool_link(code, code_kind, source, text):
    """(url, exact) for one pool line. exact=False means this is a SEARCH, not the listing."""
    if code and code_kind and code_kind.lower() in POOL_URL:
        return POOL_URL[code_kind.lower()].format(v=quote(str(code))), True
    tpl = VENDOR_SEARCH.get((source or "").lower())
    if tpl and text:
        return tpl.format(v=quote(text[:120])), False
    return None, False


def _reorder_for(c, item_id, mpn):
    """Best available buy-again link, plus what we last paid and where."""
    out = []
    for a in c.execute("SELECT kind, value FROM aliases WHERE item_id=?", (item_id,)):
        if a["kind"] in REORDER:
            out.append({"label": a["kind"].replace("_pn", "").replace("amazon_asin", "amazon"),
                        "url": REORDER[a["kind"]].format(v=a["value"]), "value": a["value"]})
    if mpn and not out:
        for vendor, tpl in SEARCH_BY_MPN.items():
            out.append({"label": vendor, "url": tpl.format(v=mpn), "value": mpn})
    last = c.execute(
        """SELECT o.source, o.order_date, o.order_no, o.checked_out,
                  l.unit_cost, l.qty, l.pack_qty
           FROM order_lines l JOIN orders o ON o.id = l.order_id
           WHERE l.item_id = ? ORDER BY o.order_date DESC LIMIT 1""", (item_id,)).fetchone()
    return out, (dict(last) if last else None)


# ── dividers: one drawer, several compartments ───────────────────────────────────────
# Some drawers and bins take dividers. A divided drawer keeps its own id and tag (C8-32)
# and gains compartments as child locations: C8-32-F / C8-32-B (front, back), C8-32-L /
# C8-32-R (left, right), or C8-32-1..N (sections, counted from the front or the left).
# A compartment is a full location -- stow into it, move to it, print its own tag -- but
# it is never a drawer of its own: maps, counts and capacity roll it up into its drawer.
COMPARTMENT = "compartment"
SPLITS = {"front-back": [("F", "front"), ("B", "back")],
          "left-right": [("L", "left"), ("R", "right")]}


def _split_codes(split):
    if split in SPLITS:
        return SPLITS[split]
    try:
        n = int(split)
    except (TypeError, ValueError):
        raise ValueError("split must be front-back, left-right, or a number of sections")
    if not 2 <= n <= 12:
        raise ValueError("a drawer can have 2 to 12 sections")
    return [(str(i), f"section {i}") for i in range(1, n + 1)]


def _compartments(c, drawer):
    """[{id, code, name}] in their physical order (front to back, left to right)."""
    out = []
    for r in c.execute("SELECT id, label FROM bins WHERE parent_bin_id=? AND size_class=? "
                       "ORDER BY grid_col, id", (drawer, COMPARTMENT)):
        code = r["id"][len(drawer) + 1:]
        name = (r["label"] or "")[len(drawer):].strip() or code
        out.append({"id": r["id"], "code": code, "name": name})
    return out


def _split_kind(parts):
    codes = {p["code"] for p in parts}
    return ("front-back" if codes <= {"F", "B"} else "left-right" if codes <= {"L", "R"}
            else "sections")


def _move_stock(c, row, to_bin):
    """Move one stock row to another location, merging with a row already there."""
    tgt = c.execute("SELECT id, qty FROM stock WHERE item_id=? AND bin_id=?",
                    (row["item_id"], to_bin)).fetchone()
    if tgt:
        c.execute("UPDATE stock SET qty=? WHERE id=?",
                  ((tgt["qty"] or 0) + (row["qty"] or 0), tgt["id"]))
        c.execute("DELETE FROM stock WHERE id=?", (row["id"],))
    else:
        c.execute("UPDATE stock SET bin_id=? WHERE id=?", (to_bin, row["id"]))


def api_divide(body):
    """Put dividers in a drawer, or take them out.

    split: "front-back", "left-right", a number of sections (2-12), or "none" to remove
    them. move_to: when dividing a drawer that already holds parts, the compartment code
    they are in (F, B, L, R, 1...); left out, they stay filed under the whole drawer and
    the drawer sheet offers to move each one. Removing dividers moves everything in the
    compartments back into the whole drawer -- nothing is lost or left orphaned.
    """
    ref = (body.get("drawer") or "").strip().upper()
    if ref.startswith("CKB:"):
        ref = ref[4:]
    split = str(body.get("split") or "").strip().lower()
    c = con()
    b = c.execute("SELECT id, parent_bin_id, size_class FROM bins WHERE id=?",
                  (ref,)).fetchone()
    if not b:
        return {"ok": False, "error": f"no such location {ref!r}"}
    if b["size_class"] == COMPARTMENT:
        return {"ok": False, "error": f"{ref} is already a compartment; divide its drawer"}
    if c.execute("SELECT 1 FROM bins WHERE parent_bin_id=? AND COALESCE(size_class,'')<>?",
                 (ref, COMPARTMENT)).fetchone():
        return {"ok": False, "error": f"{ref} is a cabinet or shelf, not a drawer"}
    parts = _compartments(c, ref)
    if split == "none":
        moved = 0
        for p in parts:
            for r in c.execute("SELECT id, item_id, qty FROM stock WHERE bin_id=?",
                               (p["id"],)).fetchall():
                _move_stock(c, r, ref)
                moved += 1
            # History stays: what happened in the compartment is re-filed under the
            # drawer, saying which part it was (the database will not orphan it anyway).
            c.execute("UPDATE events SET bin_id=?, detail=TRIM(COALESCE(detail,'') || ' (was in ' "
                      "|| ? || ')') WHERE bin_id=?", (ref, p["id"], p["id"]))
            c.execute("DELETE FROM bins WHERE id=?", (p["id"],))
        if parts:
            c.execute("INSERT INTO events (ts, kind, bin_id, actor, detail) VALUES (?,?,?,?,?)",
                      (now(), "edit", ref, actor_of(body),
                       f"dividers removed ({len(parts)} compartments, {moved} parts back "
                       "into the whole drawer)"))
        c.commit()
        return {"ok": True, "drawer": ref, "compartments": [], "moved": moved}
    if parts:
        return {"ok": False, "error": f"{ref} already has dividers "
                f"({', '.join(p['name'] for p in parts)}); remove them first"}
    try:
        codes = _split_codes(split)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    into = (body.get("move_to") or "").strip().upper()
    if into and into not in [k for k, _ in codes]:
        return {"ok": False, "error": f"no compartment {into!r} in that split"}
    for i, (code, name) in enumerate(codes):
        c.execute("INSERT INTO bins (id, label, size_class, parent_bin_id, grid_col) "
                  "VALUES (?,?,?,?,?)", (f"{ref}-{code}", f"{ref} {name}", COMPARTMENT, ref, i))
    moved = 0
    if into:
        for r in c.execute("SELECT id, item_id, qty FROM stock WHERE bin_id=?",
                           (ref,)).fetchall():
            _move_stock(c, r, f"{ref}-{into}")
            moved += 1
    c.execute("INSERT INTO events (ts, kind, bin_id, actor, detail) VALUES (?,?,?,?,?)",
              (now(), "edit", ref, actor_of(body),
               f"dividers added: {', '.join(n for _, n in codes)}"))
    c.commit()
    return {"ok": True, "drawer": ref, "compartments": _compartments(c, ref), "moved": moved}


def api_move(body):
    """Move a part from one location to another (drawer, compartment, tote...)."""
    import tools as T
    item = (body.get("item_id") or "").strip()
    to = (body.get("to") or "").strip().upper()
    frm = (body.get("from") or "").strip().upper() or None
    if not item or not to:
        return {"ok": False, "error": "need item_id and to"}
    return T.inv__move(item, to, from_bin=frm, actor=actor_of(body))


def api_drawer(q):
    """Scan a drawer label -> what is in it, and how to buy it again."""
    ref = (q.get("id") or [""])[0].strip()
    if ref.upper().startswith("CKB:"):
        ref = ref[4:]
    c = con()
    b = c.execute("SELECT * FROM bins WHERE id=? OR label=?", (ref, ref)).fetchone()
    if not b:
        return {"drawer": ref, "found": False}
    # A divided drawer lists everything in it, each part saying which compartment.
    parts = _compartments(c, b["id"])
    items = []
    for where in [{"id": b["id"], "name": None}] + parts:
        rows = c.execute(
            """SELECT i.id, i.name, i.mpn, i.ck_qr, i.identity_state, s.qty, s.uom,
                      s.count_method, s.last_counted_at
               FROM stock s JOIN items i ON i.id = s.item_id
               WHERE s.bin_id = ? ORDER BY i.name""", (where["id"],)).fetchall()
        for r in rows:
            links, last = _reorder_for(c, r["id"], r["mpn"])
            items.append({**dict(r), "reorder": links, "last_order": last,
                          "bin": where["id"], "compartment": where["name"]})
    kids = c.execute("SELECT COUNT(*) n FROM bins WHERE parent_bin_id=? "
                     "AND COALESCE(size_class,'')<>?", (b["id"], COMPARTMENT)).fetchone()["n"]
    extra = {}
    if parts:
        extra = {"compartments": [dict(p, count=sum(1 for i in items if i["bin"] == p["id"]))
                                  for p in parts], "split": _split_kind(parts)}
    if b["size_class"] == COMPARTMENT:
        extra["compartment_of"] = b["parent_bin_id"]
    return {**extra, "drawer": b["id"], "label": b["label"], "found": True,
            "size_class": b["size_class"], "location": b["location"],
            "hint": b["contents_hint"], "count": len(items), "items": items,
            "project": _bin_projects(c).get(b["id"]),
            # So a scanned CABINET tag opens the wall instead of an empty drawer sheet.
            # The client must not infer this from the id: "C1" and "S1-A" are both
            # containers and only one of them looks like it.
            "is_container": kids > 0, "drawers": kids,
            # Where it physically is, when its cabinet is pinned on a map of the space.
            "where": _where(c, b["id"])}


def api_locations(q):
    """The whole location tree, plus what each node holds.

    Addressing rules, so this stays navigable as it grows:
      * PREFIX BY KIND    C=cabinet drawer, S=shelf, B=box, R=rack, F=floor/bulk
      * TWO LEVELS DEEP   C3-27, S1-A. Three only when a box lives on a shelf: S1-A-3.
      * ADDRESS = CONTAINER, NEVER POSITION. Move a cabinet across the room and every
        label on it stays correct. Encode where a thing IS relative to its container,
        not where the container happens to stand.
      * EVERY CONTAINER IS ITSELF ADDRESSABLE. You cannot find C3-27 until you can find
        C3, so the cabinet gets a label too.
    """
    c = con()
    rows = c.execute(
        """SELECT b.id, b.label, b.size_class, b.location, b.parent_bin_id, b.contents_hint,
                  (SELECT COUNT(*) FROM stock s WHERE s.bin_id = b.id)      AS items,
                  (SELECT COUNT(*) FROM bins k WHERE k.parent_bin_id = b.id) AS children
           FROM bins b ORDER BY b.id""").fetchall()
    by_parent = {}
    for r in rows:
        by_parent.setdefault(r["parent_bin_id"], []).append(dict(r))
    def kids(pid):
        out = []
        for n in by_parent.get(pid, []):
            n["contains"] = kids(n["id"]) if n["children"] else []
            out.append(n)
        return out
    tree = kids(None)
    used = sum(1 for r in rows if r["items"])
    return {"containers": len(tree), "locations": len(rows),
            "occupied": used, "empty": len(rows) - used, "tree": tree}


def api_add_bin(body):
    """Create a location. Not everything is a drawer — a shelf, a bay, a bin on the floor,
    a box under the bench. Same addressing, same QR, same reorder chain; only the size
    class differs. A location you cannot name is a location things get lost in.
    """
    bid = (body.get("id") or "").strip().upper()
    if not bid or len(bid) > 24:
        return {"ok": False, "error": "give it a short id, e.g. S1-A"}
    c = con()
    if c.execute("SELECT 1 FROM bins WHERE id=?", (bid,)).fetchone():
        return {"ok": False, "error": f"{bid} already exists"}
    parent = (body.get("parent") or "").strip().upper() or None
    if parent and not c.execute("SELECT 1 FROM bins WHERE id=?", (parent,)).fetchone():
        return {"ok": False, "error": f"no parent {parent}"}
    c.execute("""INSERT INTO bins (id, label, size_class, location, parent_bin_id,
                                   contents_hint)
                 VALUES (?,?,?,?,?,?)""",
              (bid, body.get("label") or bid, body.get("size_class") or "shelf",
               body.get("location"), parent, body.get("hint")))
    c.commit()
    return {"ok": True, "id": bid, "size_class": body.get("size_class") or "shelf"}


def api_models(_):
    """The cabinet designs in this install's library, for the 'add a cabinet' picker."""
    c = con()
    out = []
    for d in _designs(c):
        cnt = _layout_counts(d["layout"])
        out.append({"model": d["id"], "name": d["name"], "small": cnt.get("small", 0),
                    "large": cnt.get("large", 0), "drawers": cnt["drawers"],
                    "kind": d["kind"]})
    return {"models": out}


# ── a new cabinet from a photo or a product link ─────────────────────────────────────
# The layout is written as short text the person can read and correct, one line per row
# of drawers, top to bottom:
#     6 small
#     1 large, 4 small, 1 large
#     3 large @1.7          <- "@1.7": this row is 1.7 small-drawer heights tall
#     large = 2 wide        <- optional: a large drawer is two small ones wide
# The AI proposes it; a person confirms it. Nothing is created from the AI's answer alone.

def layout_from_text(text):
    """-> (layout dict, counts) or raises ValueError naming the line that is wrong."""
    rows, span = [], 2
    for ln, raw in enumerate((text or "").splitlines(), 1):
        line = raw.split("#", 1)[0].strip().lower()
        if not line:
            continue
        m = re.match(r"^large\s*=\s*(\d)\s*(wide)?$", line)
        if m:
            span = int(m.group(1))
            if not 1 <= span <= 4:
                raise ValueError(f"line {ln}: large drawers can be 1 to 4 wide")
            continue
        units = 1.0
        if "@" in line:
            line, _, h = line.partition("@")
            try:
                units = float(h)
            except ValueError:
                raise ValueError(f"line {ln}: after @ goes a row height like 1.7")
            if not 0.3 <= units <= 5:
                raise ValueError(f"line {ln}: row height {units} is out of range")
        runs = []
        for part in line.split(","):
            m = re.match(r"^\s*(\d{1,2})\s*(small|large|s|l)\s*$", part)
            if not m:
                raise ValueError(f"line {ln}: write it like '6 small' or '1 large, 4 small'")
            n, kind = int(m.group(1)), ("small" if m.group(2)[0] == "s" else "large")
            if n:
                runs.append((kind, n))
        if runs:
            rows.append({"units": units, "runs": runs})
    if not rows:
        raise ValueError("no rows of drawers")
    if len(rows) > 40:
        raise ValueError("more than 40 rows")
    small = sum(n for r in rows for k, n in r["runs"] if k == "small")
    large = sum(n for r in rows for k, n in r["runs"] if k == "large")
    if not 1 <= small + large <= 200:
        raise ValueError("a cabinet needs 1 to 200 drawers")
    widths = [sum(n * (span if k == "large" else 1) for k, n in r["runs"]) for r in rows]
    layout = {"cols": max(widths), "large_span": span, "rows": rows,
              "sides": any(w < max(widths) for w in widths)}
    return layout, {"small": small, "large": large, "drawers": small + large}


def layout_to_text(layout):
    lines = []
    for r in layout["rows"]:
        runs = ", ".join(f"{n} {k}" for k, n in r["runs"])
        u = r.get("units", 1)
        lines.append(runs + (f" @{u:g}" if abs(float(u) - 1) > 1e-9 else ""))
    if any(k == "large" for r in layout["rows"] for k, _ in r["runs"]):
        lines.append(f"large = {layout.get('large_span', 2)} wide")
    return "\n".join(lines)


def _private_host(host):
    """True when a URL's host resolves to this machine or the local network. The server
    fetches product links for you; it must not become a way to probe your own network."""
    import ipaddress
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    for info in infos:
        a = ipaddress.ip_address(info[4][0].split("%")[0])
        if a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast:
            return True
    return False


def _fetch(url, limit=3_000_000, timeout=12):
    from urllib.parse import urlparse as _up
    u = _up(url)
    if u.scheme not in ("http", "https") or not u.hostname or _private_host(u.hostname):
        raise ValueError("only public http(s) links")
    r = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; ck-inventory)",
        "Accept-Language": "en-US,en;q=0.8"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        if _private_host(_up(resp.geturl()).hostname or ""):
            raise ValueError("the link redirected to a private address")
        return resp.read(limit), resp.headers.get_content_type()


def _page_evidence(url):
    """Product page -> (text, [image b64]). Title, description, bullet points, main image."""
    import base64, html as _html
    raw, ctype = _fetch(url)
    if ctype.startswith("image/"):
        return "", [base64.b64encode(raw).decode()]
    page = raw.decode("utf-8", "replace")
    metas = dict((m.group(1).lower(), _html.unescape(m.group(2))) for m in re.finditer(
        r'<meta[^>]+(?:property|name)="(og:title|og:description|description|og:image|twitter:image)"'
        r'[^>]+content="([^"]*)"', page, re.I))
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    bullets = re.findall(r"<li[^>]*>\s*<span[^>]*>(.*?)</span>", page, re.I | re.S)[:30]
    text = "\n".join(x for x in [
        metas.get("og:title") or (title and _html.unescape(title.group(1).strip())) or "",
        metas.get("og:description") or metas.get("description") or "",
        *[re.sub(r"<[^>]+>", " ", _html.unescape(b)).strip() for b in bullets]] if x)
    imgs = []
    cands = [metas.get("og:image"), metas.get("twitter:image")]
    m = re.search(r'data-old-hires="([^"]+)"', page) or re.search(r'"hiRes":"([^"]+)"', page)
    if m:
        cands.insert(0, m.group(1))
    for c in cands:
        if c and len(imgs) < 2 and c.startswith("http"):
            try:
                b, t = _fetch(c, limit=8_000_000)
                if t.startswith("image/"):
                    imgs.append(base64.b64encode(b).decode())
            except Exception:
                pass
    return re.sub(r"\s+\n", "\n", text)[:6000], imgs


def api_cabinet_layout(body):
    """Ask the AI how a cabinet's drawers are laid out, from a photo and/or a product link.

    Returns a PROPOSAL as editable text. A product page that will not let a server read it
    (Amazon often refuses) is reported as exactly that, with the way round it: a photo or a
    screenshot of the product picture works just as well.
    """
    images = [im for im in (body.get("images_b64") or []) if im][:3]
    url = (body.get("url") or "").strip()
    page_text = ""
    if url:
        try:
            page_text, page_imgs = _page_evidence(url)
            images += page_imgs
        except Exception as e:
            if not images:
                return {"ok": False, "error": "that site would not let the app read the page "
                        f"({type(e).__name__}). Take a photo or a screenshot of the product "
                        "picture and use that instead."}
    if not images and not page_text:
        return {"ok": False, "error": "add a photo of the cabinet, or a product link"}
    out, err = _ai_call("layout", {"images_b64": images, "page_text": page_text}, timeout=120)
    if out is None:
        if "no rows" in (err or ""):
            err = ("the AI could not see any drawers or bins there. Take a photo of the "
                   "front of it, with the drawers in, and try that.")
        return {"ok": False, "error": err}
    # Normalise the model's rows into the editable text, then parse it back: the same
    # validation a person's edit goes through, so a nonsense answer is refused here.
    try:
        span = int(out.get("large_span") or 2)
    except (TypeError, ValueError):
        span = 2
    rows = []
    for r in out.get("rows") or []:
        runs = []
        for run in (r.get("runs") or []) if isinstance(r, dict) else []:
            try:
                k, n = str(run[0]).lower(), int(run[1])
            except (TypeError, ValueError, IndexError):
                continue
            if k in ("small", "large") and n > 0:
                runs.append((k, n))
        if runs:
            try:
                h = float(r.get("height") or 1)
            except (TypeError, ValueError):
                h = 1.0
            rows.append({"units": min(max(h, 0.3), 5), "runs": runs})
    text = layout_to_text({"rows": rows, "large_span": min(max(span, 1), 4)}) if rows else ""
    try:
        layout, counts = layout_from_text(text)
    except ValueError as e:
        return {"ok": False, "error": "the AI's answer did not make a usable layout: " + str(e)}
    warn = None
    if out.get("stated_total") and out["stated_total"] != counts["drawers"]:
        warn = (f"the product says {out['stated_total']} drawers but the layout has "
                f"{counts['drawers']} — check the rows")
    return {"ok": True, "name": out.get("name") or "", "layout_text": text, **counts,
            "blocks": rows_to_blocks(layout),
            "confidence": out.get("confidence"), "notes": out.get("notes"), "warning": warn,
            "read_page": bool(page_text)}


def api_add_cabinet(body):
    """Add a whole cabinet and all its drawers in one go.

    Four ways to say what it is: a design from your library (`model`), a layout drawn in
    the designer (`layout`), rows written as text (usually proposed by the AI from a photo
    or product link, then checked by a person), or a plain count of identical drawers.
    Drawers are numbered <cabinet>-01, -02, ...: for rows smalls first, then larges (the
    order the map draws them in); for a drawn layout top row first, left to right.
    `save_design`: also keep the layout in your library under this name, so the next
    cabinet like it is one tap. dry_run: check it and report the counts, create nothing.
    """
    _ensure_bin_project_schema()
    cab = (body.get("id") or "").strip().upper()
    if not re.match(r"^[A-Z0-9][A-Z0-9_]{0,11}$", cab):
        return {"ok": False, "error": "give the cabinet a short id like C1 (letters and digits)"}
    model = (body.get("model") or "").strip() or None
    layout_text = (body.get("layout_text") or "").strip()
    drawn = body.get("layout")
    save_as = (body.get("save_design") or "").strip()
    layout_json, blocks = None, None
    c = con()
    if c.execute("SELECT 1 FROM bins WHERE id=? OR id LIKE ?", (cab, cab + "-%")).fetchone():
        return {"ok": False, "error": f"{cab} is already in use"}
    note = " ".join(str(body.get("source_note") or "").split())[:140]
    if body.get("single"):
        # ONE container with no drawers inside it: a tote, a box, a loose bin. Parts are
        # stowed straight into it and it gets one tag. These were only ever made by hand
        # in the database, so the app could hold a tote but never create one.
        kind = (body.get("kind") or "bin").strip().lower()
        if kind not in SINGLE_KINDS:
            return {"ok": False, "error": "a single container is a tote, a box or a bin"}
        label = (body.get("label") or "").strip() or SINGLE_KINDS[kind]
        if body.get("dry_run"):
            return {"ok": True, "dry_run": True, "id": cab, "label": label, "drawers": 0,
                    "single": True, "kind": kind}
        c.execute("INSERT INTO bins (id, label, size_class, location, parent_bin_id) "
                  "VALUES (?,?,?,?,NULL)",
                  (cab, label[:60], kind, (body.get("location") or "").strip() or None))
        c.execute("INSERT INTO events (ts, kind, bin_id, actor, detail) VALUES (?,?,?,?,?)",
                  (now(), "edit", cab, actor_of(body),
                   (f"{kind} added: {label}" + ("; " + note if note else ""))[:300]))
        c.commit()
        return {"ok": True, "id": cab, "label": label, "drawers": 0, "single": True,
                "kind": kind, "model": None, "saved_design": None}
    try:
        if model:
            d = _design(c, model)
            if not d:
                return {"ok": False, "error": f"no design {model!r} in your library"}
            label = (body.get("label") or "").strip() or d["name"]
            if d["kind"] == "blocks":
                lay, cnt = blocks_from_body(d["layout"])
                blocks = lay
            else:
                cnt = _layout_counts(d["layout"])
                small, large, prefix = cnt["small"], cnt["large"], d["prefix"]
            save_as = ""                      # it is already in the library
        elif drawn:
            lay, cnt = blocks_from_body(drawn)
            blocks = lay
            label = (body.get("label") or "").strip() or f"{cnt['drawers']}-drawer cabinet"
        elif layout_text:
            lay, cnt = layout_from_text(layout_text)
            small, large = cnt["small"], cnt["large"]
            layout_json = json.dumps(lay)
            prefix = "custom"
            label = (body.get("label") or "").strip() or f"{small + large}-drawer cabinet"
        else:
            try:
                small, large = int(body.get("drawers") or 0), 0
            except (TypeError, ValueError):
                small = 0
            if not 1 <= small <= 200:
                return {"ok": False, "error": "say how many drawers it has (1 to 200)"}
            prefix = "custom"
            save_as = ""
            label = (body.get("label") or "").strip() or f"{small}-drawer cabinet"
        if save_as and c.execute("SELECT 1 FROM cabinet_designs WHERE name=? COLLATE NOCASE",
                                 (save_as,)).fetchone():
            raise ValueError(f"your library already has a design called {save_as!r}")
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    n_total = len(blocks["blocks"]) if blocks else small + large
    if body.get("dry_run"):
        out = {"ok": True, "dry_run": True, "id": cab, "label": label, "drawers": n_total}
        if blocks:
            out["by_type"] = _layout_counts(blocks)["by_type"]
        else:
            out.update(small=small, large=large)
        return out
    if save_as:
        try:
            design_id = _save_design(c, save_as, blocks or json.loads(layout_json),
                                     "drawn in the designer" if blocks
                                     else "read from a photo or product page")
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        model = design_id
        if not blocks:
            layout_json = None                # the design holds it now
    n = 0
    if blocks:
        for b in blocks["blocks"]:
            n += 1
            b["id"] = f"{cab}-{n:02d}"
        # The cabinet keeps its own copy, with each block's drawer id, even when it was
        # built from a library design: the design is a shape, the cabinet is real drawers.
        layout_json = json.dumps(blocks)
    c.execute("INSERT INTO bins (id, label, size_class, location, parent_bin_id, model, "
              "layout_json) VALUES (?,?,?,?,NULL,?,?)",
              (cab, label[:60], "cabinet", (body.get("location") or "").strip() or None,
               model, layout_json))
    if blocks:
        for b in blocks["blocks"]:
            c.execute("INSERT INTO bins (id, label, size_class, parent_bin_id, "
                      "contents_hint) VALUES (?,?,?,?,NULL)",
                      (b["id"], b["id"], "block", cab))
    else:
        n = 0
        for kind, count in (("small", small), ("large", large)):
            for _ in range(count):
                n += 1
                c.execute("INSERT INTO bins (id, label, size_class, parent_bin_id) "
                          "VALUES (?,?,?,?)", (f"{cab}-{n:02d}", f"{cab}-{n:02d}",
                                               f"{prefix}-{kind}", cab))
    c.execute("INSERT INTO events (ts, kind, bin_id, actor, detail) VALUES (?,?,?,?,?)",
              (now(), "edit", cab, actor_of(body),
               (f"cabinet added: {label} ({n} drawers)" + ("; " + note if note else ""))[:300]))
    c.commit()
    return {"ok": True, "id": cab, "label": label, "drawers": n, "model": model,
            "saved_design": model if save_as else None}


SINGLE_KINDS = {"tote": "Tote", "box": "Box", "bin": "Bin"}

# Words that mark a purchase as something parts are KEPT IN. Whole words only, so "cabin"
# or "robin" do not match; the list is offered to a person who picks, never applied.
STORAGE_WORDS = {"organizer", "organizers", "organiser", "drawer", "drawers", "cabinet",
                 "cabinets", "storage", "tote", "totes", "bin", "bins", "shelf", "shelves",
                 "shelving", "rack", "container", "containers", "pegboard",
                 "gridfinity", "crate", "crates"}


def api_storage_purchases(q):
    """Purchases that look like storage, newest first: "is the cabinet you are adding one
    of these?" With `q`, every purchase is searched instead. `orders_loaded` is the number
    of bought lines on file at all, so the app can tell "nothing matched" from "no order
    history has been loaded". Read only."""
    text = (q.get("q") or [""])[0].strip().lower()
    c = con()
    rows = c.execute(
        """SELECT l.id, l.mpn_text, l.qty, l.code, l.code_kind,
                  o.order_date, o.order_no, o.source, o.vendor_raw
             FROM order_lines l JOIN orders o ON o.id = l.order_id
            WHERE o.checked_out = 1
              AND (l.line_state IS NULL OR l.line_state <> 'cancelled')
            ORDER BY COALESCE(o.order_date, '') DESC, l.id DESC""").fetchall()
    want = [w for w in re.split(r"[^a-z0-9]+", text) if w]
    out = []
    for r in rows:
        title = (r["mpn_text"] or "").lower()
        if want:
            hit = all(w in title for w in want)
        else:
            hit = bool(STORAGE_WORDS & set(re.split(r"[^a-z0-9]+", title)))
        if not hit:
            continue
        url, exact = _pool_link(r["code"], r["code_kind"], r["source"], r["mpn_text"])
        out.append({"line_id": r["id"], "description": r["mpn_text"],
                    "order_date": r["order_date"], "order_no": r["order_no"],
                    "qty": r["qty"], "vendor": r["vendor_raw"] or r["source"],
                    "url": url, "url_exact": bool(exact)})
    return {"ok": True, "query": text, "orders_loaded": len(rows), "count": len(out),
            "purchases": out[:30]}


CALIB = {}          # cabinet -> [{bin, row, col, pan, tilt}], in-memory until solved

# Pick-laser calibration needs the drawer grid of a class, and the centre-to-centre span
# between its extreme drawers in mm. Both come from the cabinet design's optional
# "laser" section: {"<size class>": {"grid": [rows, cols], "span_mm": [w, h]}}.


def api_calibrate(body):
    """Point-and-scan calibration. The QR supplies the address, so nothing is typed.

    Walk up to ANY drawer, scan its label, aim the laser at it, send the servo angles.
    Do that three times and the cabinet is solved; a fourth is checked against the
    solution rather than fed into it.

    The operator never states a grid position — `CKB:C3-27` already encodes which cell it
    is, and the cabinet model already knows the grid shape. Corners give the best
    conditioning, so the response asks for those first, but any three well-separated
    drawers work. That matters at a bench: the corner drawer may be the one behind a
    monitor.
    """
    import laser

    ref = (body.get("bin") or "").strip()
    if ref.upper().startswith("CKB:"):
        ref = ref[4:]
    if body.get("reset"):
        CALIB.pop(ref, None)
        return {"ok": True, "reset": ref}

    c = con()
    row = c.execute("""SELECT b.id, b.parent_bin_id, b.size_class, p.label AS cab_label
                       FROM bins b LEFT JOIN bins p ON p.id = b.parent_bin_id
                       WHERE b.id=?""", (ref,)).fetchone()
    if not row or not row["parent_bin_id"]:
        return {"ok": False, "error": f"{ref!r} is not a drawer in a cabinet"}
    cab = row["parent_bin_id"]

    grid, face_span = _laser_cfg(c, row["size_class"])
    if not grid:
        return {"ok": False, "error": f"no grid shape known for {row['size_class']}"}
    rows_n, cols_n = grid

    ids = [r[0] for r in c.execute(
        "SELECT id FROM bins WHERE parent_bin_id=? AND size_class=? ORDER BY id",
        (cab, row["size_class"]))]
    idx = ids.index(ref)
    r_i, c_i = divmod(idx, cols_n)

    try:
        pan, tilt = float(body["pan"]), float(body["tilt"])
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "need pan and tilt in degrees"}

    pts = CALIB.setdefault(cab, [])
    pts = [p for p in pts if p["bin"] != ref]
    pts.append({"bin": ref, "row": r_i, "col": c_i, "pan": pan, "tilt": tilt})
    CALIB[cab] = pts

    out = {"ok": True, "cabinet": cab, "bin": ref, "grid": [rows_n, cols_n],
           "cell": [r_i, c_i], "captured": len(pts)}
    if len(pts) < 3:
        out["next"] = ("scan and aim at a drawer far from the ones you have done — "
                       "opposite corner is ideal")
        return out

    # three points solve it; anything beyond is validation, never fitted
    a, b, cc = pts[0], pts[1], pts[2]
    span = lambda p, q: (abs(q["col"] - p["col"]) / cols_n, abs(q["row"] - p["row"]) / rows_n)
    W_mm, H_mm = face_span
    du, _ = span(a, b)
    _, dv = span(a, cc)
    if du < 0.2 or dv < 0.2:
        out["warning"] = ("your three points are nearly in a line — the solve will be "
                          "ill-conditioned. Use two corners on one edge plus one far off it.")
    pose = laser.solve_pose((a["pan"], a["tilt"]), (b["pan"], b["tilt"]),
                            (cc["pan"], cc["tilt"]),
                            max(du, 1e-3) * W_mm, max(dv, 1e-3) * H_mm)
    out["solved"] = {"distances_mm": pose["dist_mm"], "residual_mm": pose["residual_mm"]}

    if len(pts) >= 4:
        d = pts[3]
        pred = laser.aim(pose, d["row"], d["col"], rows_n, cols_n)
        import math as _m
        miss = _m.radians(_m.hypot(pred[0] - d["pan"], pred[1] - d["tilt"])) * max(pose["dist_mm"])
        out["check"] = {"bin": d["bin"], "predicted": pred,
                        "measured": [d["pan"], d["tilt"]], "miss_mm": round(miss, 1),
                        "verdict": "PASS" if miss < 30 else "FAIL — re-sight, do not store"}
        if miss < 30:
            out["stored"] = laser.store(cab, rows_n, cols_n, pose)
    else:
        out["next"] = "scan a fourth drawer to VALIDATE — nothing is stored until it passes"
    return out


# ── the cabinet library ──────────────────────────────────────────────────────────────
# How a cabinet's drawers are arranged is DATA, not code. Each install keeps its own
# library in its own database:
#   cabinet_designs  the cabinets you own, drawn once and reused for every copy you buy
#   block_types      drawer and bin sizes, which the designer drags onto a cabinet
# A fresh install starts with both empty: nobody else's workshop is built in. You add a
# design by drawing it (drag and drop), from a photo or product link, or by typing rows.
#
# Two layout shapes are understood:
#   rows    {"cols": 8, "large_span": 2, "sides": false,
#            "rows": [{"units": 1, "label": "optional", "runs": [["small", 8]]}, ...]}
#           what the photo/link reader and typed rows produce. `units` is the row height
#           in small-drawer heights; a large drawer is `large_span` smalls wide.
#   blocks  {"v": 2, "unit": "in", "w": 15, "h": 18.6,
#            "blocks": [{"x": 0, "y": 0, "w": 2.25, "h": 1.6, "type": "Small drawer"}]}
#           what the drag-and-drop designer produces. x and y run from the top-left corner.
#           Once a cabinet exists each block also carries its drawer's id.

UNITS = ("in", "mm", "cm")
UNIT_MAX = {"in": 120.0, "mm": 3000.0, "cm": 300.0}


def _designs(c):
    """Every design in the library, layouts parsed. A broken row is skipped, not fatal."""
    out = []
    for r in c.execute("SELECT id, name, layout_json, prefix, source FROM cabinet_designs "
                       "ORDER BY name COLLATE NOCASE"):
        try:
            lay = json.loads(r["layout_json"])
        except (TypeError, ValueError):
            continue
        out.append({"id": r["id"], "name": r["name"], "layout": lay,
                    "prefix": r["prefix"] or "custom", "source": r["source"],
                    "kind": "blocks" if lay.get("blocks") is not None else "rows"})
    return out


def _design(c, did):
    for d in _designs(c):
        if d["id"] == did:
            return d
    return None


def _layout_counts(lay):
    if lay.get("blocks") is not None:
        by = {}
        for b in lay["blocks"]:
            by[b.get("type") or "drawer"] = by.get(b.get("type") or "drawer", 0) + 1
        return {"drawers": len(lay["blocks"]), "by_type": by}
    small = sum(n for r in lay["rows"] for k, n in r["runs"] if k == "small")
    large = sum(n for r in lay["rows"] for k, n in r["runs"] if k == "large")
    return {"drawers": small + large, "small": small, "large": large}


def _num(v, what):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number")
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError(f"{what} must be a number")
    return round(f, 3)


def blocks_from_body(lay):
    """Check a designer layout -> (clean layout, counts). Raises ValueError with a reason
    a person can act on: which block, and what is wrong with it."""
    if not isinstance(lay, dict):
        raise ValueError("no layout")
    unit = str(lay.get("unit") or "in")
    if unit not in UNITS:
        raise ValueError("unit must be in, mm or cm")
    W, H = _num(lay.get("w"), "cabinet width"), _num(lay.get("h"), "cabinet height")
    if not (0 < W <= UNIT_MAX[unit] and 0 < H <= UNIT_MAX[unit]):
        raise ValueError(f"cabinet size must be between 0 and {UNIT_MAX[unit]:g} {unit}")
    raw = lay.get("blocks")
    if not isinstance(raw, list) or not raw:
        raise ValueError("put at least one drawer or bin on the cabinet")
    if len(raw) > 200:
        raise ValueError("a cabinet can hold up to 200 drawers")
    eps = max(W, H) * 1e-4
    blocks = []
    for i, b in enumerate(raw, 1):
        if not isinstance(b, dict):
            raise ValueError(f"block {i} is not a block")
        x, y = _num(b.get("x"), f"block {i} x"), _num(b.get("y"), f"block {i} y")
        w, h = _num(b.get("w"), f"block {i} width"), _num(b.get("h"), f"block {i} height")
        typ = str(b.get("type") or "Drawer").strip()[:40] or "Drawer"
        if w <= 0 or h <= 0:
            raise ValueError(f"block {i} ({typ}) needs a width and height above zero")
        if x < -eps or y < -eps or x + w > W + eps or y + h > H + eps:
            raise ValueError(f"block {i} ({typ}) sticks out of the cabinet")
        blocks.append({"x": max(x, 0.0), "y": max(y, 0.0), "w": w, "h": h, "type": typ})
    for i, p in enumerate(blocks):
        for q in blocks[i + 1:]:
            if (p["x"] < q["x"] + q["w"] - eps and q["x"] < p["x"] + p["w"] - eps and
                    p["y"] < q["y"] + q["h"] - eps and q["y"] < p["y"] + p["h"] - eps):
                raise ValueError(f"a {p['type']} and a {q['type']} overlap; move one of them")
    # Reading order, top row first, left to right: the order the drawers are numbered in.
    # Blocks whose tops are within a quarter of the smallest block height count as one row,
    # so a hand-placed row that is a hair out of line still numbers left to right.
    tol = min(b["h"] for b in blocks) / 4
    blocks.sort(key=lambda b: (b["y"], b["x"]))
    rows, cur = [], []
    for b in blocks:
        if cur and b["y"] - cur[0]["y"] > tol:
            rows.append(cur)
            cur = []
        cur.append(b)
    rows.append(cur)
    blocks = [b for r in rows for b in sorted(r, key=lambda b: b["x"])]
    clean = {"v": 2, "unit": unit, "w": W, "h": H, "blocks": blocks}
    return clean, _layout_counts(clean)


def rows_to_blocks(lay):
    """A rows layout as designer blocks, in drawer units (a small drawer is 1 x 1), so a
    layout read from a photo can be opened in the designer and fixed by hand."""
    cols, span = lay.get("cols") or 1, lay.get("large_span", 1)
    out, y = [], 0.0
    for r in lay["rows"]:
        u = float(r.get("units", 1))
        used = sum(n * (span if k == "large" else 1) for k, n in r["runs"])
        x = float((cols - used) // 2) if used < cols else 0.0
        for k, n in r["runs"]:
            for _ in range(n):
                w = float(span if k == "large" else 1)
                out.append({"x": x, "y": y, "w": w, "h": u,
                            "type": "Large drawer" if k == "large" else "Small drawer"})
                x += w
        y += u
    return {"v": 2, "unit": "in", "w": float(cols), "h": round(y, 3), "blocks": out}


def _design_id(c, name):
    base = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").upper()[:24] or "DESIGN"
    did, n = base, 2
    while c.execute("SELECT 1 FROM cabinet_designs WHERE id=?", (did,)).fetchone():
        did, n = f"{base}-{n}", n + 1
    return did


def _save_design(c, name, layout, source):
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("give the design a name")
    if c.execute("SELECT 1 FROM cabinet_designs WHERE name=? COLLATE NOCASE",
                 (name,)).fetchone():
        raise ValueError(f"your library already has a design called {name!r}")
    did = _design_id(c, name)
    keep = dict(layout)
    if keep.get("blocks") is not None:            # a design is a shape, not drawer ids
        keep["blocks"] = [{k: b[k] for k in ("x", "y", "w", "h", "type")}
                          for b in keep["blocks"]]
    c.execute("INSERT INTO cabinet_designs (id, name, layout_json, prefix, source, "
              "created_at) VALUES (?,?,?,?,?,?)",
              (did, name, json.dumps(keep), "custom", source, now()))
    return did


def api_library_get(_):
    """The designer's library: block types to drag from, and saved cabinet designs."""
    _ensure_bin_project_schema()
    c = con()
    used = {r[0] for r in c.execute("SELECT DISTINCT model FROM bins WHERE model IS NOT NULL")}
    blocks = [dict(r) for r in c.execute(
        "SELECT id, name, w, h, unit FROM block_types ORDER BY name COLLATE NOCASE")]
    designs = []
    for d in _designs(c):
        cnt = _layout_counts(d["layout"])
        designs.append({"id": d["id"], "name": d["name"], "kind": d["kind"],
                        "drawers": cnt["drawers"], "in_use": d["id"] in used,
                        "layout": d["layout"] if d["kind"] == "blocks"
                        else rows_to_blocks(d["layout"])})
    return {"blocks": blocks, "designs": designs, "units": list(UNITS)}


def api_library_post(body):
    """add_block {name, w, h, unit} | delete_block {id} | save_design {name, layout}
    | delete_design {id}. A design a cabinet was built from cannot be deleted."""
    _ensure_bin_project_schema()
    c = con()
    act = body.get("action")
    try:
        if act == "add_block":
            name = (body.get("name") or "").strip()[:40]
            unit = body.get("unit") or "in"
            if not name:
                raise ValueError("give the block a name, like 'Small drawer'")
            if unit not in UNITS:
                raise ValueError("unit must be in, mm or cm")
            w, h = _num(body.get("w"), "width"), _num(body.get("h"), "height")
            if not (0 < w <= UNIT_MAX[unit] and 0 < h <= UNIT_MAX[unit]):
                raise ValueError("width and height must be above zero")
            if c.execute("SELECT 1 FROM block_types WHERE name=? COLLATE NOCASE",
                         (name,)).fetchone():
                raise ValueError(f"you already have a block called {name!r}")
            cur = c.execute("INSERT INTO block_types (name, w, h, unit, created_at) "
                            "VALUES (?,?,?,?,?)", (name, w, h, unit, now()))
            c.commit()
            return {"ok": True, "id": cur.lastrowid}
        if act == "delete_block":
            c.execute("DELETE FROM block_types WHERE id=?", (body.get("id"),))
            c.commit()
            return {"ok": True}
        if act == "save_design":
            lay, _ = blocks_from_body(body.get("layout"))
            did = _save_design(c, body.get("name"), lay, "drawn in the designer")
            c.commit()
            return {"ok": True, "id": did}
        if act == "delete_design":
            did = body.get("id")
            if c.execute("SELECT 1 FROM bins WHERE model=?", (did,)).fetchone():
                raise ValueError("a cabinet was built from this design; it stays")
            c.execute("DELETE FROM cabinet_designs WHERE id=?", (did,))
            c.commit()
            return {"ok": True}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "unknown action"}


def _laser_cfg(c, size_class):
    """(grid rows, cols), (span mm) for a drawer class, from the design that declares it.
    Pick-laser calibration only works for designs that carry a "laser" section."""
    for d in _designs(c):
        cfg = (d["layout"].get("laser") or {}).get(size_class)
        if cfg:
            return tuple(cfg["grid"]), tuple(cfg.get("span_mm") or (470.0, 380.0))
    return None, (470.0, 380.0)


def api_map(q):
    """A tappable picture of a cabinet — pick the drawer instead of scrolling 188 names.

    Returns cells in physical order with their address, span and whether anything is in
    them, so the phone can draw the cabinet as it actually looks. A `large` cell spans two
    small columns because that is what the moulding does.
    """
    cab = (q.get("cabinet") or ["C1"])[0].strip().upper()
    c = con()
    if not c.execute("SELECT 1 FROM bins WHERE id=? AND parent_bin_id IS NULL",
                     (cab,)).fetchone():
        return {"cabinet": cab, "found": False}

    occupied = {r["bin_id"]: r["n"] for r in c.execute(
        """SELECT bin_id, COUNT(*) n FROM stock WHERE bin_id IS NOT NULL
           GROUP BY bin_id""").fetchall()}
    hints = {r["id"]: r["contents_hint"] for r in c.execute(
        "SELECT id, contents_hint FROM bins WHERE parent_bin_id=?", (cab,)).fetchall()}
    projs = _bin_projects(c)

    try:
        mrow = c.execute("SELECT model, layout_json FROM bins WHERE id=?", (cab,)).fetchone()
        model, own = mrow["model"], mrow["layout_json"]
    except sqlite3.OperationalError:          # a database from before these columns
        model, own = None, None
    design = _design(c, model) if model else None
    layout = design["layout"] if design else None
    if own:
        try:
            layout = json.loads(own)
        except ValueError:
            layout = None

    # Two separate pools, drawn from in physical order. Ids stay exactly as seeded — the
    # smalls are numbered first, the larges after — so nothing already stowed moves. The
    # PICTURE puts each id where the drawer physically is, which is the part that has to
    # be true; the numbering only has to be stable.
    smalls = [r[0] for r in c.execute(
        "SELECT id FROM bins WHERE parent_bin_id=? AND size_class LIKE '%-small' "
        "ORDER BY id", (cab,)).fetchall()]
    larges = [r[0] for r in c.execute(
        "SELECT id FROM bins WHERE parent_bin_id=? AND size_class LIKE '%-large' "
        "ORDER BY id", (cab,)).fetchall()]
    other = [r[0] for r in c.execute(
        "SELECT id FROM bins WHERE parent_bin_id=? AND size_class NOT LIKE '%-small' "
        "AND size_class NOT LIKE '%-large' ORDER BY id", (cab,)).fetchall()]
    total = len(smalls) + len(larges) + len(other)

    # Compartments (dividers) of this cabinet's drawers, rolled up into their drawer.
    comp_of = {}
    for r in c.execute(
            """SELECT k.id, k.label, k.parent_bin_id FROM bins k
               JOIN bins d ON d.id = k.parent_bin_id
               WHERE d.parent_bin_id=? AND k.size_class=? ORDER BY k.grid_col, k.id""",
            (cab, COMPARTMENT)).fetchall():
        d = r["parent_bin_id"]
        comp_of.setdefault(d, []).append(
            {"id": r["id"], "code": r["id"][len(d) + 1:],
             "name": (r["label"] or "")[len(d):].strip()})

    def used(bid):
        return occupied.get(bid, 0) + sum(occupied.get(p["id"], 0)
                                          for p in comp_of.get(bid, []))

    def cell(bid, kind, span):
        out = {"id": bid, "kind": kind, "span": span,
               "items": used(bid), "hint": hints.get(bid),
               "project": projs.get(bid)}
        if bid in comp_of:
            out["parts"] = [dict(p, items=occupied.get(p["id"], 0)) for p in comp_of[bid]]
            out["split"] = _split_kind(comp_of[bid])
        return out

    label = c.execute("SELECT label FROM bins WHERE id=?", (cab,)).fetchone()["label"]
    source = ("read from a photo or product page, checked when added" if own
              else (design or {}).get("source"))
    if layout and layout.get("blocks") is not None:
        # Drawn in the designer: every block knows its drawer, and sits where it was put.
        kids = set(smalls) | set(larges) | set(other)
        cells, placed = [], set()
        for b in layout["blocks"]:
            bid = b.get("id")
            if bid in kids and bid not in placed:
                placed.add(bid)
                cells.append(dict(cell(bid, b.get("type") or "drawer", 1),
                                  x=b["x"], y=b["y"], w=b["w"], h=b["h"]))
        left = [b for b in smalls + larges + other if b not in placed]
        by = {}
        for x in cells:
            by[x["kind"]] = by.get(x["kind"], 0) + 1
        return {"cabinet": cab, "found": True, "model": model, "label": label,
                "free": True, "w": layout["w"], "h": layout["h"],
                "unit": layout.get("unit", "in"), "blocks": cells,
                "rows": ([{"units": 1, "cells": [cell(b, "small", 1) for b in left]}]
                         if left else []),
                "drawers": total, "small": 0, "large": 0,
                "summary": ", ".join(f"{n} {k}" for k, n in by.items()),
                "occupied": sum(1 for b in smalls + larges + other if used(b)),
                "layout_source": (design or {}).get("source") or "drawn in the designer"}

    rows, si, li = [], 0, 0
    if layout:
        cols = layout["cols"]
        for spec in layout["rows"]:
            row = []
            for kind, n in spec["runs"]:
                for _ in range(n):
                    if kind == "large" and li < len(larges):
                        row.append(cell(larges[li], "large",
                                        layout.get("large_span", 1))); li += 1
                    elif kind == "small" and si < len(smalls):
                        row.append(cell(smalls[si], "small", 1)); si += 1
            rows.append({"units": spec["units"], "cells": row, "label": spec.get("label")})
    left = other + smalls[si:] + larges[li:]
    if left:
        rows.append({"units": 1, "cells": [cell(b, "small", 1) for b in left]})

    return {"cabinet": cab, "found": True, "model": model, "label": label,
            "cols": (layout or {}).get("cols", 8),
            "centred": bool((layout or {}).get("sides")),
            "rows": rows, "drawers": total,
            "small": len(smalls), "large": len(larges),
            "summary": f"{len(smalls)} small, {len(larges)} large",
            "occupied": sum(1 for b in smalls + larges + other if used(b)),
            "layout_source": source}


def api_pulse(_):
    """A cheap change-token so the page can refresh only when something actually moved.

    One COUNT and one MAX over an indexed column — far lighter than re-sending stats on a
    timer, and it means several devices watching the same inventory stay in step without
    holding connections open. Polling beats SSE through a tunnel: nothing to reconnect,
    nothing to keep alive, and a dropped poll is self-healing.
    """
    c = con()
    r = c.execute("SELECT COUNT(*) n, COALESCE(MAX(id),0) last FROM events").fetchone()
    s = c.execute("SELECT COUNT(*) n FROM stock WHERE bin_id IS NOT NULL").fetchone()
    return {"v": f"{r['n']}.{r['last']}.{s['n']}", "events": r["n"], "stowed": s["n"]}


def _parse_datamatrix(code):
    """DigiKey / Mouser bag labels are ANSI MH10.8.2, not a plain number.

    They carry the manufacturer part number, the quantity and the purchase order in one
    symbol — which is far better than a UPC, because it identifies the PART rather than
    the packaging. Worth parsing before falling back to any web lookup.
    """
    if "[)>" not in code and "\x1d" not in code and not code.startswith("1P"):
        return None
    fields, out = {}, {}
    for chunk in code.replace("\x1e", "\x1d").split("\x1d"):
        chunk = chunk.strip()
        for di in ("1P", "30P", "P", "1T", "10D", "Q", "K", "1K"):
            if chunk.startswith(di) and len(chunk) > len(di):
                fields.setdefault(di, chunk[len(di):])
                break
    if fields.get("1P"):
        out["mpn"] = fields["1P"]
    if fields.get("P") and "mpn" not in out:
        out["distributor_pn"] = fields["P"]
    if fields.get("Q"):
        try:
            out["qty"] = float(fields["Q"].lstrip("0") or 0)
        except ValueError:
            pass
    if fields.get("K") or fields.get("1K"):
        out["order_no"] = fields.get("K") or fields.get("1K")
    return out or None


def api_identify(q):
    """Barcode -> a name to pre-fill. The operator can always overwrite it.

    Order matters: a DataMatrix already contains the part number, so it never needs a web
    call. Only a bare UPC/EAN goes out to the internet, and a failure there is a normal
    answer — the barcode is still recorded and the field is still typed by hand.
    """
    code = (q.get("code") or [""])[0].strip()
    if not code:
        return {"code": code, "found": False}

    dm = _parse_datamatrix(code)
    if dm and (dm.get("mpn") or dm.get("distributor_pn")):
        name = dm.get("mpn") or dm.get("distributor_pn")
        return {"code": code, "found": True, "source": "datamatrix",
                "title": name, "mpn": dm.get("mpn"), "qty": dm.get("qty"),
                "order_no": dm.get("order_no"),
                "note": "read straight off the bag label — no lookup needed"}

    # An ASIN is not a UPC and was being refused outright, so every Amazon code -- the
    # single most common thing on this bench -- got "not a UPC/EAN shape" and no lookup at
    # all. Check our OWN history first: it is free, offline, and more trustworthy than a
    # third-party barcode database, because the operator actually bought the thing.
    hist = con().execute(
        """SELECT l.mpn_text, l.unit_cost, o.order_date, o.source, o.vendor_raw
           FROM order_lines l JOIN orders o ON o.id = l.order_id
           WHERE l.code = ? COLLATE NOCASE
           ORDER BY o.checked_out DESC, o.order_date DESC LIMIT 1""", (code,)).fetchone()
    if hist and hist["mpn_text"]:
        return {"code": code, "found": True, "source": "your purchase history",
                "title": hist["mpn_text"], "mpn": None, "qty": None,
                "last_paid": hist["unit_cost"], "last_bought_on": hist["order_date"],
                "vendor": hist["vendor_raw"] or hist["source"],
                "note": "you bought this before — name taken from that order"}

    digits = "".join(ch for ch in code if ch.isdigit())
    if len(digits) not in (8, 12, 13, 14):
        # Say what WOULD work rather than just refusing. An ASIN reaching here means it is
        # not in the history either, and the honest answer is "nothing here knows it".
        shape = ("looks like an Amazon ASIN" if len(code) == 10 and code[:1].upper() == "B"
                 else "not a UPC/EAN shape")
        return {"code": code, "found": False, "reason": shape,
                "note": "not in your purchase history either — name it by hand, "
                        "or take a photo and let the camera identify it"}

    try:
        ukey = S.get("upcitemdb_key")
        hdrs = {"User-Agent": "ck-inventory/1.0"}
        if ukey:
            hdrs.update({"user_key": ukey, "key_type": "3scale"})
        r = urllib.request.Request(
            "https://api.upcitemdb.com/prod/%s/lookup?upc=%s"
            % ("v1" if ukey else "trial", digits), headers=hdrs)
        d = json.loads(urllib.request.urlopen(r, timeout=12).read())
    except Exception as e:
        # A lookup that fails must say so plainly. Silently returning "not found" would
        # make a rate limit look like a product that does not exist.
        return {"code": code, "found": False, "error": f"{type(e).__name__}",
                "note": "lookup unavailable — type the name, the barcode is still saved"}

    items = d.get("items") or []
    if not items:
        return {"code": code, "found": False, "note": "no catalogue entry — type the name"}
    it = items[0]
    title = (it.get("title") or "").strip()
    brand = (it.get("brand") or "").strip()
    return {"code": code, "found": True, "source": "upcitemdb",
            "title": title[:160], "brand": brand,
            "category": (it.get("category") or "").split(">")[-1].strip(),
            "image": (it.get("images") or [None])[0]}


def api_item_photos(q):
    """Every photo for one item, newest first — so they can be reviewed and pruned."""
    item = (q.get("item_id") or [""])[0].strip()
    if not item:
        return {"item_id": None, "count": 0, "photos": []}
    c = con()
    rows = c.execute(
        """SELECT id, captured_at, bytes, identify_state, candidate, confidence
           FROM photos WHERE item_id=? ORDER BY captured_at DESC""", (item,)).fetchall()
    return {"item_id": item, "count": len(rows),
            "photos": [{**dict(r), "url": f"/photos/{r['id']}.jpg"} for r in rows]}


def api_photo_delete(body):
    pid = (body.get("photo_id") or "").strip()
    c = con()
    row = c.execute("SELECT path, item_id FROM photos WHERE id=?", (pid,)).fetchone()
    if not row:
        return {"ok": False, "error": "no such photo"}
    c.execute("DELETE FROM photos WHERE id=?", (pid,))
    # Only clear the item's cover image if it pointed at THIS photo, and promote another
    # if one survives — deleting a photo should never silently blank an item that still
    # has pictures.
    if row["item_id"]:
        nxt = c.execute("SELECT path FROM photos WHERE item_id=? ORDER BY captured_at DESC "
                        "LIMIT 1", (row["item_id"],)).fetchone()
        c.execute("UPDATE items SET image_path=? WHERE id=? AND image_path=?",
                  (nxt["path"] if nxt else None, row["item_id"], row["path"]))
    c.commit()
    try:
        p = pathlib.Path(row["path"])
        if p.exists() and not c.execute("SELECT 1 FROM photos WHERE path=?",
                                        (row["path"],)).fetchone():
            p.unlink()
    except Exception:
        pass
    return {"ok": True, "deleted": pid}


# AI: naming parts from photos, and reading a cabinet's drawer layout. Settings > AI picks
# the provider:
#   gemini   the app calls Google itself (vision/vision_service.py, in-process); free tier
#   openai   any OpenAI-compatible API that reads images: Ollama on your own computer
#            (free, private), OpenRouter, OpenAI, LM Studio
#   helper   a separately-run vision_service.py holds the key on another machine, and only
#            the image travels to it
#   off      photos are kept and queued, and the app says identification is not set up
import settings as S


def _ai():
    """-> ("module", vision_service) | ("helper", base_url) | (None, why not)."""
    prov = S.get("ai_provider")
    helper = S.get("vision_helper_url")
    if prov == "off":
        return None, "AI is turned off in Settings"
    if prov == "helper" or (prov == "gemini" and not S.get("google_api_key") and helper):
        return ("helper", helper) if helper else (None, "no helper address in Settings > AI")
    import importlib, sys as _sys
    vdir = str(HERE.parent / "vision")
    if vdir not in _sys.path:
        _sys.path.insert(0, vdir)
    vs = importlib.import_module("vision_service")
    vs.PROVIDER = "openai" if prov == "openai" else "gemini"
    vs.API_KEY = S.get("google_api_key")
    vs.AI_BASE = S.get("ai_base_url")
    vs.AI_KEY = S.get("ai_api_key")
    vs.MODEL = S.get("ai_model") or ("gemini-flash-latest" if vs.PROVIDER == "gemini" else "")
    if vs.PROVIDER == "openai" and not (vs.AI_BASE and vs.MODEL):
        return None, "Settings > AI needs the OpenAI-compatible address and a model name"
    if not vs.configured():
        return None, "AI is not set up — add a free Google key in Settings > AI"
    return "module", vs


def _ai_call(route, payload, timeout=90):
    """Run one AI job (vision | name | layout) wherever Settings says. -> (result, error)."""
    how, target = _ai()
    if how is None:
        return None, target
    if how == "helper":
        try:
            r = urllib.request.Request(f"{target}/{route}", data=json.dumps(payload).encode(),
                                       headers={"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(r, timeout=timeout).read()), None
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except Exception:
                msg = ""
            return None, "the AI helper could not answer: %s" % msg[:160]
        except Exception as e:
            return None, "the AI helper is unreachable (%s)" % type(e).__name__
    vs = target
    try:
        if route == "vision":
            return vs.identify(payload["image_b64"]), None
        if route == "name":
            return vs.name_part(payload["evidence"], payload["images_b64"]), None
        if route == "layout":
            return vs.layout_part(payload.get("images_b64") or [],
                                  payload.get("page_text") or ""), None
    except vs.Upstream as e:
        return None, "the AI could not answer: %s" % str(e)[:160]
    return None, "unknown AI job " + route


def api_vision(body):
    """Step 2 of the identify chain: ask a vision model what the photo shows.

    The answer is ALWAYS a suggestion the operator confirms. It is never written to the
    item directly, and identity_state stays `probable` — a photo of a black SOT-23-6 is
    compatible with several thousand parts and the model will still sound certain.
    """
    import base64
    pid = (body.get("photo_id") or "").strip()
    c = con()
    row = c.execute("SELECT path FROM photos WHERE id=?", (pid,)).fetchone()
    if not row:
        return {"ok": False, "note": "no such photo"}
    out, err = _ai_call("vision", {"image_b64": base64.b64encode(
        pathlib.Path(row["path"]).read_bytes()).decode()}, timeout=45)
    if not out or not out.get("candidate"):
        # A service that is down or not set up must not look like a part that could not be
        # identified: the photo stays queued, which is the honest failure.
        c.execute("UPDATE photos SET identify_state='pending', error=? WHERE id=?",
                  ((err or "no answer")[:400], pid))
        c.commit()
        return {"ok": False, "note": "photo saved — " + (err or "no identification came back")}
    _ensure_naming_schema()
    # text_seen is KEPT. It is the most specific evidence the photo gives -- "weideer
    # MC-31B", "Adafruit PID 3317" -- and dropping it left the name as the model's paraphrase.
    c.execute("""UPDATE photos SET identify_state='done', model=?, candidate=?,
                 confidence=?, reasoning=?, identified_at=?, text_seen=? WHERE id=?""",
              (out.get("model", "ai"), out.get("candidate"),
               out.get("confidence"), out.get("reasoning"), now(),
               json.dumps(out.get("text_seen") or [], ensure_ascii=False), pid))
    c.commit()
    return {"ok": True, **out, "note": "suggestion only — confirm before it becomes the name"}


# ─────────────────────────────────────────────────────────────── naming
# The operator: "the titles are still generic ... it says Adafruit Breakout board when the
# photo clearly shows an Adafruit Micro SD Breakout Board -- those keywords or PCB
# identifiers are important. We don't need every IC number, but enough to find it later
# and know what it is." A name used to come from ONE source: whichever of the photo guess,
# the purchase title or the typed text arrived first. This puts them all in front of the
# model at once, under one naming rule (vision_service.NAME_RULE).

# A short fixed list, so "sensors", "Sensor" and "sensor module" do not become three
# categories. Mirrors vision_service.NAME_PROMPT.
CATEGORIES = {"sensor", "microcontroller", "power", "motor & driver", "display", "connector",
              "cable", "wireless & rf", "storage", "led & lighting", "passive", "mechanical",
              "fastener", "tool", "module"}


def _ident_updates(c, item_id, ident):
    """Fields to write from a suggestion's identifiers -- only where the part has NONE
    yet, so nothing an operator typed is ever overwritten. Keywords are merged in."""
    ident = ident or {}
    it = c.execute("SELECT mpn, manufacturer, category, description FROM items WHERE id=?",
                   (item_id,)).fetchone()
    if not it:
        return {}
    up = {}
    for f in ("mpn", "manufacturer", "category"):
        v = (ident.get(f) or "").strip()
        if v and not (it[f] or "").strip():
            up[f] = v
    kws = [k.strip() for k in (ident.get("keywords") or []) if k and k.strip()]
    if kws:
        old = [x.strip() for x in (it["description"] or "").split(",") if x.strip()]
        merged = list(dict.fromkeys(old + kws))
        if merged != old:
            up["keywords"] = ", ".join(merged)
    return up
_NAMING_READY = False


# ── places: where the cabinets physically are ────────────────────────────────
# A place is a picture of a real space -- a room seen from above, a wall or a shelf unit
# seen from the front -- with the cabinets pinned on it where they actually stand, and
# labelled areas ("North wall", "Under the bench"). The picture comes from a LiDAR scan
# the phone flattened, a photo, or nothing (a blank grid). Positions are FRACTIONS of the
# picture (0..1), so a pin stays put on any screen and survives a new backdrop.
#
# Nothing here changes where stock is: a pin says where a cabinet stands, never what is
# in it. A cabinet stands in one place at a time; pinning it somewhere else moves it.
PLACE_KINDS = ("room", "wall", "shelf")
PIN_KINDS = ("cabinet", "area")
PIN_COLORS = ("blue", "green", "amber", "red", "violet", "grey")
PLACE_IMG_MAX = 6 * 1024 * 1024
PLACE_PIN_MAX = 300


def _places_schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS places (
                   id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'room',
                   aspect REAL NOT NULL DEFAULT 1.5, span_m REAL, image TEXT,
                   created_at TEXT, updated_at TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS place_pins (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   place_id TEXT NOT NULL REFERENCES places(id),
                   kind TEXT NOT NULL, ref TEXT, label TEXT, color TEXT,
                   x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS place_pins_place ON place_pins(place_id)")
    c.execute("CREATE INDEX IF NOT EXISTS place_pins_ref ON place_pins(ref)")


def _root_bin(c, bid):
    """The top-level location a bin belongs to: its cabinet, tote or shelf unit."""
    seen = set()
    while bid and bid not in seen:
        seen.add(bid)
        r = c.execute("SELECT parent_bin_id FROM bins WHERE id=?", (bid,)).fetchone()
        if not r or not r["parent_bin_id"]:
            return bid if r else None
        bid = r["parent_bin_id"]
    return None


def _where(c, bid):
    """Where a bin physically is, if its cabinet is pinned on a place: the place, and the
    labelled area its pin sits in (the smallest one holding the pin's centre). None when
    it is not on any map -- never a guess."""
    root = _root_bin(c, bid)
    if not root:
        return None
    pin = c.execute("""SELECT p.place_id, p.x, p.y, p.w, p.h, pl.name
                       FROM place_pins p JOIN places pl ON pl.id = p.place_id
                       WHERE p.kind='cabinet' AND p.ref=?""", (root,)).fetchone()
    if not pin:
        return None
    cx, cy = pin["x"] + pin["w"] / 2, pin["y"] + pin["h"] / 2
    area = c.execute("""SELECT label FROM place_pins WHERE place_id=? AND kind='area'
                        AND x<=? AND x+w>=? AND y<=? AND y+h>=? ORDER BY w*h LIMIT 1""",
                     (pin["place_id"], cx, cx, cy, cy)).fetchone()
    return {"place_id": pin["place_id"], "place": pin["name"], "cabinet": root,
            "area": area["label"] if area else None}


def api_places(_):
    c = con()
    pins = {}
    tops = {r["id"] for r in c.execute("SELECT id FROM bins WHERE parent_bin_id IS NULL")}
    for r in c.execute("SELECT * FROM place_pins ORDER BY kind, id"):   # areas under cabinets
        if r["kind"] == "cabinet" and r["ref"] not in tops:
            continue      # its cabinet was deleted: not drawn, dropped at the next save
        pins.setdefault(r["place_id"], []).append(
            {k: r[k] for k in ("kind", "ref", "label", "color", "x", "y", "w", "h")})
    places = [{"id": r["id"], "name": r["name"], "kind": r["kind"], "aspect": r["aspect"],
               "span_m": r["span_m"],
               "image_url": ("/photos/" + r["image"]) if r["image"] else None,
               "pins": pins.get(r["id"], [])}
              for r in c.execute("SELECT * FROM places ORDER BY created_at, id")]
    placed = {p["ref"]: pl["id"] for pl in places for p in pl["pins"] if p["kind"] == "cabinet"}
    # What can be pinned: every top-level location (cabinets, carts, totes, shelf units).
    locs = [{"id": r["id"], "label": r["label"] if r["label"] and r["label"] != r["id"] else None,
             "drawers": r["n"], "place_id": placed.get(r["id"])}
            for r in c.execute("""SELECT b.id, b.label,
                   (SELECT COUNT(*) FROM bins k WHERE k.parent_bin_id=b.id) n
                   FROM bins b WHERE b.parent_bin_id IS NULL ORDER BY b.id""")]
    return {"places": places, "locations": locs, "colors": list(PIN_COLORS),
            "kinds": list(PLACE_KINDS)}


def _place_image(pid, data_url, old):
    """Save a backdrop sent as a JPEG data URL. Returns (filename, error)."""
    import base64, time as _t
    m = re.match(r"^data:image/jpeg;base64,(.+)$", data_url or "", re.S)
    if not m:
        return None, "the picture must be a JPEG (the app converts scans and photos itself)"
    try:
        raw = base64.b64decode(m.group(1), validate=True)
    except Exception:
        return None, "the picture did not arrive whole -- try again"
    if not raw.startswith(b"\xff\xd8"):
        return None, "that is not a JPEG picture"
    if len(raw) > PLACE_IMG_MAX:
        return None, "the picture is too big (6 MB at most)"
    PHOTOS.mkdir(exist_ok=True)
    name = "place-%s-%d.jpg" % (pid, int(_t.time()))
    (PHOTOS / name).write_bytes(raw)
    if old and old != name:
        try:
            (PHOTOS / pathlib.Path(old).name).unlink()
        except OSError:
            pass
    return name, None


def _clean_pins(c, pins):
    """Validate a place's whole pin list. Returns (clean, error): all of it or none."""
    import math
    if not isinstance(pins, list):
        return None, "pins must be a list"
    if len(pins) > PLACE_PIN_MAX:
        return None, f"too many things on one map ({PLACE_PIN_MAX} at most)"
    tops = {r["id"] for r in c.execute("SELECT id FROM bins WHERE parent_bin_id IS NULL")}
    out, seen = [], set()
    for n, p in enumerate(pins, 1):
        if not isinstance(p, dict) or p.get("kind") not in PIN_KINDS:
            return None, f"item {n}: must be a cabinet or an area"
        try:
            x, y, w, h = (float(p.get(k)) for k in ("x", "y", "w", "h"))
        except (TypeError, ValueError):
            return None, f"item {n}: position is not a number"
        if not all(math.isfinite(v) for v in (x, y, w, h)):
            return None, f"item {n}: position is not a number"
        if w < 0.005 or h < 0.005 or x < -0.001 or y < -0.001 or x + w > 1.001 or y + h > 1.001:
            return None, f"item {n}: it sticks out of the map"
        x, y = max(0.0, x), max(0.0, y)
        w, h = min(w, 1.0 - x), min(h, 1.0 - y)
        if p["kind"] == "cabinet":
            ref = str(p.get("ref") or "").strip()
            if ref not in tops:
                return None, f"item {n}: there is no cabinet or location {ref!r}"
            if ref in seen:
                return None, f"{ref} is on this map twice"
            seen.add(ref)
            out.append(("cabinet", ref, None, None, x, y, w, h))
        else:
            label = re.sub(r"\s+", " ", str(p.get("label") or "")).strip()
            if not label:
                return None, f"item {n}: an area needs a label"
            if len(label) > 40:
                return None, f"item {n}: the label is too long (40 characters at most)"
            color = p.get("color") if p.get("color") in PIN_COLORS else PIN_COLORS[0]
            out.append(("area", None, label, color, x, y, w, h))
    return out, None


def api_place(body):
    """Create, change or delete a place, or save what is pinned on it.
    action: save {id?, name, kind, aspect, span_m?, image? (JPEG data URL), clear_image?}
            pins {id, pins:[{kind, ref|label, color?, x, y, w, h}]}  -- the whole list
            delete {id}"""
    import math, time as _t
    c = con()
    act = (body.get("action") or "").strip()
    pid = str(body.get("id") or "").strip()
    row = c.execute("SELECT * FROM places WHERE id=?", (pid,)).fetchone() if pid else None
    if act in ("pins", "delete") and not row:
        return {"ok": False, "error": f"no such map {pid!r}"}

    if act == "save":
        if pid and not row:
            return {"ok": False, "error": f"no such map {pid!r}"}
        name = re.sub(r"\s+", " ", str(body.get("name") or (row["name"] if row else ""))).strip()
        if not name:
            return {"ok": False, "error": "give the map a name (Garage, North wall, ...)"}
        if len(name) > 40:
            return {"ok": False, "error": "the name is too long (40 characters at most)"}
        kind = body.get("kind") or (row["kind"] if row else "room")
        if kind not in PLACE_KINDS:
            return {"ok": False, "error": f"kind must be one of {', '.join(PLACE_KINDS)}"}
        dup = c.execute("SELECT id FROM places WHERE lower(name)=lower(?) AND id<>?",
                        (name, pid)).fetchone()
        if dup:
            return {"ok": False, "error": f"there is already a map called {name}"}
        try:
            aspect = float(body.get("aspect") if body.get("aspect") is not None
                           else (row["aspect"] if row else 1.5))
            span = body.get("span_m", row["span_m"] if row else None)
            span = float(span) if span not in (None, "") else None
        except (TypeError, ValueError):
            return {"ok": False, "error": "the map's size is not a number"}
        if not math.isfinite(aspect) or not 0.2 <= aspect <= 5:
            return {"ok": False, "error": "the map is too long and thin (5 to 1 at most)"}
        if span is not None and (not math.isfinite(span) or not 0.05 <= span <= 1000):
            return {"ok": False, "error": "the real-world width must be between 5 cm and 1 km"}
        if not pid:
            pid = "pl" + hashlib.sha1(f"{name}|{_t.time()}".encode()).hexdigest()[:8]
        image = row["image"] if row else None
        if body.get("image"):
            image, err = _place_image(pid, body["image"], image)
            if err:
                return {"ok": False, "error": err}
        elif body.get("clear_image") and image:
            try:
                (PHOTOS / pathlib.Path(image).name).unlink()
            except OSError:
                pass
            image = None
        if row:
            c.execute("UPDATE places SET name=?, kind=?, aspect=?, span_m=?, image=?, "
                      "updated_at=? WHERE id=?", (name, kind, aspect, span, image, now(), pid))
        else:
            c.execute("INSERT INTO places (id, name, kind, aspect, span_m, image, created_at, "
                      "updated_at) VALUES (?,?,?,?,?,?,?,?)",
                      (pid, name, kind, aspect, span, image, now(), now()))
        c.commit()
        return {"ok": True, "id": pid, "name": name, "new": not row,
                "image_url": ("/photos/" + image) if image else None}

    if act == "pins":
        clean, err = _clean_pins(c, body.get("pins"))
        if err:
            return {"ok": False, "error": err}
        refs = [p[1] for p in clean if p[0] == "cabinet"]
        moved = []
        if refs:
            q = ",".join("?" * len(refs))
            moved = [dict(r) for r in c.execute(
                f"""SELECT p.ref, pl.name AS was_in FROM place_pins p
                    JOIN places pl ON pl.id=p.place_id
                    WHERE p.kind='cabinet' AND p.place_id<>? AND p.ref IN ({q})""",
                [pid] + refs)]
            c.execute(f"DELETE FROM place_pins WHERE kind='cabinet' AND place_id<>? "
                      f"AND ref IN ({q})", [pid] + refs)
        c.execute("DELETE FROM place_pins WHERE place_id=?", (pid,))
        c.executemany("INSERT INTO place_pins (place_id, kind, ref, label, color, x, y, w, h) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", [(pid,) + p for p in clean])
        c.execute("UPDATE places SET updated_at=? WHERE id=?", (now(), pid))
        c.commit()
        return {"ok": True, "id": pid, "pins": len(clean), "moved": moved}

    if act == "delete":
        n = c.execute("SELECT COUNT(*) n FROM place_pins WHERE place_id=?", (pid,)).fetchone()["n"]
        c.execute("DELETE FROM place_pins WHERE place_id=?", (pid,))
        c.execute("DELETE FROM places WHERE id=?", (pid,))
        c.commit()
        if row["image"]:
            try:
                (PHOTOS / pathlib.Path(row["image"]).name).unlink()
            except OSError:
                pass
        return {"ok": True, "deleted": pid, "pins_removed": n}

    return {"ok": False, "error": "action must be save, pins or delete"}


def _ensure_bin_project_schema():
    """bins.project_id: the project a bin is kept for (the R1 cart carries project tags).
    Additive and idempotent, run on every start. NULL = a general-stock bin."""
    c = con()
    cols = [r[1] for r in c.execute("PRAGMA table_info(bins)")]
    if "project_id" not in cols:
        c.execute("ALTER TABLE bins ADD COLUMN project_id TEXT REFERENCES projects(id)")
        c.commit()
    # bins.model: which cabinet model a cabinet is, so its map draws the real layout.
    if "model" not in cols:
        c.execute("ALTER TABLE bins ADD COLUMN model TEXT")
        c.commit()
    # bins.layout_json: a cabinet's own drawer layout, when it is not a known model (read
    # from a photo or product link, checked by a person).
    if "layout_json" not in cols:
        c.execute("ALTER TABLE bins ADD COLUMN layout_json TEXT")
        c.commit()
    # The cabinet library (see "the cabinet library" above). Empty on a new install.
    c.execute("""CREATE TABLE IF NOT EXISTS cabinet_designs (
                   id TEXT PRIMARY KEY, name TEXT NOT NULL, layout_json TEXT NOT NULL,
                   prefix TEXT, source TEXT, created_at TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS block_types (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                   w REAL NOT NULL, h REAL NOT NULL, unit TEXT NOT NULL DEFAULT 'in',
                   created_at TEXT)""")
    _places_schema(c)
    c.commit()
    c.close()


def _bin_projects(c):
    """{bin_id: project name} for every bin kept for a project."""
    return {r["id"]: r["name"] for r in c.execute(
        "SELECT b.id, p.name FROM bins b JOIN projects p ON p.id = b.project_id")}


def api_project_bins(_):
    """Which bins belong to which project -- the sorting table for arrivals."""
    c = con()
    rows = c.execute(
        """SELECT b.id AS bin, b.contents_hint AS hint, p.slug, p.name
             FROM bins b JOIN projects p ON p.id = b.project_id
            ORDER BY p.name, b.id""").fetchall()
    return {"count": len(rows), "bins": [dict(r) for r in rows]}


def _ensure_naming_schema():
    """Additive and idempotent: one column, one table. Safe on every start."""
    global _NAMING_READY
    if _NAMING_READY:
        return
    c = con()
    if "text_seen" not in [r[1] for r in c.execute("PRAGMA table_info(photos)")]:
        c.execute("ALTER TABLE photos ADD COLUMN text_seen TEXT")
    c.execute("""CREATE TABLE IF NOT EXISTS name_proposals (
                   item_id    TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
                   name       TEXT NOT NULL,
                   why        TEXT,
                   confidence REAL,
                   evidence   TEXT,
                   made_at    TEXT,
                   state      TEXT NOT NULL DEFAULT 'open')""")
    have = [r[1] for r in c.execute("PRAGMA table_info(name_proposals)")]
    for col in ("mpn", "manufacturer", "category", "keywords"):
        if col not in have:
            c.execute("ALTER TABLE name_proposals ADD COLUMN %s TEXT" % col)
    c.commit()
    c.close()
    _NAMING_READY = True


def _name_evidence(c, code="", item_id="", photo_ids=(), line_id=None, name=""):
    """Everything the inventory knows about what this thing is, as labelled evidence."""
    import base64
    ev, images, pids, codes = {}, [], list(photo_ids or []), []
    if name:
        ev["current_name"] = name
    if code:
        codes.append(code)
        ev["scanned_code"] = code
    if item_id:
        it = c.execute("SELECT name, mpn, manufacturer FROM items WHERE id=?",
                       (item_id,)).fetchone()
        if it and not (it["name"] or "").startswith("Unidentified part ("):
            # A placeholder is not evidence -- feeding "Unidentified part (X004…)" to the
            # model as the current name only invites it to keep it.
            ev.setdefault("current_name", it["name"])
            if it["mpn"]:
                ev["mpn"] = it["mpn"]
            if it["manufacturer"]:
                ev["manufacturer"] = it["manufacturer"]
        al = c.execute("SELECT kind, value FROM aliases WHERE item_id=?", (item_id,)).fetchall()
        if al:
            ev["barcodes"] = ["%s %s" % (a["kind"], a["value"]) for a in al]
            codes += [a["value"] for a in al]
        lk = [r[0] for r in c.execute("SELECT mpn_text FROM order_lines WHERE item_id=? "
                                      "AND mpn_text IS NOT NULL LIMIT 3", (item_id,))]
        if lk:
            ev["linked_purchases"] = lk
        pids += [r[0] for r in c.execute("SELECT id FROM photos WHERE item_id=? "
                                         "ORDER BY captured_at DESC LIMIT 3", (item_id,))]
    hist = []
    for cd in dict.fromkeys(codes):
        hist += [r[0] for r in c.execute(
            "SELECT DISTINCT mpn_text FROM order_lines WHERE code=? COLLATE NOCASE "
            "AND mpn_text IS NOT NULL LIMIT 3", (cd,))]
    if hist:
        ev["purchases_with_this_barcode"] = list(dict.fromkeys(hist))[:3]
    if line_id:
        r = c.execute("SELECT mpn_text FROM order_lines WHERE id=?", (line_id,)).fetchone()
        if r and r[0]:
            ev["purchase_the_operator_matched"] = r[0]
    seen, guesses = [], []
    for pid in dict.fromkeys(pids):
        p = c.execute("SELECT path, candidate, reasoning, text_seen FROM photos WHERE id=?",
                      (pid,)).fetchone()
        if not p:
            continue
        try:
            seen += json.loads(p["text_seen"] or "[]")
        except ValueError:
            pass
        if p["candidate"]:
            guesses.append(p["candidate"] + (" (%s)" % p["reasoning"] if p["reasoning"] else ""))
        path = pathlib.Path(p["path"] or "")
        if len(images) < 2 and path.is_file():
            images.append(base64.b64encode(path.read_bytes()).decode())
    if seen:
        ev["text_read_off_the_part"] = list(dict.fromkeys(str(s) for s in seen))[:20]
    if guesses:
        ev["earlier_photo_guesses"] = guesses[:3]
    # CROSS-REFERENCE THE ORDERS BY TITLE when no barcode tied it to one: purchases whose
    # titles resemble what the photo shows. Labelled as possibly unrelated, because a
    # title match is a lead, not a fact.
    if not ev.get("linked_purchases") and not ev.get("purchases_with_this_barcode"):
        q = " ".join([g.split(" (")[0] for g in guesses[:1]] + [str(x) for x in seen][:6])
        if q.strip():
            try:
                import tools as _tools
                sug = _tools.inv__suggest_purchase(q, limit=3).get("suggestions") or []
                if sug:
                    ev["purchases_with_similar_titles_may_be_unrelated"] = [
                        "%s (%s)" % (x["description"], x.get("order_date") or "?") for x in sug]
            except Exception:
                pass
    return ev, images


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


# Everyday words that contain a digit. "used in 3D printers" was refused as if "3D" were
# an invented part number, which emptied the A4988's description.
_DIGIT_WORDS = {"2d", "3d", "4k", "8k", "3g", "4g", "5g", "i2c", "i2s", "mp3", "mp4",
                "1wire", "rs232", "rs485", "2way", "3way", "4way", "1st", "2nd", "3rd"}


def _unsupported_identifiers(name, evidence, text_seen):
    """Identifier-shaped words in the name (anything with a digit) that appear NOWHERE in
    the evidence or in what the model says it read. An invented part number is the worst
    thing a name can carry -- it sends a later search to the wrong part -- so the name is
    refused rather than shown."""
    hay = _norm(json.dumps(evidence, ensure_ascii=False)) + _norm(" ".join(text_seen or []))
    bad = []
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-/+]*", name):
        t = _norm(tok)
        if t in _DIGIT_WORDS:
            continue          # an ordinary word that happens to hold a digit, not an identifier
        if len(t) >= 2 and any(ch.isdigit() for ch in t) and t not in hay:
            bad.append(tok)
    return bad


def api_name(body):
    """Suggest a specific, searchable name. A SUGGESTION -- nothing is written to the item."""
    _ensure_naming_schema()
    c = con()
    try:
        ev, images = _name_evidence(
            c, code=(body.get("code") or "").strip(), item_id=(body.get("item_id") or "").strip(),
            photo_ids=[p for p in (body.get("photo_ids") or []) if p],
            line_id=body.get("line_id"), name=(body.get("name") or "").strip())
    finally:
        c.close()
    useful = {k for k in ev if k not in ("current_name", "scanned_code")}
    # NAME ONLY: a part the operator named but never photographed or linked ("ADS1115
    # breakouts", "Heltec V3s"). There is nothing to improve the NAME from, but it still
    # needs search tags. The name is kept exactly; only identifiers already in it (plus
    # plain-word keywords) can come back -- the guard drops anything else.
    name_only = not useful and not images
    if name_only and not ev.get("current_name"):
        return {"ok": False, "note": "nothing to go on yet -- add a photo or match a purchase"}
    out, err = _ai_call("name", {"evidence": ev, "images_b64": images})
    if out is None:
        return {"ok": False, "note": "naming: " + err}
    name = " ".join(str(out.get("name") or "").split())
    if name_only:
        name = ev["current_name"]          # nothing new was seen: the operator's name stands
    if not (3 <= len(name) <= 60):
        return {"ok": False, "note": "naming service returned an unusable name %r" % name}
    bad = _unsupported_identifiers(name, ev, out.get("text_seen"))
    if bad:
        return {"ok": False, "refused": name, "unsupported": bad,
                "note": "refused: %s is not in any evidence -- possibly invented" % ", ".join(bad)}
    # THE IDENTIFIERS THAT MAKE IT FINDABLE: part number, maker, category, search
    # keywords. Same rule as the name -- an identifier-shaped value that is in no
    # evidence is DROPPED (not the whole suggestion: a good name with one bad keyword is
    # still a good name).
    seen = out.get("text_seen")
    mpn = (out.get("mpn") or "").strip()
    if mpn and _unsupported_identifiers(mpn, ev, seen):
        mpn = ""
    kws = [k for k in (out.get("keywords") or [])
           if not _unsupported_identifiers(k, ev, seen)]
    cat = (out.get("category") or "").strip().lower()
    ident = {"mpn": mpn, "manufacturer": (out.get("manufacturer") or "").strip(),
             "category": cat if cat in CATEGORIES else "",
             "keywords": list(dict.fromkeys(kws))[:12]}
    # DESCRIPTION + SPECS, under the same guard. A spec is nearly all numbers, so one the
    # evidence does not support is dropped; a description carrying an unsupported number
    # is dropped whole rather than shown with a figure nobody read.
    specs = [x for x in (out.get("specs") or []) if not _unsupported_identifiers(x, ev, seen)]
    desc = (out.get("description") or "").strip()
    if desc and _unsupported_identifiers(desc, ev, seen):
        desc = ""
    if name_only:
        specs, desc = [], ""        # nothing was seen; a description would be a guess
    cur = ev.get("current_name") or ""
    return {"ok": True, "name": name, "why": out.get("why"), "ident": ident,
            "description": desc, "specs": list(dict.fromkeys(specs)),
            "confidence": out.get("confidence"),
            "same_as_current": _norm(name) == _norm(cur),
            "evidence_used": sorted(k for k in ev if k != "current_name") + (
                ["photo"] * bool(images)),
            "note": "suggestion only -- the operator decides"}


# ─────────────────────────────────────────────────────────────── auto-naming
# A part stowed with only a barcode gets a PLACEHOLDER name ("Unidentified part (X004…)").
# The phone used to be the only thing that turned its photo into a name -- and on
# 2026-10-14 the phone's connection dropped during the 12 s vision call, so the photo
# was read ("PCM-KW-468") and nobody ever used the answer. Naming is now the SERVER's
# job: when a photo lands on a placeholder-named part, and on a periodic sweep.

def _is_placeholder(row):
    return (row["identity_state"] == "unknown"
            or (row["name"] or "").startswith("Unidentified part ("))


def _auto_name(item_id):
    """Name a placeholder part from everything known about it. Never touches a name a
    person gave: only parts still on a placeholder. The result is `probable`, not
    `confirmed` -- a machine looked at it, not the operator."""
    # The photos.text_seen column is added on first use; this reads it before anything
    # else would have. Caught by the end-to-end test on a fresh database.
    _ensure_naming_schema()
    c = con()
    try:
        it = c.execute("SELECT name, identity_state, ai_blurb FROM items WHERE id=?",
                       (item_id,)).fetchone()
        if not it or not _is_placeholder(it):
            return {"ok": False, "note": "not a placeholder name -- left alone"}
        unread = [r[0] for r in c.execute(
            "SELECT id FROM photos WHERE item_id=? AND (identify_state IS NOT 'done' "
            "OR text_seen IS NULL)", (item_id,))]
    finally:
        c.close()
    for pid in unread:                      # every photo read, so its label text counts
        api_vision({"photo_id": pid})
    r = api_name({"item_id": item_id})
    if not r.get("ok"):
        return r
    c = con()
    try:
        with c:
            cur = c.execute("SELECT name, identity_state FROM items WHERE id=?",
                            (item_id,)).fetchone()
            if not cur or not _is_placeholder(cur):
                return {"ok": False, "note": "renamed by someone meanwhile -- left alone"}
            c.execute("UPDATE items SET name=?, identity_state='probable', "
                      "identity_source='vision', identity_confidence=? WHERE id=?",
                      (r["name"], r.get("confidence"), item_id))
            for f, v in _ident_updates(c, item_id, r.get("ident")).items():
                c.execute("UPDATE items SET %s=? WHERE id=?"
                          % ("description" if f == "keywords" else f), (v, item_id))
            about = ((r.get("description") or "") + (
                " Specs: " + ", ".join(r["specs"]) + "." if r.get("specs") else "")).strip()
            if about and not (it["ai_blurb"] or "").strip():
                c.execute("UPDATE items SET ai_blurb=? WHERE id=?", (about, item_id))
            c.execute("""INSERT INTO events (ts, kind, item_id, actor, detail)
                         VALUES (?, 'edit', ?, 'importer', ?)""",
                      (now(), item_id, ("auto-named %r from %s: %s" % (
                          r["name"], ", ".join(r.get("evidence_used") or []),
                          r.get("why") or ""))[:400]))
    finally:
        c.close()
    return {"ok": True, "name": r["name"], "why": r.get("why")}


def _auto_name_bg(item_id):
    import threading

    def run():
        try:
            _auto_name(item_id)
        except Exception as e:                      # a background pass must never crash
            print("auto-name %s failed: %s: %s" % (item_id, type(e).__name__, e), flush=True)
        finally:
            _close_thread_conns()
    threading.Thread(target=run, daemon=True).start()


def _auto_name_sweep(every_s=1800):
    """Every half hour: any placeholder part that has a photo gets another try -- the
    safety net for a dropped connection, a vision outage, or a photo added from a page
    that never asked."""
    import threading, time

    def loop():
        time.sleep(60)
        while True:
            try:
                c = con()
                ids = [r[0] for r in c.execute(
                    """SELECT i.id FROM items i
                        WHERE (i.identity_state='unknown' OR i.name LIKE 'Unidentified part (%')
                          AND EXISTS (SELECT 1 FROM photos p WHERE p.item_id=i.id)""")]
                c.close()
                for iid in ids:
                    r = _auto_name(iid)
                    print("auto-name sweep %s: %s" % (iid, r.get("name") or r.get("note")),
                          flush=True)
            except Exception as e:
                print("auto-name sweep failed: %s: %s" % (type(e).__name__, e), flush=True)
            finally:
                _close_thread_conns()
            time.sleep(every_s)
    threading.Thread(target=loop, daemon=True).start()


def api_name_proposals(q):
    """Open better-name suggestions for parts already on the shelf."""
    _ensure_naming_schema()
    c = con()
    rows = c.execute("""SELECT p.item_id, i.name AS current, p.name AS proposed, p.why,
                               p.confidence, p.made_at, p.mpn, p.manufacturer, p.category,
                               p.keywords
                          FROM name_proposals p JOIN items i ON i.id = p.item_id
                         WHERE p.state = 'open' ORDER BY i.name""").fetchall()
    c.close()
    return {"count": len(rows), "proposals": [dict(r) for r in rows]}


def api_name_proposal(body):
    """Accept (rename, through the audited item_update path) or dismiss one proposal."""
    _ensure_naming_schema()
    iid = (body.get("item_id") or "").strip()
    action = body.get("action")
    if action not in ("accept", "dismiss"):
        return {"ok": False, "error": "action must be accept or dismiss"}
    c = con()
    p = c.execute("SELECT name FROM name_proposals WHERE item_id=? AND state='open'",
                  (iid,)).fetchone()
    c.close()
    if not p:
        return {"ok": False, "error": "no open proposal for that part"}
    if action == "accept":
        name = (body.get("name") or p["name"]).strip()   # the operator may edit it first
        c = con()
        pr = c.execute("SELECT mpn, manufacturer, category, keywords FROM name_proposals "
                       "WHERE item_id=?", (iid,)).fetchone()
        up = _ident_updates(c, iid, {"mpn": pr["mpn"], "manufacturer": pr["manufacturer"],
                                     "category": pr["category"],
                                     "keywords": json.loads(pr["keywords"] or "[]")})
        c.close()
        r = api_item_update({"item_id": iid, "name": name, "actor": body.get("actor"), **up})
        if not r.get("ok"):
            return r
    c = con()
    with c:
        c.execute("UPDATE name_proposals SET state=? WHERE item_id=?",
                  ("accepted" if action == "accept" else "dismissed", iid))
    c.close()
    return {"ok": True, "item_id": iid, "action": action}


# The printer's address is a setting (Settings > Label printer): a networked Zebra, or a USB
# printer behind a raw-9100 forwarder.


def api_print(body):
    """Print a drawer label on demand.

    NOT automatic on stow: you re-stow, fix a typo, correct a quantity, and every one of
    those would spit a label. Printing is a decision you make once a drawer has settled.

    Honest about what it can and cannot know: this reports BYTES ACCEPTED by the
    forwarder. A socket that accepts is not a label — only your eyes confirm paper came
    out, and the forwarder's own log is the next best evidence.
    """
    import socket, sys
    ref = (body.get("bin") or "").strip()
    if ref.upper().startswith("CKB:"):
        ref = ref[4:]
    c = con()
    row = c.execute("SELECT id, label, location, contents_hint, parent_bin_id, size_class "
                    "FROM bins WHERE id=?", (ref,)).fetchone()
    if not row:
        return {"ok": False, "error": f"no such location {ref!r}"}

    # A cabinet is anything that other bins call their parent. Asked of the DATA, not of
    # the id's shape: "C1" has no dash and "S1-A" does, and both are containers.
    kids = c.execute("SELECT COUNT(*) n FROM bins WHERE parent_bin_id=? "
                     "AND COALESCE(size_class,'')<>?", (ref, COMPARTMENT)).fetchone()["n"]
    is_cabinet = kids > 0
    parts = [] if is_cabinet else _compartments(c, ref)

    hint = row["contents_hint"]
    title = None     # the big top line, when it should say more than the id
    omitted = []
    if is_cabinet and not hint:
        # What the UNIT is. Its parts live in its drawers, so the contents query below
        # would find nothing and print a bare id.
        #
        # The label alone, in the normal case: "Wall cabinet, 26-drawer" already states the
        # size, and appending "· 26 drawers" both repeats it and overflows the two lines
        # the renderer allows — which it clips in silence.
        label = (row["label"] or "").strip()
        if not label or label == row["id"]:
            # No real label: the count is all we have to say, so say it correctly.
            noun = "shelf" if kids == 1 else "shelves"
            if not str(row["size_class"] or "").startswith("shelf"):
                noun = "drawer" if kids == 1 else "drawers"
            hint = "%d %s" % (kids, noun)
        else:
            # The label alone. On a 1.5x0.5 tag the hint gets two short lines, and the
            # count is what overflowed every time -- "Bench shelf unit · 3 shelves"
            # printed as "Bench shelf unit · 3". Only append it when there is clearly
            # room, measured in characters against what two lines hold at this size.
            noun = "drawer" if kids == 1 else "drawers"
            if str(row["size_class"] or "").startswith("shelf") or "shelf" in label.lower():
                noun = "shelf" if kids == 1 else "shelves"
            already = re.search(r"\d+\s*-?\s*(drawer|shelf|shelves|bin)", label, re.I)
            extra = " · %d %s" % (kids, noun)
            hint = label if (already or len(label) + len(extra) > 22) else label + extra
    elif not hint and parts:
        # A divided drawer, one tag for all of it: each compartment that holds something
        # says so by its letter, "F: ... / B: ..." (or "2: ..." for sections). Letters, not
        # "Back:": a small line holds ~13 characters, and "Back: SunnySky" pushed the part
        # number off the tag. A compartment's own tag (print it by its id, e.g. C8-32-B)
        # says "C8-32 BACK" in its big line and names only what is in that compartment.
        found = []
        for p in parts + [{"id": ref, "name": "rest", "code": ""}]:
            n = c.execute("""SELECT i.name FROM stock s JOIN items i ON i.id=s.item_id
                             WHERE s.bin_id=? ORDER BY s.qty DESC""", (p["id"],)).fetchall()
            if n:
                found.append((p["code"] or "rest", [r["name"] for r in n]))
        lim = 24 if len(found) > 1 else 40
        bits = []
        for tag, names in found[:2]:
            first = names[0]
            short = first if len(first) <= lim else (first[:lim].rsplit(" ", 1)[0]
                                                    if " " in first[:lim] else first[:lim])
            bits.append(f"{tag}: {short}")
            if short != first:
                omitted.append("shortened: " + first)
            if len(names) > 1:
                omitted.append(f"{len(names) - 1} more in {tag} ({'; '.join(names[1:])})")
        for tag, names in found[2:]:
            omitted.append(f"{tag}: {'; '.join(names)}")
        # One line per part when two hold something (the renderer reads "\n" as a hard
        # break); one part gets both lines.
        hint = "\n".join(bits) or "empty · dividers: " + ", ".join(p["name"] for p in parts)
    elif not hint:
        # A drawer: label it with what is actually inside it right now.
        #
        # A compartment's own tag says WHICH part it is in its big top line -- "C8-32
        # BACK" -- or it reads exactly like the drawer's tag with "-B" on the end
        # (operator, 2026-12-27: "it should be front and back with the actual part").
        # Not "Back:" in the small lines: those hold ~13 characters each, and "Back:"
        # pushed the part number off the tag. The QR still carries the compartment's id.
        if row["size_class"] == COMPARTMENT and row["parent_bin_id"]:
            me = [p for p in _compartments(c, row["parent_bin_id"]) if p["id"] == ref]
            if me:
                code = me[0]["code"]
                title = "%s %s" % (row["parent_bin_id"],
                                   "#" + code if code.isdigit() else me[0]["name"].upper())
        names = [r["name"] for r in c.execute(
            """SELECT i.name FROM stock s JOIN items i ON i.id=s.item_id
               WHERE s.bin_id=? ORDER BY s.qty DESC""", (ref,)).fetchall()]
        # Shorten at a WORD boundary. A hard 28-character cut printed "IPEX/U.FL pigt" and
        # "charging modul" on real drawers -- a half word reads as a typo on the cabinet.
        def _short(n, k=28):
            if len(n) <= k:
                return n
            cut = n[:k]
            sp = cut.rfind(" ")
            return cut[:sp].rstrip(" ,/-") if sp >= k // 2 else cut
        # One part gets both lines of the tag; two parts share them.
        lim = 28 if len(names) > 1 else 44
        hint = " / ".join(_short(n, lim) for n in names[:2]) if names else None
        if title and not hint:
            hint = "empty"
        # The tag holds two names of up to 28 characters. That limit is fine; hiding it
        # is not -- a drawer of three parts printed as if it held two, and the reply said
        # nothing was clipped. Say what was left off, into the same field the UI reports.
        if len(names) > 2:
            omitted.append("%d more part%s in the drawer (%s)" % (
                len(names) - 2, "" if len(names) == 3 else "s", "; ".join(names[2:])))
        omitted += ["shortened: " + n for n in names[:2] if _short(n, lim) != n]

    sys.path.insert(0, str(HERE))
    try:
        import zebra_labels as Z
        img = Z.render(ref, hint, body.get("size") or Z.DEFAULT_SIZE, title=title)
        payload = Z.to_zpl(img) if (body.get("lang") or "zpl") == "zpl" else Z.to_epl(img)
        # What did not make it onto the tag: the renderer's overflow plus anything this
        # function left out before the renderer ever saw it. None only when nothing was.
        clipped = "; ".join(x for x in [getattr(img, "clipped", None)] + omitted if x) or None
    except Exception as e:
        return {"ok": False, "error": f"could not render: {type(e).__name__}: {e}"}

    # The printer's address is CONFIGURATION, not request input. Taking it from the body
    # let any token holder point raw socket writes at any host the server can reach.
    host, port = S.get("printer_host"), S.get("printer_port")

    # Render and report WITHOUT burning a label. Checking what a tag will say used to mean
    # printing one; two came off the roll proving this endpoint worked. A preview is the
    # cheap half and there was no way to ask for it.
    if body.get("dry_run"):
        return {"ok": True, "bin": ref, "title": title or ref, "hint": hint, "bytes": len(payload),
                "kind": "cabinet" if is_cabinet else "drawer",
                "clipped": clipped,
                "dry_run": True, "sent_to": None,
                "caveat": "NOTHING WAS PRINTED — this is what the tag would say"}
    if not host:
        return {"ok": False, "error": "no label printer set up — add its address in Settings",
                "hint": hint, "clipped": clipped}
    try:
        s = socket.create_connection((host, port), timeout=10)
        s.sendall(payload)
        s.close()
    except Exception as e:
        return {"ok": False, "error": f"printer unreachable at {host}:{port} "
                                      f"({type(e).__name__})"}

    # DELIBERATELY NOT CACHED. Writing the derived hint back into contents_hint made the
    # first print permanent: the drawer's contents changed, the stored label did not, and
    # the printer and the app disagreed for weeks without either being wrong. Deriving it
    # fresh costs one indexed query. contents_hint now means only "a label the operator
    # chose", and nothing in this path writes it.
    c.execute("""INSERT INTO events (ts, kind, bin_id, actor, detail)
                 VALUES (?, 'label_print', ?, ?, ?)""",
              (now(), ref, actor_of(body), f"{len(payload)}B -> {host}:{port}"))
    c.commit()
    return {"ok": True, "bin": ref, "title": title or ref, "hint": hint, "bytes": len(payload),
            "kind": "cabinet" if is_cabinet else "drawer",
            # What the renderer had to drop to make it fit. The UI reports this; without
            # it being returned, that message could never fire and the tag would go to
            # the roll shorter than what was asked for, silently.
            "clipped": clipped,
            "sent_to": f"{host}:{port}",
            "caveat": "bytes accepted by the forwarder — check a label actually came out"}


def api_items(q):
    """Everything on the shelf, newest first, filterable. The browse half of the app."""
    term = (q.get("q") or [""])[0].strip()
    limit = min(int((q.get("limit") or ["60"])[0]), 200)
    # The receiving queue: things that exist but have nowhere to live yet. This is the
    # other way into the same join -- instead of scanning a part and picking a drawer,
    # open a drawer and pick from what is waiting. A part with no bin is not lost, it is
    # UNPLACED, and it needs a screen that says so.
    # Three placement states, and only ONE of them is a to-do list:
    #   unbinned=1  the QUEUE — no bin, not acknowledged. Needs a decision.
    #   loose=1     acknowledged as living outside a drawer. Real stock, not a task.
    # Anything with a bin is neither. `loose` is why acknowledging something can remove
    # it from the queue without inventing a location for it.
    unbinned = (q.get("unbinned") or ["0"])[0] == "1"
    loose = (q.get("loose") or ["0"])[0] == "1"
    category = (q.get("category") or [""])[0].strip()
    uncategorised = (q.get("uncategorised") or ["0"])[0] == "1"
    c = con()
    clauses, args = [], []
    if term:
        # The same matcher the MCP tools use (tools.item_match_sql), so the phone and a
        # chat session asking "do we have one?" can never disagree about what matches.
        import tools as _tools
        w, a = _tools.item_match_sql(term, "i")
        if w:
            clauses.append(w)
            args += a
    if category:
        clauses.append("i.category = ?")
        args.append(category)
    if uncategorised:
        clauses.append("(i.category IS NULL OR i.category = '')")
    if unbinned:
        clauses.append("i.no_bin_ack = 0 AND NOT EXISTS (SELECT 1 FROM stock s "
                       "WHERE s.item_id = i.id AND s.bin_id IS NOT NULL)")
    if loose:
        clauses.append("i.no_bin_ack = 1 AND NOT EXISTS (SELECT 1 FROM stock s "
                       "WHERE s.item_id = i.id AND s.bin_id IS NOT NULL)")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = c.execute(f"""
        SELECT i.id, i.name, i.mpn, i.ck_qr, i.identity_state, i.image_path,
               i.no_bin_ack, i.stow_hint, i.category,
               (SELECT GROUP_CONCAT(s.bin_id || ':' || CAST(s.qty AS INT), ', ')
                  FROM stock s WHERE s.item_id = i.id AND s.bin_id IS NOT NULL) AS where_,
               (SELECT COALESCE(SUM(s.qty),0) FROM stock s WHERE s.item_id = i.id) AS qty,
               (SELECT COALESCE(SUM(a.qty),0) FROM allocations a
                 WHERE a.item_id = i.id AND a.state = 'reserved') AS reserved,
               (SELECT COUNT(*) FROM photos p WHERE p.item_id = i.id) AS photos,
               -- Photo FILES are named by PHOTO id, not item id. The list was building
               -- its thumbnail as /photos/<item id>.jpg, which 404s for every row --
               -- and an onerror handler hid the failure, so the thumbnails simply never
               -- appeared and never complained. Hand the UI the real id.
               (SELECT p.id FROM photos p WHERE p.item_id = i.id
                 ORDER BY p.captured_at DESC LIMIT 1) AS thumb_id,
               (SELECT MAX(e.ts) FROM events e WHERE e.item_id = i.id) AS touched
        FROM items i {where}
        ORDER BY touched DESC NULLS LAST, i.rowid DESC LIMIT ?""",
        args + [limit]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["placement"] = ("binned" if r["where_"] else
                          "loose" if r["no_bin_ack"] else "queue")
        out.append(d)
    # BOUGHT BUT NOT STOWED. When a search of the shelf matches nothing, the
    # honest answer is not "nothing" -- 4,339 purchase lines sit against 8 stock
    # rows, so the usual reason a part is missing here is that it was never
    # stowed, not that it was never owned. Count the purchases so the UI can say
    # which of those two it is. Cancelled lines are excluded: a kit that never
    # arrived is not something you own.
    matching_purchases = 0
    if term and not out:
        matching_purchases = c.execute(
            """SELECT COUNT(DISTINCT l.id) FROM order_lines l
                 JOIN orders o ON o.id = l.order_id
                 LEFT JOIN staging_records sr
                        ON sr.order_no IS o.order_no AND sr.mpn IS l.mpn_text
                WHERE o.checked_out = 1 AND COALESCE(l.line_state,'') != 'cancelled'
                  AND (COALESCE(l.mpn_text,'') LIKE ?
                       OR COALESCE(sr.description_raw,'') LIKE ?)""",
            (f"%{term}%", f"%{term}%")).fetchone()[0]
    return {"q": term, "count": len(out), "unbinned": unbinned, "loose": loose,
            "purchases_matching": matching_purchases, "items": out}


def api_item_update(body):
    # EVERY EXIT RELEASES THE DATABASE. The refusals below (needs_bin, needs_source, a
    # quantity that is not a number) return after earlier fields may already have been
    # written -- and an uncommitted write on an abandoned connection holds the WRITE LOCK
    # until the garbage collector happens to reclaim it. Measured: after one refused
    # update, the next stow failed "database is locked". Rolling back also makes a refusal
    # all-or-nothing: a rename sent with a refused count no longer half-applies.
    c = con()
    try:
        return _item_update(c, body)
    finally:
        try:
            c.rollback()      # a no-op after commit
        finally:
            c.close()


def _item_update(c, body):
    """Correct a name, quantity or location. Every change writes an audit event.

    Quantity is SET, not adjusted — the operator is looking at the drawer, so what they
    type is ground truth and the count becomes `exact`. A move relocates existing stock
    rather than creating a second row, otherwise correcting a mis-filed part would leave
    a phantom behind in the old drawer.
    """
    iid = (body.get("item_id") or "").strip()
    row = c.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
    if not row:
        return {"ok": False, "error": "no such item"}

    changed = []
    if "name" in body and (body["name"] or "").strip() and body["name"].strip() != row["name"]:
        c.execute("UPDATE items SET name=?, identity_state='confirmed', "
                  "identity_source='operator', confirmed_at=? WHERE id=?",
                  (body["name"].strip(), now(), iid))
        changed.append("name")
    elif body.get("confirm_name") and row["identity_state"] != "confirmed":
        # "The guessed name is right." Before this, a probable name could only be confirmed
        # by CHANGING it, so a correct guess stayed a guess forever (40 parts, 2026-12-25).
        c.execute("UPDATE items SET identity_state='confirmed', identity_source='operator', "
                  "confirmed_at=? WHERE id=?", (now(), iid))
        changed.append("name confirmed")
    if "mpn" in body:
        c.execute("UPDATE items SET mpn=? WHERE id=?", ((body["mpn"] or "").strip() or None, iid))
        changed.append("mpn")
    if "category" in body:
        c.execute("UPDATE items SET category=? WHERE id=?",
                  ((body["category"] or "").strip() or None, iid))
        changed.append("category")
    if "manufacturer" in body:
        c.execute("UPDATE items SET manufacturer=? WHERE id=?",
                  ((body["manufacturer"] or "").strip() or None, iid))
        changed.append("manufacturer")
    # What it is, in a sentence or two plus printed specs -- written from the photos by the
    # naming service (tools/enrich_descriptions.py) or typed by the operator.
    if "ai_blurb" in body:
        c.execute("UPDATE items SET ai_blurb=? WHERE id=?",
                  ((body["ai_blurb"] or "").strip() or None, iid))
        changed.append("ai_blurb")
    # Search keywords live in items.description (unused until now): comma-separated terms
    # that tools.item_match_sql searches, so "time of flight" finds the VL53L0X.
    if "keywords" in body:
        c.execute("UPDATE items SET description=? WHERE id=?",
                  ((body["keywords"] or "").strip() or None, iid))
        changed.append("keywords")

    if "bin" in body:
        newbin = (body["bin"] or "").strip() or None
        if newbin and not c.execute("SELECT 1 FROM bins WHERE id=?", (newbin,)).fetchone():
            return {"ok": False, "error": f"no such drawer {newbin}"}
        rows = c.execute("SELECT id, bin_id, qty FROM stock WHERE item_id=?",
                         (iid,)).fetchall()
        already = next((r for r in rows if r["bin_id"] == newbin), None) if newbin else None
        if already:
            # Already there. The caller is naming the drawer (usually to count it), not
            # asking for a move -- and relocating a row onto itself violates
            # UNIQUE(item_id, bin_id), which is how this surfaced.
            pass
        elif len(rows) > 1:
            # Half-moving is worse than refusing: the old code relocated the largest row
            # and left the others where they were, then reported success.
            where = ", ".join("%s x%g" % (r["bin_id"] or "unbinned", r["qty"]) for r in rows)
            return {"ok": False,
                    "error": "this part is in %d drawers (%s) — move one at a time by "
                             "naming the drawer it is leaving" % (len(rows), where),
                    "needs_source": True,
                    "locations": [{"bin": r["bin_id"], "qty": r["qty"]} for r in rows]}
        elif rows:
            cur = rows[0]
            c.execute("UPDATE stock SET bin_id=? WHERE id=?", (newbin, cur["id"]))
            c.execute("""INSERT INTO events (ts, kind, item_id, bin_id, actor, detail)
                         VALUES (?, 'move', ?, ?, ?, ?)""",
                      (now(), iid, newbin, actor_of(body), f"from {cur['bin_id']}"))
        else:
            c.execute("INSERT INTO stock (item_id, bin_id, qty, count_method, last_counted_at) "
                      "VALUES (?,?,0,'exact',?)", (iid, newbin, now()))
        changed.append("bin")

    # Acknowledging "this lives outside a drawer" is a real inventory fact, not a
    # dismissal: it takes the part off the queue while leaving it fully bin-able later.
    # Putting it IN a drawer clears the flag automatically -- a binned part cannot also
    # be loose, and leaving the flag set would hide it from the queue if it ever came
    # back out.
    if "no_bin" in body:
        ack = 1 if body["no_bin"] else 0
        c.execute("UPDATE items SET no_bin_ack=? WHERE id=?", (ack, iid))
        c.execute("""INSERT INTO events (ts, kind, item_id, actor, detail)
                     VALUES (?, 'ack', ?, ?, ?)""",
                  (now(), iid, actor_of(body),
                   "stored outside a drawer" if ack else "back on the queue"))
        changed.append("no_bin_ack")
    if "stow_hint" in body:
        c.execute("UPDATE items SET stow_hint=? WHERE id=?",
                  ((body["stow_hint"] or "").strip() or None, iid))
        changed.append("stow_hint")
    if body.get("bin"):
        c.execute("UPDATE items SET no_bin_ack=0 WHERE id=?", (iid,))

    if "qty" in body and body["qty"] is not None:
        try:
            newq = float(body["qty"])
        except (TypeError, ValueError):
            return {"ok": False, "error": f"quantity {body['qty']!r} is not a number"}
        if newq < 0 or newq != newq:
            return {"ok": False, "error": "a drawer cannot hold less than nothing"}
        rows = c.execute("SELECT id, qty, bin_id FROM stock WHERE item_id=?",
                         (iid,)).fetchall()
        # A quantity belongs to a DRAWER, not to a part. When a part is in several
        # drawers the caller must say which one, or the number is meaningless and the
        # old behaviour silently inflated the total on every save.
        target = None
        want_bin = (body.get("bin") or "").strip() or None
        if want_bin:
            target = next((r for r in rows if r["bin_id"] == want_bin), None)
        elif body.get("unbinned"):
            # The "no drawer" row of a part that is ALSO in drawers. It has no bin id to
            # name, so without this the per-drawer control for it was refused every time.
            target = next((r for r in rows if r["bin_id"] is None), None)
        elif len(rows) == 1:
            target = rows[0]
        elif len(rows) > 1:
            where = ", ".join("%s x%g" % (r["bin_id"] or "unbinned", r["qty"]) for r in rows)
            return {"ok": False,
                    "error": "this part is in %d drawers (%s) — say which drawer the "
                             "count is for, or the total would be wrong"
                             % (len(rows), where),
                    "needs_bin": True,
                    "locations": [{"bin": r["bin_id"], "qty": r["qty"]} for r in rows]}

        if target:
            c.execute("UPDATE stock SET qty=?, count_method='exact', last_counted_at=? "
                      "WHERE id=?", (newq, now(), target["id"]))
            delta = newq - target["qty"]
        else:
            c.execute("INSERT INTO stock (item_id, bin_id, qty, count_method, "
                      "last_counted_at) VALUES (?,?,?, 'exact', ?)",
                      (iid, want_bin, newq, now()))
            delta = newq
        # WHICH drawer was counted. Without bin_id the history said "count -2" for a part
        # in three drawers and nobody could tell which one changed.
        c.execute("""INSERT INTO events (ts, kind, item_id, bin_id, qty_delta, actor, detail)
                     VALUES (?, 'count', ?, ?, ?, ?, 'set by hand')""",
                  (now(), iid, target["bin_id"] if target else want_bin, delta,
                   actor_of(body)))
        changed.append("qty")

    # Text-field edits (name / mpn / category / stow_hint) previously wrote no audit event,
    # while bin, qty and ack all did — so the docstring's "every change writes an event" was
    # only true for some fields. Every mutation writes an event with an actor is a rule of
    # this system, so record one 'edit' event naming the text fields that changed.
    text_changed = [f for f in changed if f in ("name", "mpn", "category", "stow_hint",
                                                 "manufacturer", "keywords", "ai_blurb")]
    if text_changed:
        c.execute("""INSERT INTO events (ts, kind, item_id, actor, detail)
                     VALUES (?, 'edit', ?, ?, ?)""",
                  (now(), iid, actor_of(body), "changed " + ", ".join(text_changed)))

    c.commit()
    return {"ok": True, "item_id": iid, "changed": changed}


def api_item_delete(body):
    """Remove an item entirely. Stock, aliases and photos go with it; events do not.

    The audit trail deliberately survives — you should still be able to see that something
    was once here and was removed, otherwise a mistaken delete is invisible.
    """
    iid = (body.get("item_id") or "").strip()
    c = con()
    row = c.execute("SELECT name FROM items WHERE id=?", (iid,)).fetchone()
    if not row:
        return {"ok": False, "error": "no such item"}
    for p in c.execute("SELECT path FROM photos WHERE item_id=?", (iid,)).fetchall():
        try:
            pathlib.Path(p["path"]).unlink(missing_ok=True)
        except Exception:
            pass
    c.execute("DELETE FROM stock WHERE item_id=?", (iid,))
    c.execute("DELETE FROM aliases WHERE item_id=?", (iid,))
    c.execute("DELETE FROM photos WHERE item_id=?", (iid,))
    c.execute("DELETE FROM allocations WHERE item_id=?", (iid,))
    c.execute("""INSERT INTO events (ts, kind, actor, detail)
                 VALUES (?, 'delete', ?, ?)""", (now(), actor_of(body), f"{iid} {row['name']}"))

    # SIX tables reference items(id) WITHOUT an ON DELETE clause, so every one of them
    # BLOCKS a delete rather than merely outliving it. Only `events` was being handled,
    # which meant a part became permanently undeletable the moment it was linked to a
    # purchase or a BOM — and linking a purchase is the whole point of the pool. The
    # audit hit this immediately: FOREIGN KEY constraint failed, item left behind.
    #
    # Detached, not destroyed. A pool line, a BOM line and a staging record are HISTORY;
    # the thing on the shelf is gone but the record that it was bought, planned or
    # harvested is still true. product_bom.item_id is NOT NULL, so that row cannot be
    # detached and is removed instead.
    #
    # This introspects the schema rather than hardcoding a list, so a table added later
    # cannot silently reintroduce the same blockage.
    detached = {}
    for (table,) in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for fk in c.execute(f"PRAGMA foreign_key_list('{table}')").fetchall():
            if fk[2] != "items" or (fk[6] or "").upper() == "CASCADE":
                continue
            col = fk[3]
            notnull = [r for r in c.execute(f"PRAGMA table_info('{table}')")
                       if r[1] == col and r[3]]
            if notnull:
                n = c.execute(f"DELETE FROM {table} WHERE {col}=?", (iid,)).rowcount
                if n:
                    detached[table] = f"{n} removed"
            else:
                n = c.execute(f"UPDATE {table} SET {col}=NULL WHERE {col}=?",
                              (iid,)).rowcount
                if n:
                    detached[table] = f"{n} detached"
    # The id and name are already in the delete event's detail, so "this was here and was
    # removed" survives even though events.item_id is now NULL.
    c.execute("UPDATE events SET detail=COALESCE(detail,'') || ? "
              "WHERE kind='delete' AND detail LIKE ?", (f" [deleted item {iid}]", f"{iid}%"))
    c.execute("DELETE FROM items WHERE id=?", (iid,))
    c.commit()
    return {"ok": True, "deleted": iid, "name": row["name"], "history_kept": detached}


def api_purchases(q):
    """Search PAST PURCHASES — the pool, not the inventory.

    These are things bought, not things owned. Nothing here is stock and nothing here is
    an item; it is history you search when a physical object is in your hand and you want
    to know where it came from and what it cost. Linking one to a scan is a deliberate act
    (see api_link_purchase), never an inference.
    """
    term = (q.get("q") or [""])[0].strip()
    limit = min(int((q.get("limit") or ["25"])[0]), 100)
    unlinked_only = (q.get("unlinked") or ["0"])[0] == "1"
    # An empty box must show the pool, not an empty list. Returning nothing here made a
    # 4,000-line purchase history look like it had been wiped -- the operator opens the
    # view, sees zero, and reasonably concludes the migration ate everything. A search
    # with no term is a request to BROWSE, so answer it with the most recent purchases
    # and say which mode produced the rows.
    searching = len(term) >= 2
    c = con()
    where = ["1=1"]
    args = []
    if searching:
        # An Amazon line's mpn_text is often a bare code while the human-readable
        # words live in staging_records.description_raw. Searching only the
        # former means "BNC" misses jacks whose description says BNC and whose
        # part number does not.
        where.append("(l.mpn_text LIKE ? OR EXISTS (SELECT 1 FROM staging_records sr "
                     "WHERE sr.order_no IS o.order_no AND sr.mpn IS l.mpn_text "
                     "AND sr.description_raw LIKE ?))")
        args += [f"%{term}%", f"%{term}%"]
    if unlinked_only:
        where.append("l.item_id IS NULL")
    args.append(limit)
    rows = c.execute(f"""
        SELECT l.id, l.mpn_text AS what, l.qty, l.unit_cost, l.item_id,
               l.code, l.code_kind, l.line_state,
               -- The newest photo of the part this purchase is LINKED to. There is no
               -- other honest source: the Amazon harvest captured no image url, no
               -- product link and no ASIN, and Amazon's legacy /images/P/<asin>.jpg
               -- endpoint answers 200 with a 43-byte 1x1 transparent GIF -- checked on
               -- four real ASINs. NULL here means no picture exists, and the UI shows
               -- nothing rather than a placeholder, so a thumbnail always means something.
               (SELECT p.id FROM photos p WHERE p.item_id = l.item_id
                 ORDER BY p.captured_at DESC LIMIT 1) AS thumb_id,
               o.source, o.order_no, o.order_date, o.checked_out
        FROM order_lines l JOIN orders o ON o.id = l.order_id
        WHERE {" AND ".join(where)}
        ORDER BY o.checked_out DESC, o.order_date DESC LIMIT ?""",
        tuple(args)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # A cart is not a purchase. Saying "you bought this" about something abandoned at
        # checkout is phantom stock with nicer wording.
        # A cancelled order is not a purchase either. The operator was explicit:
        # "if it was canceled dont worry about it ... I only have one signal labs."
        d["status"] = ("cancelled - never arrived" if r["line_state"] == "cancelled"
                       else "purchased" if r["checked_out"] else "carted, never bought")
        d["counts_as_bought"] = bool(r["checked_out"]) and r["line_state"] != "cancelled"
        d["linked"] = bool(r["item_id"])
        d["line_total"] = (round((r["unit_cost"] or 0) * (r["qty"] or 0), 2)
                           if r["unit_cost"] is not None else None)
        d["url"], d["url_exact"] = _pool_link(r["code"], r["code_kind"],
                                              r["source"], r["what"])
        out.append(d)
    total = c.execute("SELECT COUNT(*) FROM order_lines").fetchone()[0]
    return {"q": term, "count": len(out), "purchases": out,
            "mode": "search" if searching else "recent",
            "pool_total": total}


def api_link_purchase(body):
    """Associate a past purchase line with something the operator just scanned.

    This is the join the operator described: the pool holds history, the scan holds
    reality, and a human decides they are the same thing. It copies price/date context
    onto nothing — the link IS the answer, and both sides keep their own provenance.
    """
    line_id = body.get("line_id")
    item_id = (body.get("item_id") or "").strip()
    c = con()
    ln = c.execute("SELECT l.id, l.item_id AS cur_item, l.mpn_text, l.code, l.code_kind, "
                   "o.order_no FROM order_lines l JOIN orders o ON o.id=l.order_id "
                   "WHERE l.id=?", (line_id,)).fetchone()
    if not ln:
        return {"ok": False, "error": "no such purchase line"}
    if not c.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
        return {"ok": False, "error": "no such item — scan and stow it first"}
    # DEFENSE IN DEPTH on the most consequential write in the system. The suggestions UI
    # only ever offers UNLINKED lines, but the endpoint itself must not silently steal a
    # purchase already tied to another item — that would move a price and a date onto the
    # wrong object and split it from its barcode alias. A deliberate correction can still
    # pass reassign=true; the default refuses and names the current owner.
    if ln["cur_item"] and ln["cur_item"] != item_id and not body.get("reassign"):
        owner = c.execute("SELECT name FROM items WHERE id=?", (ln["cur_item"],)).fetchone()
        return {"ok": False, "already_linked_to": ln["cur_item"],
                "error": "that purchase is already linked to %r — pass reassign to move it"
                         % (owner["name"] if owner else ln["cur_item"])}
    c.execute("UPDATE order_lines SET item_id=? WHERE id=?", (item_id, line_id))

    # TEACH THE SPINE. The operator has just confirmed, by hand, that this purchase IS the
    # object on the shelf -- which means the vendor's barcode on that purchase identifies
    # this item. Recording only the join left the barcode unknown, so the next scan of the
    # same part resolved to nothing and the system never improved: 5 aliases against 2,747
    # orders. Now every confirmation is permanent knowledge.
    #
    # Skipped, deliberately, when the code already belongs to a DIFFERENT item: two items
    # sharing one barcode is a corruption that resolves arbitrarily, and a wrong alias is
    # worse than a missing one.
    # The pool and the alias table use DIFFERENT vocabularies for the same thing: a pool
    # line says "asin", aliases.kind requires "amazon_asin". The CHECK constraint caught
    # it rather than storing a kind nothing would ever match on -- translate explicitly
    # instead of hoping the two stay in step.
    KIND_MAP = {"asin": "amazon_asin", "amazon_asin": "amazon_asin",
                "lcsc": "lcsc_pn", "lcsc_pn": "lcsc_pn",
                "mouser": "mouser_pn", "mouser_pn": "mouser_pn",
                "dk": "dk_pn", "dk_pn": "dk_pn",
                "mcmaster": "mcmaster_pn", "mcmaster_pn": "mcmaster_pn",
                "upc": "upc", "ean": "ean", "datamatrix_mpn": "datamatrix_mpn"}
    alias_added = None
    if ln["code"]:
        owner = c.execute("SELECT item_id FROM aliases WHERE value=? COLLATE NOCASE",
                          (ln["code"],)).fetchone()
        if owner is None:
            kind = KIND_MAP.get((ln["code_kind"] or "").lower())
            if kind:
                c.execute("INSERT INTO aliases (item_id, kind, value) VALUES (?,?,?)",
                          (item_id, kind, ln["code"]))
                alias_added = ln["code"]
            else:
                # An unmapped kind is reported, not coerced into 'upc'. A barcode filed
                # under the wrong kind is a lie the spine would carry forever.
                alias_added = "unmapped:%s" % ln["code_kind"]
        elif owner["item_id"] != item_id:
            alias_added = "conflict"
    c.execute("""INSERT INTO events (ts, kind, item_id, actor, detail)
                 VALUES (?, 'link', ?, ?, ?)""",
              (now(), item_id, actor_of(body),
               f"purchase line {line_id} ({ln['order_no']})"))
    c.commit()
    n = c.execute("SELECT COUNT(*) FROM order_lines WHERE item_id=?", (item_id,)).fetchone()[0]
    return {"ok": True, "item_id": item_id, "line_id": line_id,
            "purchase_history_lines": n,
            "learned_barcode": (alias_added
                                if alias_added and not str(alias_added).startswith(("conflict", "unmapped"))
                                else None),
            "note": ("that barcode is already on a different item — left alone rather "
                     "than pointing one code at two parts")
                    if alias_added == "conflict" else
                    ("this barcode will now resolve straight to this part"
                     if alias_added else None)}


def api_part(q):
    """Everything known about one part: what it is, where it is, what it cost, and a link
    back to where it came from.

    Cost comes from LINKED purchase lines, never a guess, and every figure says whether it
    was actually bought. A cart and a purchase are different facts; showing them as one
    number is how you end up trusting a price you never paid.
    """
    ref = (q.get("id") or q.get("ref") or [""])[0].strip()
    c = con()
    it = c.execute("SELECT * FROM items WHERE id=? OR ck_qr=? OR mpn=? "
                   "OR id IN (SELECT item_id FROM aliases WHERE value=?)",
                   (ref, ref, ref, ref)).fetchone()
    if not it:
        return {"ref": ref, "found": False}
    iid = it["id"]

    stock = [dict(r) for r in c.execute(
        "SELECT bin_id, qty, uom, count_method, last_counted_at FROM stock WHERE item_id=?",
        (iid,)).fetchall()]

    hist = []
    for r in c.execute(
            "SELECT l.id, l.qty, l.unit_cost, l.line_state, l.pack_qty, o.source, "
            "o.vendor_raw, o.order_no, o.order_date, o.checked_out "
            "FROM order_lines l JOIN orders o ON o.id = l.order_id "
            "WHERE l.item_id=? ORDER BY o.order_date DESC", (iid,)).fetchall():
        d = dict(r)
        d["status"] = ("cancelled - never arrived" if r["line_state"] == "cancelled"
                       else "purchased" if r["checked_out"] else "carted, never bought")
        d["counts_as_bought"] = bool(r["checked_out"]) and r["line_state"] != "cancelled"
        d["line_total"] = round((r["unit_cost"] or 0) * (r["qty"] or 0), 2)
        hist.append(d)

    bought = [h for h in hist if h["counts_as_bought"]]
    last = bought[0] if bought else None

    alloc = [dict(r) for r in c.execute(
        "SELECT a.id, a.qty, a.state, p.slug, p.name FROM allocations a "
        "JOIN projects p ON p.id = a.project_id WHERE a.item_id=? "
        "ORDER BY a.created_at DESC", (iid,)).fetchall()]

    photos = [{"id": r["id"], "url": "/photos/%s.jpg" % r["id"], "candidate": r["candidate"]}
              for r in c.execute("SELECT id, candidate FROM photos WHERE item_id=? "
                                 "ORDER BY captured_at DESC", (iid,)).fetchall()]

    links, _ = _reorder_for(c, iid, it["mpn"])
    return {"ref": ref, "found": True, "item_id": iid, "ck_qr": it["ck_qr"],
            "name": it["name"], "mpn": it["mpn"], "manufacturer": it["manufacturer"],
            "about": it["ai_blurb"], "category": it["category"],
            "keywords": it["description"],
            "package": it["package"], "value": it["value"],
            "identity_state": it["identity_state"], "datasheet": it["datasheet_url"],
            "stock": stock,
            "qty_total": sum(x["qty"] for x in stock) if stock else None,
            "purchase_history": hist,
            "times_bought": len(bought),
            "total_spent": round(sum(h["line_total"] for h in bought), 2),
            "last_paid": last["unit_cost"] if last else None,
            "last_bought_on": last["order_date"] if last else None,
            "last_vendor": (last["vendor_raw"] or last["source"]) if last else None,
            "buy_again": links, "projects": alloc, "photos": photos,
            "split": _T.reservation_split(c, iid)}


def api_assign(body):
    """Commit stock to a project, carrying what it cost.

    Refuses on an unknown quantity and on more than exists - an over-allocated drawer is a
    promise the shelf cannot keep. Cost comes from the last REAL purchase, so a project
    rollup reflects money actually spent rather than a list price nobody paid.
    """
    iid = (body.get("item_id") or "").strip()
    proj = (body.get("project") or "").strip()
    state = (body.get("state") or "reserved").strip()
    if state not in ("reserved", "consumed", "returned"):
        return {"ok": False, "error": "state must be reserved, consumed or returned"}
    if not proj:
        return {"ok": False, "error": "need a project"}
    c = con()
    it = c.execute("SELECT id, name FROM items WHERE id=? OR ck_qr=?", (iid, iid)).fetchone()
    if not it:
        return {"ok": False, "error": "no such item"}
    iid = it["id"]

    # A project is CHOSEN, not invented by a typo: an unknown name is refused unless the
    # caller explicitly asked for a new one (the app's "+ New project" option).
    p = c.execute("SELECT id, slug, name FROM projects WHERE slug=? OR name=? OR ck_project_id=?",
                  (proj, proj, proj)).fetchone()
    if not p and state == "reserved" and body.get("create_project"):
        pid = hashlib.sha1(("project|" + proj.lower()).encode()).hexdigest()[:26]
        c.execute("INSERT INTO projects (id, slug, name) VALUES (?,?,?)",
                  (pid, proj.lower().replace(" ", "-"), proj))
        p = c.execute("SELECT id, slug, name FROM projects WHERE id=?", (pid,)).fetchone()
    if not p:
        return {"ok": False, "error": "no project %r -- pick one from the list" % proj}

    if not c.execute("SELECT 1 FROM stock WHERE item_id=?", (iid,)).fetchone():
        return {"ok": False, "error": "quantity unknown for this part - count it before "
                                      "committing it to a project"}
    try:
        qty = float(body.get("qty") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "error": "qty must be a number"}
    if qty <= 0:
        return {"ok": False, "error": "qty must be positive"}

    split = _T.reservation_split(c, iid)
    held = sum(b["qty"] for b in split["by_project"] if b["slug"] == p["slug"])
    if state == "reserved" and qty > split["available"]:
        return {"ok": False,
                "error": "only %g available (%g on hand, %g already reserved)"
                         % (split["available"], split["on_hand"], split["reserved"])}
    if state == "returned" and held <= 0:
        return {"ok": False, "error": "nothing of this part is reserved for %s" % p["name"]}
    # Using parts for a project draws on ITS reservation plus what is free -- never on
    # stock another project is holding. Found by the test: using 3 for TALPEDO with 2 held
    # for it and none free took one of VEK's, leaving VEK a promise the shelf could not keep.
    if state == "consumed" and qty > held + (split["available"] or 0):
        return {"ok": False,
                "error": "only %g can be used for %s (%g reserved for it + %g available); "
                         "the rest is reserved for other projects -- release it there first"
                         % (held + (split["available"] or 0), p["name"], held,
                            split["available"] or 0)}

    cost = c.execute(
        "SELECT l.unit_cost FROM order_lines l JOIN orders o ON o.id=l.order_id "
        "WHERE l.item_id=? AND o.checked_out=1 AND l.line_state<>'cancelled' "
        "AND l.unit_cost IS NOT NULL ORDER BY o.order_date DESC LIMIT 1", (iid,)).fetchone()
    unit = cost["unit_cost"] if cost else None

    if state == "reserved":
        c.execute("INSERT INTO allocations (item_id, project_id, qty, state) VALUES (?,?,?,?)",
                  (iid, p["id"], qty, state))
    elif state == "returned":
        # RELEASE draws the reservation down. It used to add a 'returned' row beside it,
        # which nothing subtracted -- the stock stayed held for good.
        qty = _T.draw_down_reservation(c, iid, p["id"], min(qty, held), "returned")
    else:
        # USED ON THE PROJECT: out of stock, and out of what was held for it first; only
        # the part beyond the reservation gets a consumed row of its own.
        drawn = _T.draw_down_reservation(c, iid, p["id"], min(qty, held), "consumed")
        if qty - drawn > 0:
            c.execute("INSERT INTO allocations (item_id, project_id, qty, state, closed_at) "
                      "VALUES (?,?,?,?,?)", (iid, p["id"], qty - drawn, "consumed", now()))
        row = c.execute("SELECT id, qty FROM stock WHERE item_id=? AND qty>=? "
                        "ORDER BY qty DESC LIMIT 1", (iid, qty)).fetchone()
        if row:
            c.execute("UPDATE stock SET qty=qty-? WHERE id=?", (qty, row["id"]))
    c.execute("INSERT INTO events (ts, kind, item_id, project_id, qty_delta, "
              "price_at_time, actor, detail) VALUES (?,?,?,?,?,?,?,?)",
              (now(), "release" if state == "returned" else state, iid, p["id"], qty, unit,
               actor_of(body), it["name"][:60]))
    c.commit()
    after = _T.reservation_split(c, iid)
    return {"ok": True, "item": it["name"], "project": p["slug"], "project_name": p["name"],
            "qty": qty, "state": state, "unit_cost": unit,
            "value": round(unit * qty, 2) if unit is not None else None,
            "split": after,
            "note": None if unit is not None else
                    "no purchase price known yet - link this part to a purchase"}


def api_projects(_):
    """Every project, for the reserve picker. Chosen from, never typed."""
    c = con()
    return {"projects": [dict(r) for r in c.execute(
        "SELECT slug, name FROM projects ORDER BY name COLLATE NOCASE")]}


def api_project(q):
    """One project: what is committed to it, and what that cost."""
    slug = (q.get("slug") or q.get("project") or [""])[0].strip()
    c = con()
    p = c.execute("SELECT * FROM projects WHERE slug=? OR name=?", (slug, slug)).fetchone()
    if not p:
        return {"project": slug, "found": False}
    rows = c.execute(
        "SELECT a.qty, a.state, i.id, i.name, i.ck_qr, "
        "(SELECT l.unit_cost FROM order_lines l JOIN orders o ON o.id=l.order_id "
        " WHERE l.item_id=i.id AND o.checked_out=1 AND l.line_state<>'cancelled' "
        " AND l.unit_cost IS NOT NULL ORDER BY o.order_date DESC LIMIT 1) unit_cost, "
        "(SELECT GROUP_CONCAT(s.bin_id, ', ') FROM stock s "
        " WHERE s.item_id=i.id AND s.bin_id IS NOT NULL) where_ "
        "FROM allocations a JOIN items i ON i.id=a.item_id "
        "WHERE a.project_id=? AND a.state <> 'returned' ORDER BY a.created_at DESC", (p["id"],)).fetchall()
    out, total, unpriced = [], 0.0, 0
    for r in rows:
        d = dict(r)
        d["value"] = round((r["unit_cost"] or 0) * r["qty"], 2) if r["unit_cost"] else None
        if d["value"] is None:
            unpriced += 1
        else:
            total += d["value"]
        out.append(d)
    return {"project": p["slug"], "name": p["name"], "found": True, "lines": out,
            "committed_value": round(total, 2),
            "lines_without_a_known_price": unpriced,
            "note": "value counts only parts with a real purchase price; %d line(s) have "
                    "none and are excluded rather than guessed" % unpriced}


def api_attention(q):
    """What in the inventory is incomplete, as a worklist rather than a statistic.

    Every one of these was already true and invisible: 15 of 16 items had no purchase
    linked, 13 had no photo, 9 had no counted quantity. None of it was surfaced anywhere,
    so it could not be worked. A number in an audit is a fact; a list you can tap is a
    task.

    Deliberately NOT a quality score. Ranking parts by "completeness" invites filling
    fields to move a number, which is how an inventory acquires confident wrong data.
    Each entry says only what is missing and links to the one screen that fixes it.
    """
    which = (q.get("kind") or ["all"])[0].strip()
    c = con()
    cats = {
        "no_quantity": (
            "quantity never counted",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE NOT EXISTS (SELECT 1 FROM stock s WHERE s.item_id=i.id AND s.qty>0)"""),
        "no_bin": (
            "no drawer, and not filed as living outside one",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE i.no_bin_ack=0 AND NOT EXISTS
                 (SELECT 1 FROM stock s WHERE s.item_id=i.id AND s.bin_id IS NOT NULL)"""),
        "no_purchase": (
            "not linked to what you paid for it",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE NOT EXISTS (SELECT 1 FROM order_lines l WHERE l.item_id=i.id)"""),
        "no_photo": (
            "never photographed",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE NOT EXISTS (SELECT 1 FROM photos p WHERE p.item_id=i.id)"""),
        "unidentified": (
            "nothing knows what this is",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE i.identity_state='unknown' OR i.name LIKE 'Unidentified part%'"""),
        # 40 of 112 parts carry a name the vision/purchase pass PROPOSED and nobody looked
        # at (2026-12-25). Confirming one is a glance at the part; leaving it is how a wrong
        # name becomes the thing every search is matched against.
        "unconfirmed": (
            "name is a guess — check it and confirm",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE i.identity_state='probable'"""),
        "no_specs": (
            "no manufacturer, value or package — cannot be found by spec",
            """SELECT i.id, i.ck_qr, i.name FROM items i
               WHERE (i.manufacturer IS NULL OR i.manufacturer='')
                 AND (i.value IS NULL OR i.value='')
                 AND (i.package IS NULL OR i.package='')"""),
    }
    out, total = [], 0
    for key, (label, sql) in cats.items():
        rows = [dict(r) for r in c.execute(sql).fetchall()]
        total += len(rows)
        if which in ("all", key):
            out.append({"kind": key, "label": label, "count": len(rows),
                        "items": rows if which == key else rows[:6]})
    out.sort(key=lambda x: -x["count"])
    n_items = c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    return {"kind": which, "categories": out, "open_issues": total, "items_total": n_items,
            "note": "one part can appear in several lists; these are gaps, not a score"}


def api_suggest_project(q):
    """Which project a part is probably for, from the BOMs the chat sessions wrote.

    Delegates to tools.inv__suggest_project so the phone and the MCP surface judge a part
    by one set of rules. Read only; the operator confirms before anything is assigned.
    """
    text = (q.get("q") or q.get("text") or [""])[0].strip()
    if len(text) < 3:
        return {"query": text, "count": 0, "suggestions": []}
    import sys as _s
    _s.path.insert(0, str(HERE))
    import tools as _T
    return _T.inv__suggest_project(text, limit=1)


def api_suggest(q):
    """"Have I bought this before?" — the closest PAST PURCHASE to what is being stowed.

    Delegates to tools.inv__suggest_purchase rather than re-deriving the match here. That
    tool already refuses to offer a line that is cancelled, unpurchased or already linked
    to another part, and returns NOTHING below its similarity floor instead of a guess.
    A second implementation would be a second copy of those rules to keep in step, and
    this system already carries three behaviours for "move" from exactly that shortcut.
    """
    text = (q.get("q") or q.get("text") or [""])[0].strip()
    if len(text) < 3:
        return {"query": text, "count": 0, "suggestions": []}
    try:
        limit = min(int((q.get("limit") or ["1"])[0]), 10)
    except (TypeError, ValueError):
        limit = 1
    import sys as _s
    _s.path.insert(0, str(HERE))
    import tools as _T
    return _T.inv__suggest_purchase(text, limit=limit)


def api_fingerprint(_):
    """Content hashes of the tables that matter, so two deployments can be compared.

    Row COUNTS are not parity. The two boxes reported identical counts for hours while one
    carried bare part numbers and the other carried full descriptions -- same shape,
    different data, completely different search results. Hash the content instead.
    """
    c = con()
    out = {}
    for name, sql in (
        ("items", "SELECT ck_qr, name, no_bin_ack, COALESCE(stow_hint,'') FROM items"),
        ("stock", "SELECT item_id, COALESCE(bin_id,''), qty FROM stock"),
        ("pool", "SELECT COALESCE(mpn_text,''), qty, COALESCE(unit_cost,''), line_state "
                 "FROM order_lines"),
        ("bins", "SELECT id, COALESCE(grid_row,''), COALESCE(grid_col,'') FROM bins"),
        # photos was outside the fingerprint, so drift in it could not be seen by the
        # peer check -- and it HAD drifted between the two boxes.
        ("photos", "SELECT id, COALESCE(item_id,'') FROM photos"),
    ):
        rows = ["|".join("" if v is None else str(v) for v in r) for r in c.execute(sql)]
        joined = chr(10).join(sorted(rows))
        out[name] = [hashlib.sha256(joined.encode()).hexdigest()[:16], len(rows)]
    return out


def api_capacity(_):
    """When to buy more storage, not just how full things are.

    Reported per size class as well as per cabinet, because "80% full" across the whole
    workshop is useless if every free drawer is a large one and what you keep running out
    of is smalls. The class breakdown is what tells you WHICH cabinet to buy.
    """
    c = con()

    def band(pct):
        return "full" if pct >= 95 else "tight" if pct >= 85 else "filling" if pct >= 60 else "ok"

    rows = c.execute(
        """SELECT b.parent_bin_id AS cab, b.size_class,
                  COUNT(*) AS total,
                  SUM(CASE WHEN EXISTS (SELECT 1 FROM stock s WHERE s.bin_id = b.id
                                        OR s.bin_id IN (SELECT k.id FROM bins k
                                           WHERE k.parent_bin_id = b.id
                                             AND k.size_class = 'compartment'))
                           THEN 1 ELSE 0 END) AS used
           FROM bins b WHERE b.parent_bin_id IS NOT NULL
             AND COALESCE(b.size_class,'') <> 'compartment'
           GROUP BY b.parent_bin_id, b.size_class""").fetchall()

    cabs, classes = {}, {}
    for r in rows:
        cab = cabs.setdefault(r["cab"], {"used": 0, "total": 0})
        cab["used"] += r["used"] or 0
        cab["total"] += r["total"]
        k = classes.setdefault(r["size_class"], {"used": 0, "total": 0})
        k["used"] += r["used"] or 0
        k["total"] += r["total"]

    labels = {r["id"]: r["label"] for r in c.execute("SELECT id, label FROM bins").fetchall()}
    containers = []
    for cid, v in sorted(cabs.items()):
        pct = 100.0 * v["used"] / v["total"] if v["total"] else 0.0
        st = band(pct)
        containers.append({
            "id": cid, "label": labels.get(cid, cid), "used": v["used"], "total": v["total"],
            "free": v["total"] - v["used"], "pct": round(pct, 1), "status": st,
            "action": "order another of this cabinet" if st in ("full", "tight") else None})

    by_class = []
    for k, v in sorted(classes.items()):
        pct = 100.0 * v["used"] / v["total"] if v["total"] else 0.0
        by_class.append({"size_class": k, "used": v["used"], "total": v["total"],
                         "free": v["total"] - v["used"], "pct": round(pct, 1),
                         "status": band(pct)})

    # A reorder suggestion is only useful if it says WHAT to buy, so it resolves the
    # storage item back through the alias table to a real link — same path as any part.
    # The cabinet to buy is found from the design the drawer class belongs to: a class
    # from a 44-drawer design looks for a "44-drawer" cabinet among the parts you bought.
    designs = _designs(c)

    def _class_drawers(size_class):
        for d in designs:
            p = d["prefix"]
            if p != "custom" and (size_class == p or size_class.startswith(p + "-")):
                return _layout_counts(d["layout"])["drawers"]
        return None

    reorder = []
    for k in by_class:
        if k["status"] in ("full", "tight"):
            n = _class_drawers(k["size_class"])
            hit = c.execute(
                """SELECT i.id, i.name FROM items i WHERE i.name LIKE ?
                   ORDER BY LENGTH(i.name) LIMIT 1""", (f"%{n}-drawer%",)).fetchone() if n else None
            entry = {"size_class": k["size_class"], "free": k["free"], "pct": k["pct"],
                     "why": f"{k['pct']}% of {k['size_class']} locations are occupied"}
            if hit:
                links, _last = _reorder_for(c, hit["id"], None)
                entry["item"] = hit["name"]
                entry["reorder"] = links
            reorder.append(entry)

    tot_u = sum(v["used"] for v in cabs.values())
    tot_t = sum(v["total"] for v in cabs.values())
    pct = 100.0 * tot_u / tot_t if tot_t else 0.0
    return {"overall": {"used": tot_u, "total": tot_t, "free": tot_t - tot_u,
                        "pct": round(pct, 1), "status": band(pct)},
            "containers": containers, "by_size_class": by_class, "reorder": reorder}


def api_cert(_):
    return (HERE / "certs" / "server.crt").read_bytes()


# Read-only compute lives in the shared tool layer so the phone, the MCP agents and the
# web all get one implementation. This is the first step of collapsing the two read paths
# the audit flagged — new read features go through tools.py, not a second copy here.
import tools as _T


def api_value(_):
    return _T.inv__value()


def api_where_used(q):
    return _T.inv__where_used((q.get("id") or q.get("ref") or [""])[0].strip())


def api_categories(_):
    return _T.inv__categories()


def api_low_stock(_):
    return _T.inv__low_stock()


def api_suggest_purchase(q):
    text = (q.get("text") or q.get("q") or [""])[0].strip()
    return _T.inv__suggest_purchase(text)


def api_rebuild_usage(body):
    return _T.inv__rebuild_usage(lead_days=int(body.get("lead_days") or 14))


def api_recent_purchases(q):
    """Recent Amazon purchases not yet put away -- offered right after a scan that
    resolved to nothing. See tools.inv__recent_purchases."""
    g = lambda k, d=None: (q.get(k) or [d])[0]
    try:
        limit = max(1, min(int(g("limit", 8)), 30))
    except (TypeError, ValueError):
        limit = 8
    return _T.inv__recent_purchases(text=(g("q", "") or "").strip() or None,
                                    days=g("days", 45), limit=limit)


def api_use(body):
    """"I used N of these" — one tap from a scanned part (operator, 2026-12-25).

    Recording use was possible only through the project/reservation form, so it almost
    never happened (1 consume event in 30 days against 16 stock-ins): counts drifted, and
    the usage-learned reorder points had nothing to learn from. This is the short path.

    Same limits as inv__consume — never more than is on hand, never stock that another
    project has reserved — but it takes from the drawer you NAME first (the one you just
    pulled from), then the fullest of the rest, and it can span drawers instead of failing
    when no single drawer holds the whole amount. ONE consume event per use, so the usage
    rate counts uses, not drawers touched.
    """
    iid = (body.get("item_id") or "").strip()
    try:
        qty = float(body.get("qty"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "how many did you use?"}
    if qty <= 0 or qty != qty:
        return {"ok": False, "error": "the amount used must be more than 0"}
    pref = (body.get("bin") or "").strip().upper() or None
    c = con()
    try:
        it = c.execute("SELECT id, name FROM items WHERE id=?", (iid,)).fetchone()
        if not it:
            return {"ok": False, "error": "unknown part"}
        hit = _T.inv__check(iid)
        if not hit.get("qty_known"):
            return {"ok": False, "error": "this part was never counted — count it first"}
        if qty > (hit["qty_on_hand"] or 0):
            return {"ok": False, "error": "only %g on hand" % (hit["qty_on_hand"] or 0)}
        if qty > (hit["qty_available"] or 0):
            return {"ok": False, "error": "only %g free; the rest is reserved for a project — "
                    "record the use on that project instead" % (hit["qty_available"] or 0)}
        rows = c.execute("SELECT id, bin_id, qty FROM stock WHERE item_id=? AND qty>0 "
                         "ORDER BY (bin_id=?) DESC, qty DESC", (iid, pref)).fetchall()
        left, taken = qty, []
        for r in rows:
            if left <= 0:
                break
            t = min(left, r["qty"])
            c.execute("UPDATE stock SET qty=qty-? WHERE id=?", (t, r["id"]))
            taken.append((r["bin_id"] or "unbinned", t))
            left -= t
        if left > 1e-9:          # on-hand said yes but the rows disagree: write nothing
            c.rollback()
            return {"ok": False, "error": "stock rows do not add up — recount this part"}
        where = ", ".join("%s −%g" % t for t in taken)
        c.execute("""INSERT INTO events (ts, kind, item_id, bin_id, qty_delta, actor, detail)
                     VALUES (?,?,?,?,?,?,?)""",
                  (now(), "consume", iid, taken[0][0] if taken[0][0] != "unbinned" else None,
                   -qty, actor_of(body), ("used: " + where)[:300]))
        c.commit()
        after = _T.inv__check(iid)
        return {"ok": True, "used": qty, "from": where, "on_hand": after.get("qty_on_hand"),
                "name": it["name"]}
    finally:
        c.close()


def api_min_keep(body):
    """Set or clear the operator's own low-stock minimum for a part ("warn me at N or
    fewer"). Separate from the usage-learned reorder point — see tools.ensure_min_keep."""
    iid = (body.get("item_id") or "").strip()
    raw = body.get("min_keep")
    if raw in (None, ""):
        val = None
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return {"ok": False, "error": "the minimum must be a number"}
        if val < 0 or val != val:
            return {"ok": False, "error": "the minimum cannot be negative"}
    c = con()
    try:
        _T.ensure_min_keep(c)
        it = c.execute("SELECT id, name, min_keep FROM items WHERE id=?", (iid,)).fetchone()
        if not it:
            return {"ok": False, "error": "unknown part"}
        c.execute("UPDATE items SET min_keep=?, updated_at=? WHERE id=?", (val, now(), iid))
        c.execute("INSERT INTO events (ts, kind, item_id, actor, detail) VALUES (?,?,?,?,?)",
                  (now(), "edit", iid, actor_of(body),
                   "low-stock minimum %s -> %s" % (it["min_keep"], val)))
        c.commit()
        return {"ok": True, "item_id": iid, "min_keep": val}
    finally:
        c.close()


# ── CSV export ───────────────────────────────────────────────────────────────
# "Get my data out", as a user-facing button. Two shapes: a single human-useful parts
# sheet, and a zip of every table verbatim for a full backup. The one rule that matters:
# an UNKNOWN quantity exports BLANK, never 0 — a part with no stock row has never been
# counted, and writing 0 would be the exact lie the schema is built to avoid.
EXPORT_TABLES = ["items", "stock", "bins", "aliases", "orders", "order_lines", "projects",
                 "allocations", "boms", "bom_lines", "product_bom", "consumables",
                 "shipments", "usage", "cad_assets", "events", "photos", "staging_records"]

PARTS_EXPORT_COLS = ["ck_qr", "name", "mpn", "manufacturer", "category", "value", "package",
                     "identity", "qty_on_hand", "bins", "times_bought", "last_paid",
                     "last_bought_on", "last_vendor", "total_spent", "pack_qty",
                     "datasheet_url", "photos", "created_at"]


def _parts_export_rows(c):
    """One row per item: what it is, how many, where it lives, and what it last cost —
    the join the whole system exists for, flattened for a spreadsheet."""
    items = c.execute("""
        SELECT i.id, i.ck_qr, i.name, i.mpn, i.manufacturer, i.category, i.value, i.package,
               i.identity_state, i.datasheet_url, i.created_at,
               EXISTS(SELECT 1 FROM stock s WHERE s.item_id=i.id) AS has_stock,
               (SELECT COALESCE(SUM(s.qty),0) FROM stock s WHERE s.item_id=i.id) AS qty,
               (SELECT GROUP_CONCAT(s.bin_id || ':' || CAST(s.qty AS INT), ' ')
                  FROM stock s WHERE s.item_id=i.id AND s.bin_id IS NOT NULL) AS bins,
               (SELECT COUNT(*) FROM photos p WHERE p.item_id=i.id) AS photos
        FROM items i ORDER BY i.name COLLATE NOCASE""").fetchall()
    out = []
    for r in items:
        buys = c.execute(
            """SELECT l.unit_cost, l.qty, l.pack_qty, o.order_date, o.source, o.vendor_raw,
                      o.checked_out, l.line_state
                 FROM order_lines l JOIN orders o ON o.id=l.order_id
                WHERE l.item_id=? ORDER BY o.order_date DESC""", (r["id"],)).fetchall()
        real = [b for b in buys if b["checked_out"] and (b["line_state"] or "open") != "cancelled"]
        last = real[0] if real else None
        total = sum((b["unit_cost"] or 0) * (b["qty"] or 0)
                    for b in real if b["unit_cost"] is not None)
        out.append({
            "ck_qr": r["ck_qr"], "name": r["name"], "mpn": r["mpn"] or "",
            "manufacturer": r["manufacturer"] or "", "category": r["category"] or "",
            "value": r["value"] or "", "package": r["package"] or "",
            "identity": r["identity_state"],
            # UNKNOWN is blank, not 0 — the two are different facts.
            "qty_on_hand": (r["qty"] if r["has_stock"] else ""),
            "bins": r["bins"] or "",
            "times_bought": len(real),
            "last_paid": (last["unit_cost"] if last and last["unit_cost"] is not None else ""),
            "last_bought_on": (last["order_date"] if last else ""),
            "last_vendor": ((last["vendor_raw"] or last["source"]) if last else ""),
            "total_spent": (round(total, 2) if total else ""),
            "pack_qty": (last["pack_qty"] if last else ""),
            "datasheet_url": r["datasheet_url"] or "",
            "photos": r["photos"], "created_at": r["created_at"],
        })
    return out


def _csv_safe(v):
    # Neutralise spreadsheet formula injection: a cell that starts with = + - @ (or a
    # control char) can execute on open in Excel or Sheets, and item names come verbatim
    # from vendor text. Prefixing a single quote makes the cell inert without changing
    # what a human reads.
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def export_parts_csv():
    import io, csv
    c = con()
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=PARTS_EXPORT_COLS, extrasaction="ignore")
    w.writeheader()
    for row in _parts_export_rows(c):
        w.writerow({k: _csv_safe(v) for k, v in row.items()})
    return buf.getvalue()


def export_all_zip():
    import io, csv, zipfile
    c = con()
    # Enumerate EVERY real table from the schema, not a hand-kept list — a "full backup"
    # that quietly omits a table added later is the exact fail-quiet this is meant to
    # avoid. EXPORT_TABLES only sets a friendly ORDER; anything the schema has beyond it
    # is still exported, and anything the list names but the schema lacks is flagged.
    real = [r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name").fetchall()]
    ordered = [t for t in EXPORT_TABLES if t in real] + [t for t in real if t not in EXPORT_TABLES]
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("parts.csv", export_parts_csv())          # the human sheet first
        missing = [t for t in EXPORT_TABLES if t not in real]
        if missing:
            z.writestr("_MISSING_TABLES.txt",
                       "named in the export list but not in the database: " + ", ".join(missing))
        for t in ordered:                                    # then every table, verbatim
            try:
                cols = [d[1] for d in c.execute("PRAGMA table_info(%s)" % t).fetchall()]
                rows = c.execute("SELECT * FROM %s" % t).fetchall()
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(cols)
                for row in rows:
                    w.writerow([_csv_safe(row[cn]) for cn in cols])
                z.writestr(t + ".csv", buf.getvalue())
            except Exception as e:
                z.writestr(t + ".ERROR.txt", "%s: %s" % (type(e).__name__, e))
    return mem.getvalue()


# ─────────────────────────────────────────────────────────────── settings, requests, import

APP_VERSION = "1.0"


def api_settings_get(_):
    """What the Settings tab shows. Secrets come back as set / not set, never their value."""
    try:
        return {"ok": True, "settings": S.describe(), "install_id": S.install_id(),
                "default_relay": bool(S.DEFAULT_REQUEST_RELAY)}
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}


def api_settings_post(body):
    try:
        changed = S.update(body.get("values") or {}, body.get("clear") or [])
    except (ValueError, RuntimeError) as e:
        return {"ok": False, "error": str(e)}
    if changed:
        c = con()
        # Which settings changed, never their values: a key must not end up in the log.
        c.execute("INSERT INTO events (ts, kind, actor, detail) VALUES (?,?,?,?)",
                  (now(), "edit", actor_of(body), "settings changed: " + ", ".join(changed)))
        c.commit()
    return {"ok": True, "changed": changed, "settings": S.describe()}


def api_settings_test(body):
    """Check one connection WITHOUT side effects: no label is printed, no message sent."""
    what = (body.get("what") or "").strip()
    if what == "printer":
        host, port = S.get("printer_host"), S.get("printer_port")
        if not host:
            return {"ok": False, "error": "no printer address set"}
        try:
            socket.create_connection((host, port), timeout=6).close()
        except Exception as e:
            return {"ok": False, "error": f"cannot reach {host}:{port} ({type(e).__name__})"}
        return {"ok": True, "note": f"{host}:{port} accepts connections. Nothing was printed; "
                                    "print one drawer tag to be sure."}
    if what == "vision":
        how, target = _ai()
        if how is None:
            return {"ok": False, "error": target}
        try:
            if how == "helper":
                d = json.loads(urllib.request.urlopen(target + "/health", timeout=8).read())
                if not d.get("key_present"):
                    return {"ok": False, "error": "the helper answers but has no AI set up"}
                return {"ok": True, "note": "helper answers, model " + str(d.get("model"))}
            vs = target
            if vs.PROVIDER == "openai":
                hdr = {"Authorization": "Bearer " + vs.AI_KEY} if vs.AI_KEY else {}
                d = json.loads(urllib.request.urlopen(urllib.request.Request(
                    vs.AI_BASE + "/models", headers=hdr), timeout=12).read())
                names = [m.get("id") for m in d.get("data") or []]
                if names and vs.MODEL not in names and not any(
                        str(n).split(":")[0] == vs.MODEL for n in names):
                    return {"ok": False, "error": f"connected, but there is no model "
                            f"{vs.MODEL!r} (it has: {', '.join(map(str, names[:8]))})"}
                return {"ok": True, "note": f"connected; model {vs.MODEL}"}
            urllib.request.urlopen(urllib.request.Request(
                "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                headers={"x-goog-api-key": vs.API_KEY}), timeout=12).read()
            return {"ok": True, "note": "Google accepted the key"}
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": f"refused: HTTP {e.code}"}
        except Exception as e:
            return {"ok": False, "error": f"unreachable ({type(e).__name__})"}
    if what == "relay":
        url = S.get("request_relay_url")
        if not url:
            return {"ok": False, "error": "no request relay is set up yet"}
        try:
            d = json.loads(urllib.request.urlopen(url + "/health", timeout=8).read())
        except Exception as e:
            return {"ok": False, "error": f"relay unreachable ({type(e).__name__})"}
        return {"ok": bool(d.get("ok")), "note": "relay answers" if d.get("ok") else "",
                "error": None if d.get("ok") else "relay says it cannot send mail"}
    return {"ok": False, "error": "test what? printer, vision or relay"}


_REQ_TIMES = []
REQUEST_KINDS = ("api_access", "feature", "bug", "question", "other")


def api_request(body):
    """'Send a request': a feature idea, a bug, a question, or asking for API access.

    Goes to the request relay (Settings > Help and requests), which emails the maintainer.
    Nothing about this workshop is attached except the random install id and app version,
    plus whatever the person typed, including the reply address they chose to give.
    """
    import time
    kind = (body.get("kind") or "other").strip()
    if kind not in REQUEST_KINDS:
        return {"ok": False, "error": "kind must be one of " + ", ".join(REQUEST_KINDS)}
    msg = (body.get("message") or "").strip()
    if not 5 <= len(msg) <= 4000:
        return {"ok": False, "error": "write a message (5 to 4000 characters)"}
    reply_to = (body.get("reply_to") or "").strip()
    if reply_to and not re.match(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$", reply_to):
        return {"ok": False, "error": "that reply address does not look like an email"}
    url = S.get("request_relay_url")
    if not url:
        return {"ok": False, "error": "requests are not set up on this install yet: there is "
                                      "no relay address in Settings > Help and requests"}
    now_t = time.time()
    _REQ_TIMES[:] = [t for t in _REQ_TIMES if now_t - t < 3600]
    if len(_REQ_TIMES) >= 5:
        return {"ok": False, "error": "five requests in the last hour: try again later"}
    payload = {"kind": kind, "message": msg, "reply_to": reply_to or None,
               "name": (body.get("name") or "").strip()[:80] or None,
               "install_id": S.install_id(), "app_version": APP_VERSION}
    try:
        r = urllib.request.Request(url + "/request", data=json.dumps(payload).encode(),
                                   headers={"Content-Type": "application/json",
                                            "User-Agent": "ck-inventory/" + APP_VERSION})
        d = json.loads(urllib.request.urlopen(r, timeout=20).read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read()).get("error", "")
        except Exception:
            err = ""
        return {"ok": False, "error": f"the relay refused it (HTTP {e.code}) {err}".strip()}
    except Exception as e:
        return {"ok": False, "error": f"the relay could not be reached ({type(e).__name__}); "
                                      "nothing was sent"}
    if not d.get("ok"):
        return {"ok": False, "error": "the relay did not accept it: " + str(d.get("error"))}
    _REQ_TIMES.append(now_t)
    return {"ok": True, "ticket": d.get("ticket"),
            "note": "sent" + (" — the reply will go to " + reply_to if reply_to else
                              " — you gave no reply address, so no answer can come back")}


def api_import_amazon_csv(body):
    """Upload an Amazon order-history CSV; its purchases join the pool through the importer.

    Orders already on file are skipped, so a newer export that overlaps an older one only
    adds what is new. The importer's own gate still runs: if it fails, nothing is claimed.
    """
    import amazon_csv, subprocess, sys as _sys
    text = body.get("csv") or ""
    if not text.strip():
        return {"ok": False, "error": "the file was empty"}
    try:
        rows, report = amazon_csv.parse(text)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    c = con()
    known = {r[0] for r in c.execute("SELECT order_no FROM orders WHERE source='amazon' "
                                     "AND order_no IS NOT NULL")}
    fresh = [r for r in rows if r["order_no"] not in known]
    report["already_on_file_orders"] = len({r["order_no"] for r in rows} & known)
    report["new_lines"] = len(fresh)
    if body.get("dry_run") or not fresh:
        return {"ok": True, "dry_run": bool(body.get("dry_run")), **report,
                "note": "nothing new to import" if not fresh else "preview only"}
    staging = HERE.parent / "staging"
    staging.mkdir(exist_ok=True)
    out = staging / ("amazon_csv.%s.jsonl" % datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
    with out.open("w", encoding="utf-8") as f:
        for r in fresh:
            f.write(json.dumps(r) + "\n")
    before = c.execute("SELECT COUNT(*) FROM order_lines").fetchone()[0]
    p = subprocess.run([_sys.executable, "importer.py"], cwd=str(HERE),
                       capture_output=True, text=True, timeout=600)
    after = con().execute("SELECT COUNT(*) FROM order_lines").fetchone()[0]
    if p.returncode != 0:
        return {"ok": False, "error": "the importer's check failed; see detail",
                "detail": (p.stdout[-800:] + p.stderr[-800:]), **report}
    return {"ok": True, **report, "purchases_added": after - before,
            "note": "imported — new purchases show up when you scan or search"}


GET_ROUTES  = {"/api/bins": api_bins, "/api/lookup": api_lookup,
               "/api/value": api_value, "/api/where_used": api_where_used,
               "/api/categories": api_categories, "/api/low_stock": api_low_stock,
               "/api/suggest_purchase": api_suggest_purchase,
               "/api/recent": api_recent, "/api/stats": api_stats,
               "/api/search": api_search, "/api/photos": api_photos,
               "/api/drawer": api_drawer, "/api/locations": api_locations,
               "/api/capacity": api_capacity, "/api/fingerprint": api_fingerprint, "/api/suggest": api_suggest, "/api/suggest_project": api_suggest_project, "/api/project_bins": api_project_bins, "/api/projects": api_projects, "/api/models": api_models, "/api/library": api_library_get, "/api/places": api_places, "/api/settings": api_settings_get,"/api/attention": api_attention, "/api/map": api_map,
               "/api/pulse": api_pulse, "/api/purchases": api_purchases, "/api/identify": api_identify,
               "/api/item_photos": api_item_photos, "/api/items": api_items, "/api/part": api_part, "/api/project": api_project,
               "/api/name_proposals": api_name_proposals,
               "/api/recent_purchases": api_recent_purchases,
               "/api/storage_purchases": api_storage_purchases}
POST_ROUTES = {"/api/stow": api_stow, "/api/photo": api_photo,
               "/api/rebuild_usage": api_rebuild_usage,
               "/api/bin": api_add_bin, "/api/library": api_library_post,
               "/api/divide": api_divide, "/api/place": api_place, "/api/move": api_move, "/api/calibrate": api_calibrate,
               "/api/photo_delete": api_photo_delete, "/api/vision": api_vision, "/api/link_purchase": api_link_purchase,
               "/api/print": api_print, "/api/item_update": api_item_update,
               "/api/item_delete": api_item_delete, "/api/assign": api_assign,
               "/api/name": api_name, "/api/name_proposal": api_name_proposal,
               "/api/use": api_use, "/api/min_keep": api_min_keep,
               "/api/cabinet": api_add_cabinet, "/api/cabinet_layout": api_cabinet_layout, "/api/settings": api_settings_post,
               "/api/settings_test": api_settings_test, "/api/request": api_request,
               "/api/import_amazon_csv": api_import_amazon_csv}


class H(BaseHTTPRequestHandler):
    def _authed(self, u):
        """Header for API calls, ?k= for the first page load (the page then stores it).

        Compared with compare_digest so the check cannot be timed character by character.
        """
        import hmac
        if NO_AUTH or u.path in OPEN_PATHS or u.path.startswith(OPEN_PREFIXES):
            return True
        # Three ways in, because a phone uses all three at different moments:
        #   header  — the page's own fetch calls once it has the token
        #   ?k=     — the QR, first contact
        #   cookie  — a HOME-SCREEN launch, which starts with no JS state and no query
        # localStorage alone is not enough: an iOS standalone web app can get its own
        # storage jar, so a bookmark that relied on it would silently fail to authorise.
        got = (self.headers.get("X-CK-Token")
               or parse_qs(u.query).get("k", [""])[0]
               or self._cookie_token())
        return hmac.compare_digest(got or "", TOKEN)

    def _cookie_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "ck_tok":
                return v
        return ""

    def _deny(self):
        body = json.dumps({"error": "unauthorized",
                           "hint": "append ?k=<token> once, or send X-CK-Token"}).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, default=str).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        ck = getattr(self, "_set_cookie", None)
        if ck:
            self.send_header("Set-Cookie", ck)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if not self._authed(u):
            return self._deny()
        # A valid ?k= mints a long-lived cookie, so the QR needs scanning exactly once per
        # device and every later launch — reload, bookmark, home-screen icon — carries it.
        k = parse_qs(u.query).get("k", [""])[0]
        if k and k == TOKEN:
            self._set_cookie = ("ck_tok=%s; Max-Age=31536000; Path=/; SameSite=Lax" % TOKEN)
        if u.path == "/cert":
            body = (HERE / "certs" / "server.crt").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-x509-ca-cert")
            self.send_header("Content-Disposition", 'attachment; filename="ck-inventory.crt"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        # Data export — gated like everything else (not in OPEN_PATHS), so it is behind the
        # token. Streamed as a real download with a filename, which is why it is handled
        # here rather than through the JSON route table.
        if u.path in ("/api/export", "/api/export.zip"):
            import time as _t
            try:
                blob = export_all_zip()
            except Exception as e:
                return self._send(500, {"error": f"export failed: {type(e).__name__}: {e}"})
            fn = "ck-inventory-%s.zip" % _t.strftime("%Y%m%d")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % fn)
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(blob)
        if u.path == "/api/export.csv":
            import time as _t
            try:
                body = export_parts_csv().encode("utf-8-sig")   # BOM so Excel reads UTF-8
            except Exception as e:
                return self._send(500, {"error": f"export failed: {type(e).__name__}: {e}"})
            fn = "ck-inventory-parts-%s.csv" % _t.strftime("%Y%m%d")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % fn)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(body)
        if u.path in GET_ROUTES:
            try:
                return self._send(200, GET_ROUTES[u.path](parse_qs(u.query)))
            except Exception as e:
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        # A bin label scanned with the phone camera lands here. Redirect into the app
        # with ?bin= so the wall opens on that drawer. Carries no token: the cookie the
        # operator already has does the auth, and a label is public by nature.
        if u.path.startswith("/b/"):
            bid = u.path[3:].strip("/").upper()
            self.send_response(302)
            self.send_header("Location", "/?bin=" + quote(bid))
            self.end_headers()
            return

        if u.path.startswith("/photos/"):
            f = (PHOTOS / pathlib.Path(u.path).name).resolve()
            if not str(f).startswith(str(PHOTOS.resolve())) or not f.is_file():
                return self._send(404, {"error": "no such photo"})
            return self._send(200, f.read_bytes(), "image/jpeg")
        name = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
        f = (PWA / name).resolve()
        if not str(f).startswith(str(PWA.resolve())) or not f.is_file():
            return self._send(404, {"error": "not found"})
        if name == "index.html":
            # Stamp the build and the host into the page. "It isn't working" is otherwise
            # unanswerable: a phone showing a cached copy and a phone showing a real bug
            # look identical. Now the header says which build and which box, so a stale
            # home-screen app is visible in one glance instead of being argued about.
            import time as _t
            body = f.read_text(encoding="utf-8")
            build = _t.strftime("%m-%d %H:%M", _t.localtime(f.stat().st_mtime))
            body = (body.replace("{{BUILD}}", build)
                        .replace("{{HOST}}", socket.gethostname().split(".")[0]))
            if MIRROR:
                body = body.replace("<body>", (
                    '<body><div style="position:sticky;top:0;z-index:99;background:#b8860b;'
                    'color:#111;font:600 13px system-ui;padding:8px 12px;text-align:center">'
                    'READ-ONLY BACKUP COPY — refreshed from the main copy by a sync job. Nothing you '
                    'change here is saved.</div>'), 1)
            return self._send(200, body.encode("utf-8"), "text/html; charset=utf-8")
        self._send(200, f.read_bytes(),
                   mimetypes.guess_type(str(f))[0] or "application/octet-stream")

    def do_POST(self):
        u = urlparse(self.path)
        if not self._authed(u):
            return self._deny()
        if u.path not in POST_ROUTES:
            return self._send(404, {"error": "not found"})
        if MIRROR:
            self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))  # drain it
            # The mirror is overwritten by the next sync. A write accepted here would
            # vanish at the next sync with nothing to say it ever happened -- so refuse it,
            # loudly, while the request is still in front of the person making it.
            return self._send(503, {"ok": False, "mirror": True, "error":
                "This is the read-only backup copy, refreshed from the main copy. "
                "Nothing can be saved here — use the main app."})
        n = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(n) or "{}")
            return self._send(200, POST_ROUTES[u.path](body))
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def finish(self):
        # ONE FILE-DESCRIPTOR LEAK TOOK THE WHOLE SERVICE DOWN with "Too many open files".
        # This is a ThreadingHTTPServer — a NEW thread per request — and the shared tools
        # layer caches a SQLite connection in threading.local and never closes it. That is
        # correct for the single-threaded MCP server it was written for, but here every
        # request-thread left a connection (and its -wal/-shm handles) open until the
        # garbage collector caught up, and under steady polling it never did. The response
        # is already sent by the time finish() runs, so the connection is safe to close.
        _close_thread_conns()      # this app's own con() calls, same reason
        try:
            c = getattr(_T._local, "con", None)
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
                _T._local.con = None
        except Exception:
            pass
        try:
            super().finish()
        except Exception:
            pass

    def log_message(self, fmt, *a):
        # A one-line access log, so "it isn't working" can be answered with evidence about
        # whether the request ever arrived rather than by guessing at the client.
        # NEVER LOG THE QUERY STRING. ?k=<token> is a valid way in, so logging the raw
        # request line copied the one secret protecting this service into a world-readable
        # file sitting next to the 0600 token it came from -- and into Cloudflare's edge
        # logs and the phone's URL history with it. Found by review, 25 real leaked lines.
        try:
            import re as _re
            line = _re.sub(r"([?&]k=)[^\s&\"']+", r"\1<redacted>", fmt % a)
            with open(HERE / "access.log", "a", encoding="utf-8") as f:
                f.write("%s\t:%s\t%s\t%s\t%s\n" % (
                    now(), self.server.server_address[1], self.client_address[0],
                    (self.headers.get("User-Agent") or "?")[:90], line))
        except Exception:
            pass


if __name__ == "__main__":
    import sys, ssl
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8077
    # --no-auth is deliberately awkward and loud. It exists for a LAN-only bench box and
    # must never be used on anything Cloudflare can reach.
    globals()["NO_AUTH"] = NO_AUTH = "--no-auth" in sys.argv
    if NO_AUTH:
        print("!! RUNNING WITH NO AUTHENTICATION — LAN ONLY, NEVER BEHIND A PUBLIC URL",
              flush=True)
    # Threading, not plain HTTPServer: a single-threaded server serialises every request,
    # so one slow photo upload stalls the whole page — and a polling client would make it
    # permanent. Also required before anything holds a connection open.
    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    scheme = "http"
    # iOS will not hand the camera to a page that is not a secure context, and a LAN IP
    # over plain HTTP never is. A self-signed cert with the LAN IP in its SAN fixes that
    # once the phone trusts it — GET /cert downloads it for installation.
    crt, key = HERE / "certs" / "server.crt", HERE / "certs" / "server.key"
    if "--https" in sys.argv and crt.exists() and key.exists():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(crt, key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    print(f"CK Inventory bench server → {scheme}://0.0.0.0:{port}", flush=True)
    if scheme == "http":
        print("  camera will NOT work over http — restart with --https", flush=True)
    else:
        print(f"  install the cert on the phone first: http://<this-box>:{port - 1}/cert",
              flush=True)
    globals()["MIRROR"] = MIRROR = "--mirror" in sys.argv
    if MIRROR:
        # No schema changes and no background naming on a mirror: both WRITE, and a mirror
        # that writes no longer matches the snapshot it was given (the health check says so).
        print("  READ-ONLY MIRROR: writes refused; data comes from the hourly sync", flush=True)
    else:
        if not DB.exists():
            # First start of a new install: create the database from schema.sql.
            import importer
            importer.connect().close()
            print("  created a new, empty inventory database", flush=True)
        _ensure_bin_project_schema()
        _auto_name_sweep()
    srv.serve_forever()
