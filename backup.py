#!/usr/bin/env python3
"""Consistent online backup of the inventory DB. Uses sqlite3's backup API, which is
safe against a live WAL writer — a plain file copy is not. Exits non-zero on failure so
the timer surfaces a problem instead of leaving a stale backup dir that looks fine."""
import sqlite3, pathlib, datetime, sys

ROOT = pathlib.Path(__file__).resolve().parent
DB   = ROOT / "service" / "inventory.db"
OUT  = ROOT / "backups"
KEEP = 14

OUT.mkdir(exist_ok=True)
stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
dest  = OUT / f"inventory.{stamp}.db"

src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
dst = sqlite3.connect(dest)
with dst:
    src.backup(dst)
dst.close(); src.close()

check = sqlite3.connect(dest).execute("PRAGMA integrity_check").fetchone()[0]
items = sqlite3.connect(dest).execute("SELECT COUNT(*) FROM items").fetchone()[0]
if check != "ok":
    print(f"BACKUP CORRUPT: {check}", file=sys.stderr); sys.exit(1)
if dest.stat().st_size == 0:
    print("BACKUP EMPTY", file=sys.stderr); sys.exit(1)
print(f"backup ok -> {dest.name} ({dest.stat().st_size} bytes, {items} items, integrity={check})")

for old in sorted(OUT.glob("inventory.2*.db"))[:-KEEP]:
    old.unlink(); print(f"pruned {old.name}")
