"""CK Inventory — drawer label sheets.

    python make_labels.py                    every drawer, Avery 5160
    python make_labels.py C3                 one cabinet
    python make_labels.py C3 --preset custom --w 45 --h 20

Writes an HTML sheet you print from any browser on any printer TODAY — adhesive label
stock or plain paper you cut. It does not wait for the Brother.

QR payload is `CKB:<drawer>` — self-describing. A label found loose on the floor still
says which drawer it belongs to, and any label can be regenerated from the address alone.
A random opaque id would make a lost label an unidentifiable drawer, which is the same
mistake as an inventory that cannot say "unknown".
"""
import sqlite3, pathlib, sys, argparse
import segno

HERE = pathlib.Path(__file__).resolve().parent
DB   = HERE / "inventory.db"

# (label w, label h, cols, rows, page margin top, margin left, col gap, row gap) in mm
PRESETS = {
    # Avery 5160 / 5260 — 30 up, 2.625" x 1", the ubiquitous sheet
    "avery5160": dict(w=66.7, h=25.4, cols=3, rows=10, mt=12.7, ml=4.8, gx=3.2, gy=0),
    # Avery 5163 — 10 up, 2" x 4"
    "avery5163": dict(w=101.6, h=50.8, cols=2, rows=5, mt=12.7, ml=4.8, gx=4.8, gy=0),
    # cut-your-own on plain adhesive sheet
    "custom":    dict(w=45.0, h=20.0, cols=4, rows=13, mt=10, ml=8, gx=2, gy=2),
}


def qr_svg(payload, px):
    """Inline SVG. No network, no CDN, no image files to lose."""
    q = segno.make(payload, error="m")
    svg = q.svg_inline(scale=1, border=0, omitsize=True)
    return svg.replace(
        "<svg", f'<svg width="{px}mm" height="{px}mm" preserveAspectRatio="xMidYMid meet"', 1)


def build(rows, preset):
    p = PRESETS[preset]
    qpx = p["h"] - 6
    cells = []
    for bid, hint in rows:
        cells.append(f"""<div class="lb">
  <div class="q">{qr_svg('CKB:' + bid, qpx)}</div>
  <div class="t"><b>{bid}</b><span>{hint or ''}</span></div>
</div>""")
    # pad the final page so the grid stays aligned
    per = p["cols"] * p["rows"]
    while len(cells) % per:
        cells.append('<div class="lb blank"></div>')
    pages = ["".join(cells[i:i + per]) for i in range(0, len(cells), per)]
    body = "".join(f'<section class="pg">{pg}</section>' for pg in pages)

    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>CK drawer labels — {preset}</title>
<style>
@page {{ size: letter; margin: 0; }}
* {{ box-sizing: border-box; }}
body {{ margin:0; background:#eee; font-family: "Helvetica Neue", Arial, sans-serif; }}
.pg {{ width:215.9mm; height:279.4mm; background:#fff; margin:0 auto 8mm;
       padding:{p['mt']}mm 0 0 {p['ml']}mm; display:grid;
       grid-template-columns: repeat({p['cols']}, {p['w']}mm);
       grid-auto-rows: {p['h']}mm; column-gap:{p['gx']}mm; row-gap:{p['gy']}mm;
       page-break-after: always; }}
.lb {{ display:grid; grid-template-columns:auto 1fr; align-items:center; gap:2.5mm;
       padding:2mm 2.5mm; overflow:hidden; }}
.lb.blank {{ visibility:hidden; }}
.q svg {{ display:block; shape-rendering: crispEdges; }}
.t {{ display:grid; gap:0.6mm; min-width:0; }}
.t b {{ font-size:{max(9, p['h']/2.6):.0f}pt; font-weight:700; letter-spacing:.02em;
        line-height:1; }}
.t span {{ font-size:{max(6, p['h']/5.2):.0f}pt; color:#444; line-height:1.15;
           overflow:hidden; display:-webkit-box; -webkit-line-clamp:2;
           -webkit-box-orient:vertical; }}
@media print {{ body {{ background:#fff; }} .pg {{ margin:0; box-shadow:none; }} }}
@media screen {{ .pg {{ box-shadow:0 2px 12px rgba(0,0,0,.2); }} .lb {{ outline:.2mm dashed #ccc; }} }}
</style></head><body>{body}</body></html>"""


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cabinet", nargs="?", help="e.g. C3; omit for every drawer")
    ap.add_argument("--preset", default="avery5160", choices=list(PRESETS))
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    con = sqlite3.connect(DB)
    sql = ("SELECT id, contents_hint FROM bins WHERE parent_bin_id IS NOT NULL "
           + ("AND parent_bin_id=? " if a.cabinet else "") + "ORDER BY id")
    rows = con.execute(sql, (a.cabinet,) if a.cabinet else ()).fetchall()
    if not rows:
        sys.exit(f"no drawers found{' for ' + a.cabinet if a.cabinet else ''}")

    out = pathlib.Path(a.out or HERE / f"labels_{a.cabinet or 'all'}_{a.preset}.html")
    out.write_text(build(rows, a.preset), encoding="utf-8")
    p = PRESETS[a.preset]
    per = p["cols"] * p["rows"]
    print(f"{len(rows)} labels → {out}")
    print(f"  preset {a.preset}: {p['w']}x{p['h']}mm, {per}/sheet, "
          f"{-(-len(rows)//per)} sheet(s)")
    print("  open it in a browser and print at 100% scale (no 'fit to page')")
