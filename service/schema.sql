-- CK Inventory — schema v3
-- SQLite (WAL). Served by service/app.py (default port 8077).
--
-- Three rules are enforced structurally here, not by convention:
--   1. Identity is a spine. items.ck_qr is the key; every other code is an alias (N:1).
--   2. Nothing claims to know what it has not measured — identity_state, count_method,
--      source_confidence and shipments.acknowledged_at all carry "we don't know yet".
--   3. delivered != received. Carrier status lives in shipments; stock moves only on a scan.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ─────────────────────────────────────────────────────────── identity

CREATE TABLE items (
  id                  TEXT PRIMARY KEY,              -- ULID
  ck_qr               TEXT UNIQUE NOT NULL,          -- our printed label — THE spine
  name                TEXT NOT NULL,
  mpn                 TEXT,
  manufacturer        TEXT,
  category            TEXT,
  description         TEXT,
  description_raw     TEXT,                          -- verbatim from source, never cleaned
  ai_blurb            TEXT,                          -- "what this does", Gemini

  identity_state      TEXT NOT NULL DEFAULT 'unknown'
                        CHECK (identity_state IN ('confirmed','probable','unknown')),
  identity_confidence REAL,                          -- 0..1, null when not machine-derived
  identity_source     TEXT,                          -- 'operator' | 'gemini' | 'datamatrix' | 'import'
  confirmed_at        TEXT,

  -- parsed, not free text: inv__search("0.1uF 0603") only works if these are columns
  value               TEXT,                          -- 4.7k, 0.1uF, 10V
  package             TEXT,                          -- 0603, SOT-23-6, TO-220

  datasheet_url       TEXT,
  image_path          TEXT,
  model_3d_path       TEXT,
  kicad_symbol        TEXT,
  kicad_footprint     TEXT,

  dims_l_mm           REAL,
  dims_w_mm           REAL,
  dims_h_mm           REAL,
  weight_g            REAL,                          -- also the unit weight for weighed counting

  sourcing_policy     TEXT NOT NULL DEFAULT 'any'
                        CHECK (sourcing_policy IN ('authorized_only','price_optimized','any')),
  criticality         TEXT NOT NULL DEFAULT 'normal'
                        CHECK (criticality IN ('high','normal','low')),

  created_at          TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at          TEXT NOT NULL DEFAULT (datetime('now')),

  -- NOT EVERY REAL THING LIVES IN A DRAWER, and pretending otherwise is what makes an
  -- inventory lie. A part inside a kit, a reel on a shelf, a cabinet too big to bin --
  -- all of it is stock the operator owns. Three states, and only one of them is a
  -- to-do list:
  --
  --   queue   no bin, not acknowledged   -> "awaiting a bin", needs attention
  --   loose   no bin, ACKNOWLEDGED       -> real inventory, deliberately not in a drawer
  --   binned  has a bin (derived from stock.bin_id, never stored here)
  --
  -- `loose` exists so acknowledging something REMOVES it from the queue without
  -- claiming a location it does not have. It stays fully bin-able later: this is a
  -- state, not a destination.
  no_bin_ack          INTEGER NOT NULL DEFAULT 0 CHECK (no_bin_ack IN (0,1)),
  stow_hint           TEXT     -- free text: "in the FPV kit", "big shelf, left end"
);
CREATE INDEX idx_items_mpn      ON items(mpn);
CREATE INDEX idx_items_nobin    ON items(no_bin_ack);
CREATE INDEX idx_items_valpkg   ON items(value, package);
CREATE INDEX idx_items_state    ON items(identity_state);

-- criticality:high is pinned to authorized_only — the price sweep may not touch it.
CREATE TRIGGER trg_items_critical_policy
AFTER UPDATE OF criticality ON items
WHEN NEW.criticality = 'high' AND NEW.sourcing_policy <> 'authorized_only'
BEGIN
  UPDATE items SET sourcing_policy = 'authorized_only' WHERE id = NEW.id;
END;

CREATE TABLE aliases (
  id       INTEGER PRIMARY KEY,
  item_id  TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  kind     TEXT NOT NULL CHECK (kind IN
             ('upc','ean','datamatrix_mpn','dk_pn','mouser_pn','mcmaster_pn',
              'lcsc_pn','amazon_asin','shopify_sku','legacy')),
  value    TEXT NOT NULL,
  UNIQUE (kind, value)                               -- N aliases : 1 item, never the reverse
);
CREATE INDEX idx_aliases_item ON aliases(item_id);

-- ─────────────────────────────────────────────────────────── location

CREATE TABLE bins (
  id            TEXT PRIMARY KEY,
  label         TEXT NOT NULL,
  size_class    TEXT,                                -- <design>-small / -large, block, shelf, box, tote
  location      TEXT,
  photo_path    TEXT,
  parent_bin_id TEXT REFERENCES bins(id),            -- drawer → cabinet → shelf
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),

  -- Position on the cabinet face, and where to point a light at it. These were added by
  -- an ad-hoc ALTER during development and never made it here, so every FRESH install
  -- lacked them while the one database anyone tested against had them.
  grid_row      INTEGER,
  grid_col      INTEGER,
  pan_deg       REAL,                              -- pick-laser aim, solved from 3 corners
  tilt_deg      REAL,
  fiducial_id   TEXT,                              -- one marker per CABINET, not per drawer
  contents_hint TEXT                               -- the human-readable half of the label
);
CREATE INDEX idx_bins_parent ON bins(parent_bin_id);

-- The cabinet library: each install's own cabinet designs and the drawer/bin sizes the
-- designer drags from. Empty on a new install. Layout shapes: see app.py "the cabinet
-- library".
CREATE TABLE IF NOT EXISTS cabinet_designs (
  id          TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  layout_json TEXT NOT NULL,
  prefix      TEXT,                                  -- drawer size_class prefix (rows layouts)
  source      TEXT,                                  -- how the layout is known
  created_at  TEXT
);
CREATE TABLE IF NOT EXISTS block_types (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  w          REAL NOT NULL,
  h          REAL NOT NULL,
  unit       TEXT NOT NULL DEFAULT 'in',
  created_at TEXT
);

-- ABSENCE OF A STOCK ROW MEANS "WE DON'T KNOW". A row with qty 0 means "counted, we have none".
-- These are different facts and the importer must never collapse them: a harvested `on_hand`
-- lead carrying qty 0 = unknown creates the ITEM only, never a stock row.
CREATE TABLE stock (
  id             INTEGER PRIMARY KEY,
  item_id        TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  bin_id         TEXT REFERENCES bins(id),           -- NULL = unbinned (backfill lands here)
  qty            REAL NOT NULL DEFAULT 0,            -- REAL, not INTEGER: 412 g of filament
  uom            TEXT NOT NULL DEFAULT 'each'
                   CHECK (uom IN ('each','g','mm','ml')),
  unit_cost      REAL,
  reorder_point  REAL,                               -- computed from usage, not typed
  reorder_qty    REAL,
  count_method   TEXT NOT NULL DEFAULT 'exact'
                   CHECK (count_method IN ('exact','estimated','weighed')),
  last_counted_at TEXT,
  UNIQUE (item_id, bin_id)
);
CREATE INDEX idx_stock_item ON stock(item_id);
CREATE INDEX idx_stock_bin  ON stock(bin_id);

-- ─────────────────────────────────────────────────────────── projects

CREATE TABLE projects (
  id            TEXT PRIMARY KEY,
  ck_project_id TEXT UNIQUE,                         -- id in an external project tracker, if any
  slug          TEXT NOT NULL,
  name          TEXT NOT NULL
);

CREATE TABLE allocations (
  id         INTEGER PRIMARY KEY,
  item_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  project_id TEXT NOT NULL REFERENCES projects(id),
  qty        REAL NOT NULL,
  state      TEXT NOT NULL CHECK (state IN ('reserved','consumed','returned')),
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  closed_at  TEXT
);
CREATE INDEX idx_alloc_proj  ON allocations(project_id, state);
CREATE INDEX idx_alloc_item  ON allocations(item_id, state);

-- ─────────────────────────────────────────────────────────── ordering

-- A CART IS NOT AN ORDER. A purchasing agent ends cart-and-stop by design, so most rows
-- here begin life as abandoned carts. They are worth tracking (money sitting in a cart is
-- a real finding) but they must never produce stock. Two structural guards below.
CREATE TABLE orders (
  id          TEXT PRIMARY KEY,
  source      TEXT NOT NULL CHECK (source IN
                ('amazon','mouser','digikey','mcmaster','lcsc','arrow','newark',
                 'bambu','aliexpress','sparkfun','pololu','other','manual')),
  vendor_raw  TEXT,                                  -- verbatim vendor when source='other'
  order_no    TEXT,
  order_date  TEXT,                                  -- for a cart this is the CART date
  state       TEXT NOT NULL DEFAULT 'carted' CHECK (state IN
                ('carted','ordered','shipped','delivered','received','cancelled')),
  checked_out INTEGER NOT NULL DEFAULT 0,            -- 0 = never purchased
  project_id  TEXT REFERENCES projects(id),          -- assigned at CART time, when intent exists
  total_cost  REAL,
  currency    TEXT NOT NULL DEFAULT 'USD',
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (source, order_no),                         -- dedupe key for backfill

  -- guard 1: anything past `carted` is a real purchase and must carry an order number
  CHECK (state = 'carted' OR state = 'cancelled' OR (order_no IS NOT NULL AND checked_out = 1)),
  -- guard 2: an un-checked-out cart can never reach a stock-bearing state
  CHECK (checked_out = 1 OR state IN ('carted','cancelled'))
);
CREATE INDEX idx_orders_state ON orders(state, checked_out);

CREATE TABLE order_lines (
  id           INTEGER PRIMARY KEY,
  order_id     TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  item_id      TEXT REFERENCES items(id),            -- NULL until triaged out of staging
  mpn_text     TEXT,                                 -- what the source called it
  qty          REAL NOT NULL,                        -- packs ordered, not pieces
  pack_qty     REAL NOT NULL DEFAULT 1,              -- pieces per pack ("10pcs TP4056" → 10)
  uom          TEXT NOT NULL DEFAULT 'each',
  unit_cost    REAL,
  expected_qty REAL,                                 -- vs received, for discrepancy flagging
  line_state   TEXT NOT NULL DEFAULT 'open'
                 CHECK (line_state IN ('open','received','short','cancelled')),
  -- 1 = MIXED KIT of unknown breakdown (178-value resistor book). Never expanded.
  -- 0 with pack_qty > 1 = IDENTICAL multipack (10× TP4056). Expands to qty × pack_qty.
  is_assortment INTEGER NOT NULL DEFAULT 0,
  substitutes_mpn TEXT,                              -- carted as a sub for this part
  -- The vendor's own code for this line (ASIN, LCSC PN, Mouser PN). It is NOT an
  -- items alias — a pool line has no item — but it is the key that lets a scanned
  -- barcode find the purchase it came from, which is the whole point of the pool.
  code            TEXT,
  code_kind       TEXT,

  -- The expansion rule as a GENERATED COLUMN, so there is exactly one place it is decided
  -- and no importer can get the branch order wrong. A mixed kit is one unit no matter what
  -- piece count is printed on the box; only an identical multipack multiplies out.
  stock_pieces REAL GENERATED ALWAYS AS
    (CASE WHEN is_assortment = 1 THEN qty ELSE qty * pack_qty END) VIRTUAL
);
CREATE INDEX idx_lines_order ON order_lines(order_id);

CREATE TABLE shipments (
  id              INTEGER PRIMARY KEY,
  order_id        TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  carrier         TEXT,
  tracking_no     TEXT,
  status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
                    ('pending','shipped','in_transit','delivered','exception')),
  eta             TEXT,
  shipped_at      TEXT,
  delivered_at    TEXT,                              -- the CARRIER's claim
  acknowledged_at TEXT,                              -- the OPERATOR's scan. Not the same thing.
  last_polled_at  TEXT
);
CREATE INDEX idx_ship_status ON shipments(status, acknowledged_at);

-- ─────────────────────────────────────────────────────────── demand & usage

CREATE TABLE usage (
  id          INTEGER PRIMARY KEY,
  item_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  period      TEXT NOT NULL,                         -- YYYY-MM-DD bucket
  qty_consumed REAL NOT NULL DEFAULT 0,              -- volume
  event_count INTEGER NOT NULL DEFAULT 0,            -- frequency
  ewma_daily  REAL,
  volatility  REAL,
  class       TEXT CHECK (class IN ('fast','slow','one_off')),
  UNIQUE (item_id, period)
);

CREATE TABLE boms (
  id         TEXT PRIMARY KEY,
  project_id TEXT REFERENCES projects(id),
  revision   TEXT,
  source     TEXT NOT NULL CHECK (source IN ('kicad','manual','shopify','qm_cart','session')),
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE bom_lines (
  id          INTEGER PRIMARY KEY,
  bom_id      TEXT NOT NULL REFERENCES boms(id) ON DELETE CASCADE,
  item_id     TEXT REFERENCES items(id),
  mpn_text    TEXT,
  qty_per_unit REAL NOT NULL,
  uom         TEXT NOT NULL DEFAULT 'each',
  designators TEXT                                   -- R1,R4,R7
);
CREATE INDEX idx_bomlines_bom ON bom_lines(bom_id);

-- Shopify read_orders = orders we RECEIVE = sales = demand signal, not purchase history.
CREATE TABLE product_bom (
  id                 INTEGER PRIMARY KEY,
  shopify_store      TEXT NOT NULL,
  shopify_product_id TEXT NOT NULL,
  item_id            TEXT NOT NULL REFERENCES items(id),
  qty_per_unit       REAL NOT NULL,
  uom                TEXT NOT NULL DEFAULT 'each',
  UNIQUE (shopify_store, shopify_product_id, item_id)
);

-- ─────────────────────────────────────────────────────────── consumables

-- Filament is not an MPN part. Spool identity, mass-based, not count-based.
CREATE TABLE consumables (
  spool_id    TEXT PRIMARY KEY,
  item_id     TEXT REFERENCES items(id),             -- optional link to a catalog entry
  kind        TEXT NOT NULL DEFAULT 'filament'
                CHECK (kind IN ('filament','resin','solder','wire','adhesive','other')),
  material    TEXT,                                  -- PETG-CF, PAHT-CF, ASA
  color       TEXT,
  brand       TEXT,
  diameter_mm REAL,
  initial_g   REAL,
  remaining_g REAL,
  opened_at   TEXT,
  ams_slot    TEXT,
  state       TEXT NOT NULL DEFAULT 'sealed'
                CHECK (state IN ('sealed','open','low','empty'))
);

-- ─────────────────────────────────────────────────────────── photos

-- A photo is evidence, captured at the bench with the part in hand. Identification happens
-- LATER and separately: the photo is worth keeping even when no model has looked at it,
-- and a queued photo means the desk gets cleared without waiting on a credential.
--
-- This table was created by an ad-hoc migration and omitted here for days. The cost was
-- that every fresh install had a photo feature that wrote to a table it did not have, and
-- migrate_to_pool.py crashed on a live database for the same reason. A test that runs only against
-- the one database carrying the drift proves nothing about a new install.
CREATE TABLE IF NOT EXISTS photos (
  id             TEXT PRIMARY KEY,
  item_id        TEXT REFERENCES items(id) ON DELETE CASCADE,
  path           TEXT NOT NULL,
  bytes          INTEGER,
  captured_at    TEXT NOT NULL DEFAULT (datetime('now')),
  identify_state TEXT NOT NULL DEFAULT 'pending'
                   CHECK (identify_state IN ('pending','done','failed','skipped')),
  model          TEXT,
  candidate      TEXT,          -- what a vision model thinks it is
  confidence     REAL,          -- 0..1, its own stated confidence
  reasoning      TEXT,          -- WHY — so a wrong call is auditable, not mysterious
  identified_at  TEXT,
  error          TEXT
);
CREATE INDEX IF NOT EXISTS idx_photos_state ON photos(identify_state, captured_at);
CREATE INDEX IF NOT EXISTS idx_photos_item  ON photos(item_id);

-- ─────────────────────────────────────────────────────────── CAD & audit

CREATE TABLE cad_assets (
  id       INTEGER PRIMARY KEY,
  item_id  TEXT REFERENCES items(id) ON DELETE CASCADE,
  bin_id   TEXT REFERENCES bins(id) ON DELETE CASCADE,
  kind     TEXT NOT NULL CHECK (kind IN ('step','stl','f3d','kicad_mod','kicad_sym')),
  path     TEXT NOT NULL,
  source   TEXT,                                     -- 'digikey' | 'mouser' | 'generate_cad' | 'build123d'
  verified INTEGER NOT NULL DEFAULT 0,               -- a wrong footprint is a scrapped board
  CHECK (item_id IS NOT NULL OR bin_id IS NOT NULL)
);

CREATE TABLE events (
  id           INTEGER PRIMARY KEY,
  ts           TEXT NOT NULL DEFAULT (datetime('now')),
  kind         TEXT NOT NULL,                        -- check_in|consume|move|count|reserve|price|ack
  item_id      TEXT REFERENCES items(id),
  bin_id       TEXT REFERENCES bins(id),
  project_id   TEXT REFERENCES projects(id),
  order_id     TEXT REFERENCES orders(id),
  qty_delta    REAL,
  price_at_time REAL,                                -- so a rollup next year reports what was paid
  actor        TEXT,                                 -- 'operator' | session id | 'quartermaster'
  detail       TEXT
);
CREATE INDEX idx_events_item ON events(item_id, ts);
CREATE INDEX idx_events_kind ON events(kind, ts);

-- ─────────────────────────────────────────────────────────── staging

-- The harvest interface. Data session writes JSONL; the importer loads it HERE first.
-- Nothing reaches items/stock/orders without passing triage.
CREATE TABLE staging_records (
  id                INTEGER PRIMARY KEY,
  source            TEXT NOT NULL,
  source_confidence TEXT NOT NULL CHECK (source_confidence IN ('high','medium','low')),
  kind              TEXT NOT NULL CHECK (kind IN
                      ('order_line','bom_line','on_hand','product_bom')),
  order_no          TEXT,
  order_date        TEXT,
  mpn               TEXT,
  manufacturer      TEXT,
  description_raw   TEXT,                            -- verbatim. The only evidence of what was bought.
  qty               REAL,                            -- NULL = unknown. Never write 0 to mean unknown.
  pack_qty          REAL NOT NULL DEFAULT 1,
  uom               TEXT DEFAULT 'each',
  unit_price        REAL,
  currency          TEXT DEFAULT 'USD',
  vendor_raw        TEXT,                            -- verbatim vendor, e.g. "LCSC"
  checked_out       INTEGER NOT NULL DEFAULT 0,      -- 0 = cart, not a purchase
  project_hint      TEXT,
  is_assortment     INTEGER NOT NULL DEFAULT 0,
  aliases_json      TEXT,
  raw_json          TEXT NOT NULL,                   -- mandatory: mis-parse must be re-derivable
  provenance        TEXT,
  harvested_at      TEXT,
  imported_at       TEXT,
  triage_state      TEXT NOT NULL DEFAULT 'pending'
                      CHECK (triage_state IN ('pending','accepted','discarded','merged')),
  resolved_item_id  TEXT REFERENCES items(id)
);
CREATE INDEX idx_staging_triage ON staging_records(triage_state, source);
CREATE INDEX idx_staging_dedupe ON staging_records(mpn, order_no);

-- Places: a map of the real space (room, wall, shelf unit) with the cabinets pinned where
-- they stand and labelled areas. Positions are fractions of the picture (0..1).
CREATE TABLE IF NOT EXISTS places (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'room',
  aspect REAL NOT NULL DEFAULT 1.5, span_m REAL, image TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS place_pins (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  place_id TEXT NOT NULL REFERENCES places(id),
  kind TEXT NOT NULL, ref TEXT, label TEXT, color TEXT,
  x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL);
CREATE INDEX IF NOT EXISTS place_pins_place ON place_pins(place_id);
CREATE INDEX IF NOT EXISTS place_pins_ref ON place_pins(ref);
