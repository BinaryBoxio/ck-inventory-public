"""CK Inventory — staging importer.

Loads harvested JSONL into staging_records, then triages into the real tables.

Non-negotiables, each enforced here AND in the schema so neither alone is load-bearing:
  * A cart never becomes stock.        (orders.checked_out + two CHECK constraints)
  * A mixed kit never expands.         (order_lines.stock_pieces generated column)
  * qty 0/None on `on_hand` is UNKNOWN, so it creates an item and NO stock row.
  * Nothing imports as `confirmed` identity. Harvest produces `probable` at best.
  * An unverified field map may not produce stock, whatever else it claims.
  * A record that contradicts itself is a FINDING, counted and asserted — never a
    silent downgrade.

Fixes F1-F6 from the 2026-08-26 adversarial review, each with a reproduction in
tools/review_exploits.py.
"""
import json, re, sqlite3, sys, hashlib, pathlib, datetime

ROOT    = pathlib.Path(__file__).resolve().parent.parent
STAGING = ROOT / "staging"
DB      = ROOT / "service" / "inventory.db"
SCHEMA  = ROOT / "service" / "schema.sql"

CONF_TO_IDENTITY = {"high": 0.9, "medium": 0.6, "low": 0.3}

# staging `source` answers "where did this DATA come from" and mixes two axes: vendors
# (amazon, mouser) and harvest channels (ck_session, chat, github_kicad). orders.source
# means "who did we buy from". A harvest channel is not a vendor.
VENDORS = {"amazon", "mouser", "digikey", "mcmaster", "lcsc", "arrow", "newark",
           "bambu", "aliexpress", "sparkfun", "pololu", "manual"}

# Every kind must have a handler AND a post-condition. Adding a kind without both
# fails the exhaustive gate rather than silently writing nothing. (F2)
KINDS = ("order_line", "bom_line", "on_hand", "product_bom")

# F1: evidence that a bom_line came from a real cart rather than a design document.
# A KiCad schematic carries none of these; a purchasing agent's cart run carries at least one.
CART_EVIDENCE = ("cart_url", "cart_subtotal", "cart_items", "checked_out")


def ulid(*parts):
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:26]


ALIAS_KINDS = {"upc", "ean", "datamatrix_mpn", "dk_pn", "mouser_pn", "mcmaster_pn",
               "lcsc_pn", "amazon_asin", "shopify_sku", "legacy"}
_ASIN = re.compile(r"^B0[A-Z0-9]{8}$")


def norm_aliases(raw):
    """Aliases as the importer uses them: a list of {"kind", "value"} with a schema kind.

    The staging contract says objects, but chat sessions write BOM lines by hand and 58
    of them carry bare strings -- '["B0CMPWM4F3", "1/16 Baltic birch plywood 12 pack"]'.
    Reading those as objects crashed the daily Amazon import on 2026-12-24
    (AttributeError: 'str' object has no attribute 'get'), and a crash there marks the
    whole day's pull failed. So: an ASIN-shaped string IS an Amazon ASIN; any other bare
    string is a description, not a code, and is not turned into an alias (a made-up code
    would match the wrong part on a scan). An object with a kind outside the schema enum is
    passed through unchanged so the alias INSERT still raises -- that loudness was paid for.
    Accepts the JSON text or the already-parsed list.
    """
    if isinstance(raw, str) or raw is None:
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            return []
    out = []
    for a in raw if isinstance(raw, list) else []:
        if isinstance(a, dict) and a.get("value"):
            out.append({"kind": a.get("kind"), "value": str(a["value"]).strip()})
        elif isinstance(a, str) and _ASIN.match(a.strip().upper()):
            out.append({"kind": "amazon_asin", "value": a.strip().upper()})
    return out


def _backup_before_destroying(db):
    """Copy the database and PROVE the copy is usable before the original is removed.

    sqlite's backup API, never a file copy: this database runs in WAL mode, and a plain
    copy takes the main file while leaving committed data in the write-ahead log behind.
    Demonstrated on this project -- the copy did not merely lose rows, it did not contain
    the table, and it looked like a successful backup the whole time.
    """
    import datetime
    live = sqlite3.connect(db)
    counts = {}
    for t in ("items", "stock", "order_lines", "bins"):
        try:
            counts[t] = live.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        except Exception:
            counts[t] = None
    bak = db.with_suffix(".pre-fresh-%s.db"
                         % datetime.datetime.now().strftime("%Y%m%dT%H%M%S"))
    with sqlite3.connect(bak) as dst:
        live.backup(dst)
    live.close()
    chk = sqlite3.connect("file:%s?mode=ro" % bak.as_posix(), uri=True)
    ok = chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    for t, n in counts.items():
        if n is None:
            continue
        if chk.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] != n:
            ok = False
    chk.close()
    print("--fresh: backed up to %s (verified=%s) %s" % (bak.name, ok, counts))
    if not ok:
        sys.exit("--fresh: THE BACKUP DID NOT VERIFY. Refusing to delete the live "
                 "database. Nothing has been changed.")
    return bak


def connect(fresh=False):
    if fresh and DB.exists():
        # Staging cannot rebuild what the operator scanned. Deleting this without a
        # verified copy is unrecoverable, so take one and check it first.
        _backup_before_destroying(DB)
        DB.unlink()
    new = not DB.exists()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    if new:
        con.executescript(SCHEMA.read_text(encoding="utf-8"))
    con.execute("PRAGMA foreign_keys = ON")
    return con


def vendor_of(row):
    if row["source"] in VENDORS:
        return row["source"], row["vendor_raw"]
    return "other", row["vendor_raw"] or row["source"]


def load_staging(con):
    """JSONL -> staging_records. Idempotent on (provenance, description_raw, kind, order_no).

    harvested_at was REMOVED from this key 2026-09-04. It is stamped fresh on
    every harvest run, so it could only dedupe the identical file read twice
    and never a REGENERATED file. On a second install that doubled the import:
    order_lines 30->60, carts 443.97->887.95. Key on facts about the RECORD,
    never about when we looked."""
    seen = 0
    for f in sorted(STAGING.glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            raw = r.get("raw") or {}
            if r.get("aliases") and norm_aliases(r.get("aliases")) != r.get("aliases"):
                # keep what the writer actually sent; only the normalised list is used
                raw = {**raw, "aliases_as_staged": r.get("aliases")}
            if con.execute(
                "SELECT 1 FROM staging_records WHERE provenance IS ? AND description_raw IS ? "
                "AND kind IS ? AND order_no IS ?",
                (r.get("provenance"), r.get("description_raw"), r.get("kind"), r.get("order_no")),
            ).fetchone():
                continue
            con.execute(
                """INSERT INTO staging_records
                   (source, source_confidence, kind, order_no, order_date, mpn, manufacturer,
                    description_raw, qty, pack_qty, uom, unit_price, currency, vendor_raw,
                    checked_out, project_hint, is_assortment, aliases_json, raw_json,
                    provenance, harvested_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (r["source"], r["source_confidence"], r["kind"], r.get("order_no"),
                 r.get("order_date"), r.get("mpn"), r.get("manufacturer"),
                 r.get("description_raw"), r.get("qty"), raw.get("pack_qty") or 1,
                 r.get("uom") or "each", r.get("unit_price"), r.get("currency") or "USD",
                 raw.get("vendor"), 1 if raw.get("checked_out") else 0, r.get("project_hint"),
                 1 if r.get("is_assortment") else 0, json.dumps(norm_aliases(r.get("aliases") or [])),
                 json.dumps(raw), r.get("provenance"), r.get("harvested_at")),
            )
            seen += 1
    con.commit()
    return seen


def ensure_project(con, hint):
    if not hint:
        return None
    slug = hint.strip().lower().replace(" ", "-")
    pid = ulid("project", slug)
    con.execute("INSERT OR IGNORE INTO projects (id, slug, name) VALUES (?,?,?)",
                (pid, slug, hint.strip()))
    return pid


def ensure_item(con, row):
    """Resolve or create an item. NEVER `confirmed` — harvest cannot confirm an identity.

    F5: identity is keyed on MPN when we have one. When we do NOT, provenance joins the key,
    so two sessions both saying "18650s" about different cells stay two items. An accidental
    merge is unrecoverable; a duplicate is one deliberate click to merge.
    """
    aliases = norm_aliases(row["aliases_json"])
    for a in aliases:
        hit = con.execute("SELECT item_id FROM aliases WHERE kind=? AND value=?",
                          (a["kind"], a["value"])).fetchone()
        if hit:
            return hit["item_id"], False
    if row["mpn"]:
        hit = con.execute("SELECT id FROM items WHERE mpn=?", (row["mpn"],)).fetchone()
        if hit:
            return hit["id"], False
        iid = ulid("item", row["mpn"])
    else:
        iid = ulid("item", row["description_raw"] or "", row["provenance"] or "")

    if not con.execute("SELECT 1 FROM items WHERE id=?", (iid,)).fetchone():
        name = (row["description_raw"] or row["mpn"] or "unnamed")[:120]
        con.execute(
            """INSERT INTO items
               (id, ck_qr, name, mpn, description_raw, identity_state, identity_confidence,
                identity_source)
               VALUES (?,?,?,?,?,'probable',?,'import')""",
            (iid, "CK-" + iid[:10].upper(), name, row["mpn"], row["description_raw"],
             CONF_TO_IDENTITY.get(row["source_confidence"], 0.3)))
        created = True
    else:
        created = False
    for a in aliases:
        # NOT "OR IGNORE". That swallowed a CHECK violation and silently discarded every
        # ASIN we harvested — the staging contract said kind 'asin', the schema enum wants
        # 'amazon_asin', and nine aliases vanished without an error. The cost was that a
        # part on the shelf and the same part in a cart stayed strangers, so "what did I
        # last pay for this" returned nothing. A genuine duplicate is skipped explicitly;
        # a bad kind now raises.
        if con.execute("SELECT 1 FROM aliases WHERE kind=? AND value=?",
                       (a["kind"], a["value"])).fetchone():
            continue
        con.execute("INSERT INTO aliases (item_id, kind, value) VALUES (?,?,?)",
                    (iid, a["kind"], a["value"]))
    return iid, created


def cancelled(raw):
    """Did this line actually arrive?

    Distributors cancel and re-place orders — a payment fails and the same part is ordered
    again days later, leaving BOTH lines in the history. The operator has ONE Red Pitaya
    SignalLab; the DigiKey pull carries two $2,309 lines for it. Taking history at face
    value books the second as stock.
    """
    if raw.get("cancelled") or raw.get("do_not_stock"):
        return True
    if raw.get("shipped") is False:          # explicit False only; absent means unknown
        return True
    if str(raw.get("status", "")).lower() in ("cancelled", "canceled", "refunded"):
        return True
    # The first daily harvester wrote Amazon's banner ONLY as delivery_status. An order
    # whose banner says Cancelled/Refunded went into the pool as a live purchase because
    # this function never looked there.
    return str(raw.get("delivery_status", "")).strip().lower().startswith(
        ("cancelled", "canceled", "refunded", "return complete"))


# Anchored, whole-line. A product title that merely CONTAINS "return" or "delivered" is
# untouched; only a line that is nothing but one of these phrases is chrome.
PAGE_CHROME = re.compile(
    r"^(add a protection plan|buy it again|view (your item|order details|invoice)\b.*"
    r"|return eligibility|return request approved|return (or replace )?items\b.*"
    r"|return window closed\b.*"
    r"|return and (replacement|product support) windows? (have|has) closed\b.*"
    r"|only returnable\b.*|not eligible for return\b.*|eligible for return\b.*"
    r"|delivery attempted\b.*|your order was cancel+ed\b.*|you have not been charged\b.*"
    r"|your package was\b.*|track package|get product support|write a product review"
    r"|share gift receipt|ask product question|leave seller feedback|sponsored( products?.*)?"
    r"|get help with order|problem with order"
    # Recommendation-carousel headers. The old browse parser read three order pages past
    # their end into "Recommended based on your shopping trends" and imported the carousel
    # -- a 2018 order "bought" a Raspberry Pi 5 kit.
    r"|recommended based on your\b.*|(previous|next) page of related sponsored products"
    r"|limited time deal|your browsing history\b.*|customers who (bought|viewed)\b.*"
    r"|frequently bought together|inspired by your\b.*)$", re.I)

# The carousel HEADER is chrome, and so is every line after it in the same order.
CAROUSEL_HEADER = re.compile(
    r"^(recommended based on your\b.*|(previous|next) page of related sponsored products"
    r"|your browsing history\b.*|customers who (bought|viewed)\b.*"
    r"|frequently bought together|inspired by your\b.*)$", re.I)


def write_order(con, row, st, kind):
    """order_line, or a bom_line with real cart evidence. Never a design BOM. (F1)"""
    raw = json.loads(row["raw_json"] or "{}")
    checked = bool(row["checked_out"]) and bool(row["order_no"])

    # F3: checked_out asserted but no order number is a CONTRADICTION between two source
    # fields — precisely what a wrong Mouser/DigiKey field map emits. Count it and let the
    # invariant fail. Silently downgrading a real purchase to an abandoned cart makes the
    # stock report understate and the cart report overstate, both plausibly, with nothing red.
    if bool(row["checked_out"]) and not row["order_no"]:
        st["contradictions"] += 1
        con.execute("UPDATE staging_records SET triage_state='discarded' WHERE rowid=?",
                    (row["id"],))
        return None

    vendor, vendor_raw = vendor_of(row)
    oid = ulid("order", vendor, row["order_no"] or row["provenance"])
    if not con.execute("SELECT 1 FROM orders WHERE id=?", (oid,)).fetchone():
        con.execute(
            """INSERT INTO orders
               (id, source, vendor_raw, order_no, order_date, state, checked_out,
                project_id, currency)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (oid, vendor, vendor_raw, row["order_no"], row["order_date"],
             "ordered" if checked else "carted", 1 if checked else 0,
             ensure_project(con, row["project_hint"]), row["currency"]))
        st["orders" if checked else "carts"] += 1
        if kind == "bom_line":
            st["carts_from_bom_evidence"] += 1
    return oid


def triage(con):
    st = {k: 0 for k in ("items_created", "orders", "carts", "carts_from_bom_evidence",
                         "order_lines", "bom_lines", "product_boms", "stock_rows",
                         "discarded", "unknown_qty", "contradictions", "blocked_unverified", "cancelled_lines")}
    rows = con.execute("SELECT rowid AS id, * FROM staging_records "
                       "WHERE triage_state='pending'").fetchall()
    for row in rows:
        kind = row["kind"]
        raw = json.loads(row["raw_json"] or "{}")

        # AN ORDER HEADER IS NOT A LINE ITEM. The Mouser harvester flags them
        # honestly with ORDER_HEADER_ONLY; this never looked, so 13 rows named
        # "Mouser order <no> - Complete" entered the pool as purchasable parts,
        # polluting search and inflating line counts. A source that tells you what
        # a row IS should be believed rather than imported anyway.
        if raw.get("ORDER_HEADER_ONLY"):
            con.execute("UPDATE staging_records SET triage_state='discarded' "
                        "WHERE rowid=?", (row["id"],))
            st["discarded"] += 1
            continue

        # AMAZON PAGE CHROME IS NOT A PRODUCT. Scraped order pages put buttons and status
        # banners on their own lines, and 20 of them entered the pool as purchases: "Add a
        # protection plan" (which also cost two real products their price, by turning a
        # one-item order into a "two-item" one), "Return eligibility", "Delivery attempted
        # today at 10:45 AM", "Your order was cancelled...". The harvester no longer emits
        # them; this refuses them anyway, so a --fresh rebuild from the older staging
        # files cannot bring them back.
        if kind == "order_line" and PAGE_CHROME.match((row["description_raw"] or "").strip()):
            con.execute("UPDATE staging_records SET triage_state='discarded' "
                        "WHERE rowid=?", (row["id"],))
            st["discarded"] += 1
            continue

        if kind == "product_bom" and not norm_aliases(row["aliases_json"]) \
                and not row["mpn"]:
            con.execute("UPDATE staging_records SET triage_state='discarded' WHERE rowid=?",
                        (row["id"],))
            st["discarded"] += 1
            continue

        # A PAST PURCHASE IS NOT AN ITEM.
        #
        # Operator's model, and it is the right one: purchase history is a POOL you search
        # and associate with a scan — not inventory. Minting an item per historical order
        # line is what put 4,115 rows of socks, beard balm and motor oil in the item table
        # and then demanded a "merge" to reconcile them with the real thing on the shelf.
        # There is nothing to merge if the pool never claimed to be stock.
        #
        # So order_line rows land as orders + order_lines carrying their raw description,
        # with item_id NULL until the operator scans something and links it. `items` now
        # means "a thing that exists on a shelf", which is what makes inv__check answerable.
        # ONLY `on_hand` mints an item. A purchase line is history; a CART line is history
        # too - carting something is not owning it - and a BOM line is intent. Under the
        # operator's model `items` means "a thing that exists on a shelf", and the only
        # harvest that claims that is an on_hand observation. Everything else is pool.
        if kind in ("order_line", "bom_line", "product_bom"):
            item_id, created = None, False
        else:
            item_id, created = ensure_item(con, row)
            if created:
                st["items_created"] += 1
        pid = ensure_project(con, row["project_hint"])
        wrote = False

        if kind == "on_hand":
            # F4: an unverified field map may not produce stock, whatever it claims.
            if raw.get("MAP_UNVERIFIED"):
                st["blocked_unverified"] += 1
            elif row["qty"] in (None, 0):
                st["unknown_qty"] += 1          # UNKNOWN, not zero. Item only, no stock row.
            else:
                con.execute(
                    "INSERT OR IGNORE INTO stock (item_id, qty, uom, count_method) "
                    "VALUES (?,?,?,'estimated')", (item_id, row["qty"], row["uom"]))
                st["stock_rows"] += 1
            wrote = True

        elif kind == "product_bom":
            # F2: this used to fall through every handler and still be marked accepted.
            store = raw.get("shopify_store") or row["vendor_raw"] or row["source"]
            prod  = raw.get("shopify_product_id")
            if not prod:
                con.execute("UPDATE staging_records SET triage_state='discarded' "
                            "WHERE rowid=?", (row["id"],))
                st["discarded"] += 1
                continue
            con.execute("""INSERT OR IGNORE INTO product_bom
                           (shopify_store, shopify_product_id, item_id, qty_per_unit, uom)
                           VALUES (?,?,?,?,?)""",
                        (store, prod, item_id, row["qty"] or 1, row["uom"]))
            st["product_boms"] += 1
            wrote = True

        elif kind in ("order_line", "bom_line"):
            # F1: a bom_line is design intent. It only becomes an order when the harvest
            # carries actual cart evidence; a KiCad schematic carries none, so importing
            # one can no longer manufacture a cart that never existed.
            has_cart_evidence = any(k in raw for k in CART_EVIDENCE)
            if kind == "order_line" or has_cart_evidence:
                oid = write_order(con, row, st, kind)
                if oid is None:            # contradiction; already discarded
                    continue
                con.execute(
                    """INSERT INTO order_lines
                       (order_id, item_id, mpn_text, qty, pack_qty, uom, unit_cost,
                        is_assortment)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (oid, item_id,
                     # with no item, the raw description IS the identity of this line
                     # mpn_text is what the pool DISPLAYS and SEARCHES. A bare
                     # "EEU-EE2W150B" is unfindable by "capacitor"; the
                     # description alone loses the number that separates two
                     # identically-described parts. Carry both.
                     ((row["mpn"] + " — " + row["description_raw"])
                      if row["mpn"] and row["description_raw"]
                      and row["description_raw"] != row["mpn"]
                      else (row["mpn"] or row["description_raw"])),
                     row["qty"] or 1, row["pack_qty"], row["uom"],
                     row["unit_price"], row["is_assortment"]))
                al = norm_aliases(row["aliases_json"])
                if al:
                    con.execute("UPDATE order_lines SET code=?, code_kind=? "
                                "WHERE id = last_insert_rowid()",
                                (al[0].get("value"), al[0].get("kind")))
                if cancelled(raw):
                    con.execute("UPDATE order_lines SET line_state='cancelled' "
                                "WHERE id = last_insert_rowid()")
                    st["cancelled_lines"] += 1
                st["order_lines"] += 1
                wrote = True

            # NEW-2: no `and pid`. boms.project_id is nullable, so refusing to record a BOM
            # for an unmapped project was an importer restriction the schema never asked for —
            # and it is the common case for a GitHub KiCad harvest.
            if kind == "bom_line":
                bid = ulid("bom", pid or "unassigned", row["provenance"])
                con.execute("INSERT OR IGNORE INTO boms (id, project_id, source) "
                            "VALUES (?,?,?)",
                            (bid, pid, "qm_cart" if has_cart_evidence else "kicad"))
                con.execute("""INSERT INTO bom_lines
                               (bom_id, item_id, mpn_text, qty_per_unit, uom)
                               VALUES (?,?,?,?,?)""",
                            (bid, item_id, row["mpn"], row["qty"] or 1, row["uom"]))
                st["bom_lines"] += 1
                wrote = True

        con.execute(
            "UPDATE staging_records SET triage_state=?, imported_at=?, resolved_item_id=? "
            "WHERE rowid=?",
            ("accepted" if wrote else "discarded",
             datetime.datetime.now().isoformat(timespec="seconds"), item_id, row["id"]))
        if not wrote:
            st["discarded"] += 1
    con.commit()
    return st


def assert_invariants(con):
    """Fail-closed gate. A check that cannot run must fail, not pass.

    F6: the count is derived from the list, so the gate cannot misreport its own size.
    """
    q = lambda s: con.execute(s).fetchone()[0]
    checks = [
        ("a cart reached a stock-bearing state",
         "SELECT COUNT(*) FROM orders WHERE checked_out=0 "
         "AND state NOT IN ('carted','cancelled')"),
        ("a mixed kit expanded",
         "SELECT COUNT(*) FROM order_lines WHERE is_assortment=1 AND stock_pieces <> qty"),
        # Scoped to non-operator sources. Unscoped, this went red the moment the operator
        # scanned his first part — the stow path legitimately writes confirmed/operator
        # because a human looked at the physical object. A gate that fires on correct data
        # trains you to ignore it. (Caught on a live deployment; same fix applied here.)
        ("harvest produced a confirmed identity",
         "SELECT COUNT(*) FROM items WHERE identity_state='confirmed' "
         "AND (identity_source IS NULL OR identity_source <> 'operator')"),
        ("an unknown on_hand quantity created a stock row",
         "SELECT COUNT(*) FROM stock s JOIN staging_records r ON r.resolved_item_id=s.item_id "
         "WHERE r.kind='on_hand' AND (r.qty IS NULL OR r.qty=0)"),
        ("a staged record was silently skipped",
         "SELECT COUNT(*) FROM staging_records WHERE triage_state='pending'"),
        # F1
        ("a design BOM manufactured an order",
         "SELECT COUNT(*) FROM staging_records r JOIN order_lines l "
         "ON l.item_id=r.resolved_item_id WHERE r.kind='bom_line' "
         "AND r.raw_json NOT LIKE '%cart_%' AND r.raw_json NOT LIKE '%checked_out%'"),
        # F3
        # NEW-1: scoped to the kinds write_order() actually handles. An on_hand lead has no
        # order number by definition, so asserting one for it fails the gate on correct data —
        # and a gate that cries wolf teaches people to wave the real one through.
        ("a self-contradicting record was imported anyway",
         "SELECT COUNT(*) FROM staging_records WHERE triage_state='accepted' "
         "AND kind IN ('order_line','bom_line') AND checked_out=1 AND order_no IS NULL"),
        # F4
        # 13th: every alias that was staged must have LANDED. Counting rows written is the
        # only check that catches a silent drop; validating the record's shape does not.
        # Compare the SET, not the COUNT. Counting rows is wrong in both directions:
        # staging repeats the same alias across records, and the operator creates aliases
        # by hand that were never staged. What must hold is that every DISTINCT staged
        # (kind, value) is present — that is what a silent drop breaks.
        # Scoped to records that CREATE an item. A purchase-pool line has no item, so
        # its vendor code is not an items alias — it lands on order_lines.code instead.
        ("a staged alias did not land in the alias table",
         "SELECT COUNT(*) FROM ("
         "  SELECT DISTINCT json_extract(j.value,'$.kind') k, json_extract(j.value,'$.value') v"
         "  FROM staging_records r, json_each(r.aliases_json) j"
         "  WHERE r.triage_state='accepted' AND json_valid(r.aliases_json)"
         "    AND r.kind = 'on_hand'"
         ") s WHERE NOT EXISTS ("
         "  SELECT 1 FROM aliases a WHERE a.kind = s.k AND a.value = s.v)"),
        # A cancelled line must never carry stock. One SignalLab exists; the history has
        # two lines for it because the first order was cancelled and re-placed.
        ("a cancelled order line is holding stock",
         "SELECT COUNT(*) FROM order_lines l JOIN stock s ON s.item_id = l.item_id "
         "WHERE l.line_state='cancelled' AND s.qty > 0"),
        ("an unverified field map produced stock",
         "SELECT COUNT(*) FROM stock s JOIN staging_records r ON r.resolved_item_id=s.item_id "
         "WHERE r.raw_json LIKE '%MAP_UNVERIFIED%'"),
    ]
    # F2: exhaustive over the kind enum — every accepted record produced its kind's row.
    # A new kind with no handler fails here loudly instead of writing nothing quietly.
    post = {
        # Post-conditions must match the POOL model: an order_line no longer resolves to an
        # item, so joining on resolved_item_id asserts something the design deliberately
        # leaves NULL. The real property is that the ORDER exists — that is what an
        # accepted purchase line must produce.
        "order_line":  "SELECT COUNT(*) FROM staging_records r WHERE r.triage_state='accepted'"
                       " AND r.kind='order_line' AND r.order_no IS NOT NULL"
                       " AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.order_no=r.order_no)",
        "bom_line":    "SELECT COUNT(*) FROM staging_records r WHERE r.triage_state='accepted'"
                       " AND r.kind='bom_line' AND r.project_hint IS NOT NULL"
                       " AND NOT EXISTS (SELECT 1 FROM boms b JOIN projects p"
                       "   ON p.id=b.project_id WHERE p.name = r.project_hint)",
        # NULL NOT IN (...) is NULL, not TRUE. So a record that produced NOTHING -- the
        # exact failure this check exists to catch -- was invisible to it, and the gate
        # reported 0 violations while 9 accepted on_hand records had no item behind them.
        # The null case must be tested explicitly or the check is decorative.
        "on_hand":     "SELECT COUNT(*) FROM staging_records r WHERE r.triage_state='accepted'"
                       " AND r.kind='on_hand' AND (r.resolved_item_id IS NULL"
                       "  OR r.resolved_item_id NOT IN (SELECT id FROM items))",
        "product_bom": "SELECT COUNT(*) FROM staging_records r WHERE r.triage_state='accepted'"
                       " AND r.kind='product_bom' AND NOT EXISTS (SELECT 1 FROM product_bom p"
                       " WHERE p.item_id=r.resolved_item_id)",
    }
    missing = [k for k in KINDS if k not in post]
    checks += [(f"accepted {k} produced no row of its kind", post[k]) for k in post]

    fails = [msg for msg, sql in checks if q(sql)]
    fails += [f"kind '{k}' has no post-condition check" for k in missing]
    return fails, len(checks) + len(missing)


if __name__ == "__main__":
    con = connect(fresh="--fresh" in sys.argv)
    n = load_staging(con)
    print(f"staged   {n} new records")
    st = triage(con)
    for k, v in st.items():
        print(f"  {k:24} {v}")

    fails, total = assert_invariants(con)
    print()
    if fails:
        for f in fails:
            print("INVARIANT VIOLATED:", f)
        print(f"\nGATE FAILED — {len(fails)} of {total} checks")
        sys.exit(1)
    print(f"INVARIANTS OK — {total}/{total}")

    print("\ncarts outstanding (never checked out):")
    for r in con.execute("""SELECT o.source, o.order_date, COUNT(l.id) lines,
                                   ROUND(SUM(COALESCE(l.unit_cost,0) * l.qty),2) value
                            FROM orders o JOIN order_lines l ON l.order_id=o.id
                            WHERE o.checked_out=0 GROUP BY o.id ORDER BY value DESC"""):
        print(f"  {r['source']:10} {r['order_date'] or '—':12} {r['lines']:3} lines  ${r['value']}")
    tot = con.execute("""SELECT ROUND(SUM(COALESCE(l.unit_cost,0)*l.qty),2) t FROM orders o
                         JOIN order_lines l ON l.order_id=o.id
                         WHERE o.checked_out=0""").fetchone()["t"]
    print(f"  {'TOTAL':10} {'':12} {'':3}        ${tot}")
