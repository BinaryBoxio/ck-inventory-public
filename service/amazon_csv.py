"""Read an Amazon order-history CSV into staging rows the importer understands.

Amazon has no order API for personal accounts, and this app never asks for an Amazon
password. What every account CAN do is download its own order history as a CSV:

  * Personal account: amazon.com > Account > "Request your data" > "Your Orders".
    Amazon emails a zip; the file inside is Retail.OrderHistory.1.csv (or .2, .3 ...).
  * Amazon Business: Business Analytics > Reports > Orders (or "Download order reports").
  * The older "Order History Reports" items CSV, if you still have one.

Each format names its columns differently, so columns are found by name from a list of
known spellings. A file missing a column we cannot do without is REFUSED with the column
named, never half-read: a quietly wrong import is worse than none.
"""
import csv, datetime, io, re

# canonical field -> header spellings seen in the wild (compared case-insensitively)
COLUMNS = {
    "order_no": ["Order ID", "Order Id", "Order Number"],
    "date": ["Order Date", "Order date", "Purchase Date"],
    "title": ["Product Name", "Title", "Item Name", "Product Title"],
    "asin": ["ASIN", "ASIN/ISBN", "Asin"],
    "qty": ["Quantity", "Item Quantity", "Original Quantity", "Qty"],
    "unit_price": ["Unit Price", "Purchase Price Per Unit", "Purchase PPU",
                   "Item Price", "Listed PPU"],
    "currency": ["Currency"],
    "status": ["Order Status", "Shipment Status", "Item Status"],
}
REQUIRED = ("order_no", "date", "title")


def _find(headers):
    low = {h.strip().lower(): h for h in headers if h}
    got = {}
    for field, names in COLUMNS.items():
        for n in names:
            if n.lower() in low:
                got[field] = low[n.lower()]
                break
    return got


def _date(v):
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    m = re.match(r"(\d{4}-\d{2}-\d{2})", v)
    return m.group(1) if m else None


def _money(v):
    v = re.sub(r"[^\d.\-]", "", (v or ""))
    try:
        return round(float(v), 2) if v not in ("", "-", ".") else None
    except ValueError:
        return None


def _qty(v):
    try:
        q = float((v or "").strip() or 1)
        return q if q > 0 else None
    except ValueError:
        return None


def parse(text):
    """-> (rows, report). Raises ValueError naming what is wrong with the file."""
    if text.startswith("\ufeff"):
        text = text[1:]
    rd = csv.DictReader(io.StringIO(text))
    cols = _find(rd.fieldnames or [])
    missing = [f for f in REQUIRED if f not in cols]
    if missing:
        raise ValueError(
            "this does not look like an Amazon order history file: no column for %s. "
            "Columns found: %s" % (", ".join(missing), ", ".join((rd.fieldnames or [])[:15])))
    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    rows, skipped, per_order = [], {"no_title": 0, "bad_date": 0, "cancelled": 0}, {}
    for r in rd:
        g = lambda f: (r.get(cols[f]) or "").strip() if f in cols else ""
        title, order_no, date = g("title"), g("order_no"), _date(g("date"))
        if not title or title.lower() in ("not available", "n/a"):
            skipped["no_title"] += 1
            continue
        if not order_no or not date:
            skipped["bad_date"] += 1
            continue
        status = g("status")
        is_cancelled = bool(re.search(r"cancel", status, re.I))
        if is_cancelled:
            skipped["cancelled"] += 1
            continue
        idx = per_order.get(order_no, 0)
        per_order[order_no] = idx + 1
        asin = g("asin").upper()
        aliases = [{"kind": "asin", "value": asin}] if re.match(r"^[A-Z0-9]{10}$", asin) else []
        rows.append({
            "source": "amazon", "source_confidence": "high", "kind": "order_line",
            "order_no": order_no, "order_date": date,
            "mpn": None, "manufacturer": None,
            "description_raw": title[:400],
            "qty": _qty(g("qty")), "uom": "each",
            "unit_price": _money(g("unit_price")),
            "currency": g("currency") or "USD", "is_assortment": False,
            "aliases": aliases,
            "raw": {"vendor": "Amazon", "checked_out": True, "status": status,
                    "cancelled": False, "source_page": "order-history-csv",
                    "harvest": "csv"},
            # Deterministic, so uploading the same (or a newer, overlapping) export twice
            # cannot import a line twice.
            "provenance": "amazon:csv:%s:%s" % (order_no, asin or idx),
            "harvested_at": stamp})
    report = {"lines": len(rows), "orders": len(per_order), "skipped": skipped,
              "columns": cols}
    return rows, report
