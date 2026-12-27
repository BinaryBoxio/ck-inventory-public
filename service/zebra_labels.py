"""CK Inventory — drawer labels on a Zebra ZP450 (or any ZPL/EPL thermal printer).

    python zebra_labels.py --preview C3            PNG proofs, print nothing
    python zebra_labels.py --list                  what printers this box can see
    python zebra_labels.py C3 --printer "ZDesigner ZP 450"
    python zebra_labels.py C3 --host <printer-ip>  networked Zebra, raw port 9100

WHY A BITMAP AND NOT NATIVE ^BQ / EPL `b`:
The ZP450 ships in two firmware flavours — some units speak ZPL, some EPL2 — and native
2D-barcode support differs between them. Rendering the whole label to a 1-bit raster and
sending it as graphics (^GFA in ZPL, GW in EPL) works identically on both, on any firmware,
and what you see in --preview is exactly what the printer puts on the label. One code path,
no firmware archaeology, and no class of bug where the label prints but the QR is wrong.
"""
import argparse, pathlib, sqlite3, sys, io
import segno
from PIL import Image, ImageDraw, ImageFont

HERE = pathlib.Path(__file__).resolve().parent
DB   = HERE / "inventory.db"
DPI  = 203                      # ZP450 native

# (inches w, h). Measured against the real cabinets, not guessed:
#   Akro-Mils 10144 small drawer face  2.25" W x 1.625" H
#   Akro-Mils 10126 small drawer face  2.219" W x 1.563" H   (20 of them)
#   Akro-Mils 10126 LARGE drawer face  4.563" W x 2.188" H   (6 of them)
# 2.25x1.25 is the ubiquitous cheap roll and is EXACTLY the face width — no margin, and it
# will overhang the moulded edge and the pull recess. 1.5x1 is the right default: 0.36"
# clear each side, 0.31" top and bottom, and a ~21 mm QR which scans at any angle.
SIZES = {
    # Default is the stock actually on the shelf. 2x0.75 was the ideal shape and simply is
    # not manufactured — the industry pair at that height is 2.25x0.75, which is exactly the
    # drawer face width and so has no margin at all.
    "1.5x0.5":   (1.5, 0.5),      # DEFAULT. 16 rolls in S1-C. QR 11.1mm @ 0.53mm/module
    "2x1":       (2.0, 1.0),      # the upgrade if the QR ever proves marginal: 21mm @ 1.0
    "1.75x0.75": (1.75, 0.75),
    "1.75x0.875": (1.75, 0.875),
    "1.5x1":     (1.5, 1.0),      # fits the FACE but overhangs the flat area
    "2x1":       (2.0, 1.0),
    "1.25x1":    (1.25, 1.0),
    "3x1":       (3.0, 1.0),      # the six LARGE drawers on the 10126
    "2.25x1.25": (2.25, 1.25),    # other stock — too wide for these drawers
}
DEFAULT_SIZE = "1.5x0.5"

# Two different constraints, and only one of them is the drawer's outside dimension.
# FACE is the whole drawer front. FLAT is the usable flat area once the moulded edge and
# the pull recess are excluded — measured by the operator, 2026-08-26. A label sized to the
# FACE lands on curvature and lifts at the corners; the FLAT is what actually matters.
FACE = {"akro-44": (2.25, 1.625), "akro-26-small": (2.219, 1.563),
        "akro-26-large": (4.563, 2.188)}
FLAT = {"akro-44": (1.8, 0.6), "akro-26-small": (1.8, 0.6),
        "akro-26-large": (4.0, 1.2)}   # large drawer flat is an estimate, unmeasured

FONTS = ["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeuib.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
FONTS_R = ["C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf",
           "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]


def _font(paths, px):
    for p in paths:
        if pathlib.Path(p).exists():
            return ImageFont.truetype(p, px)
    return ImageFont.load_default()


def render(drawer, hint, size=DEFAULT_SIZE):
    """1-bit label bitmap. Width is a multiple of 8 so the raster packs cleanly."""
    win, hin = SIZES[size]
    W = (int(win * DPI) // 8) * 8
    H = int(hin * DPI)
    img = Image.new("1", (W, H), 1)          # 1 = white
    d = ImageDraw.Draw(img)

    pad = 6
    # The QR is for the phone; the CONTENTS text is what a human reads walking past. So the
    # QR takes the smallest area that still scans reliably and the text gets the rest.
    # ~0.66 in at 203 dpi with a 21x21 (version 1) symbol is ~0.6 mm per module — well above
    # the ~0.4 mm a phone camera needs, with thermal bleed allowed for.
    # Use the FULL height minus padding. Capping at a fraction of height wastes a short
    # label — and on a 0.5in label that pushed the QR to 0.43 mm per module, right at the
    # limit a phone camera can resolve once thermal ink bleed is allowed for. Width is still
    # capped so the contents text keeps its share.
    qside = min(H - 2 * pad, int(W * 0.42))
    # micro=False IS LOAD-BEARING. segno.make() silently returns a MICRO QR (version M3,
    # 15x15, one finder square instead of three) for a payload this short, and iOS Camera
    # DOES NOT DECODE Micro QR — the phone sees a code and offers nothing. It prints
    # perfectly and is simply unreadable. Confirmed on real stock by the operator.
    # THE PAYLOAD MUST BE A URL. "CKB:C1-01" is a bare custom scheme: iOS decodes it
    # perfectly and then says "No usable data found", because nothing on the phone can
    # act on it. Confirmed on real printed stock by the operator. A https:// payload is
    # the only thing an unmodified phone camera can DO something with.
    #
    # No token is embedded. The label is public the moment it is stuck on a drawer, and a
    # credential printed on a cabinet is a credential you cannot revoke. The app reads
    # ?bin= and relies on the ck_tok cookie the operator already has from scanning the
    # main QR once -- cookies are origin-scoped, so this only works on the real host.
    #
    # error="l" is deliberate: at 0.5 in tall the symbol is height-limited, so error
    # correction is spent on MODULE SIZE. L gives a version 3 (29x29, 0.384 mm/module)
    # where M forces version 4 (33x33, 0.337 mm/module). Bigger modules scan more
    # reliably on a phone than more redundancy does at this size -- measured, not assumed.
    qr = segno.make(qr_text(drawer), error="l", micro=False)
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=10, border=0)
    q = Image.open(buf).convert("1").resize((qside, qside), Image.NEAREST)
    img.paste(q, (pad, (H - qside) // 2))

    x = pad + qside + 9
    avail = W - x - pad

    def fit(paths, text, want, floor=9):
        s = want
        f = _font(paths, s)
        while f.getbbox(text)[2] > avail and s > floor:
            s -= 1
            f = _font(paths, s)
        return f

    fa = fit(FONTS, drawer, int(H * 0.30))
    ah = fa.getbbox(drawer)[3]

    lines = []
    if hint:
        # Fit against the LONGEST WORD, not an empty string: a word cannot be wrapped, so it
        # is the real constraint. Measuring "" always "fits" and silently clips the label.
        fh = fit(FONTS_R, max(hint.split(), key=len), int(H * 0.26), floor=7)
        # A word still too wide AT THE FLOOR size (a long part number, a URL) used to be
        # drawn anyway and simply ran off the edge of the tag -- cut, and never counted as
        # dropped. Break it by characters so the overflow wraps, and anything past two
        # lines is reported below like any other dropped text.
        words = []
        for w in hint.split():
            while fh.getbbox(w)[2] > avail and len(w) > 1:
                k = len(w) - 1
                while k > 1 and fh.getbbox(w[:k])[2] > avail:
                    k -= 1
                words.append(w[:k]); w = w[k:]
            words.append(w)
        line = ""
        for w in words:
            t = (line + " " + w).strip()
            if fh.getbbox(t)[2] > avail and line:
                lines.append(line); line = w
            else:
                line = t
        lines.append(line)
        # Two lines is the space this label has. Dropping the rest is acceptable;
        # dropping it SILENTLY is not -- that is how a tag goes to the roll saying
        # something other than what it was handed.
        dropped = lines[2:]
        lines = lines[:2]
        lh = fh.getbbox("Ag")[3] + 2
        block = ah + 4 + lh * len(lines)
        y = max(pad, (H - block) // 2)
        d.text((x, y), drawer, font=fa, fill=0)
        y += ah + 4
        for ln in lines:
            d.text((x, y), ln, font=fh, fill=0)
            y += lh
    else:
        d.text((x, (H - ah) // 2 - 2), drawer, font=fa, fill=0)
        dropped = []
    # Carried on the image so send()/the API can tell the operator the tag is not the
    # whole string. PIL images take arbitrary attributes; this costs nothing.
    try:
        img.clipped = " ".join(dropped) if dropped else None
    except Exception:
        pass
    return img


def _raster(img):
    """Pack to 1bpp rows, MSB first, black = 1 — the wire format both languages want."""
    W, H = img.size
    px = img.load()
    row_bytes = W // 8
    out = bytearray()
    for y in range(H):
        for bx in range(row_bytes):
            b = 0
            for bit in range(8):
                if not px[bx * 8 + bit, y]:      # 0 = black in mode "1"
                    b |= 0x80 >> bit
            out.append(b)
    return bytes(out), row_bytes, H


def to_zpl(img, darkness=None):
    data, rb, H = _raster(img)
    hexed = data.hex().upper()
    z = ["^XA", "^PW%d" % img.size[0], "^LL%d" % H, "^LH0,0"]
    if darkness is not None:
        z.append("~SD%02d" % darkness)
    z.append("^FO0,0^GFA,%d,%d,%d,%s^FS" % (len(data), len(data), rb, hexed))
    z.append("^XZ")
    return "\n".join(z).encode("ascii")


def to_epl(img, gap_dots=24):
    """EPL2. `q` sets label width and `Q` sets form length + gap — without them the printer
    keeps whatever the last job left behind, which on a shared printer means your 1.5in
    drawer labels inherit a 4x6in shipping format and feed a blank label per print."""
    data, rb, H = _raster(img)
    W = img.size[0]
    return (b"\nN\n" + b"q%d\n" % W + b"Q%d,%d\n" % (H, gap_dots)
            + b"GW0,0,%d,%d," % (rb, H) + data + b"\nP1\n")


# The address printed into every drawer QR code is a SETTING (Settings > Label printer >
# "App address for drawer QR codes"), not code, because reprinting a cabinet full of
# labels to change a hostname is the expensive kind of mistake.
def label_base():
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import settings
    return settings.get("label_base_url")


def qr_text(drawer):
    """What a drawer's QR code holds: a link the phone camera opens when the app's address
    is set, otherwise the bare CKB:<drawer> form only the in-app scanner understands."""
    base = label_base()
    return f"{base}/b/{drawer}" if base else f"CKB:{drawer}"


def send(payload, printer=None, host=None, port=9100, outfile=None):
    if outfile:
        pathlib.Path(outfile).write_bytes(payload)
        return f"wrote {len(payload)} bytes → {outfile}"
    if host:
        import socket
        with socket.create_connection((host, port), timeout=8) as s:
            s.sendall(payload)
        return f"sent {len(payload)} bytes → {host}:{port}"
    if printer:
        import win32print
        h = win32print.OpenPrinter(printer)
        try:
            win32print.StartDocPrinter(h, 1, ("CK label", None, "RAW"))
            win32print.StartPagePrinter(h)
            win32print.WritePrinter(h, payload)
            win32print.EndPagePrinter(h)
            win32print.EndDocPrinter(h)
        finally:
            win32print.ClosePrinter(h)
        return f"sent {len(payload)} bytes → {printer}"
    raise SystemExit("no destination: pass --printer, --host or --outfile")


def list_printers():
    try:
        import win32print
        ps = [p[2] for p in win32print.EnumPrinters(
            win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS)]
    except Exception as e:
        return [f"(could not enumerate: {e})"]
    return ps


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cabinet", nargs="?", help="e.g. C3; omit for every drawer")
    ap.add_argument("--size", default=DEFAULT_SIZE, choices=list(SIZES))
    ap.add_argument("--lang", default="zpl", choices=["zpl", "epl"])
    ap.add_argument("--printer"); ap.add_argument("--host"); ap.add_argument("--port", type=int, default=9100)
    ap.add_argument("--outfile"); ap.add_argument("--preview", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--test", action="store_true", help="print ONE label, then calibration tips")
    ap.add_argument("--darkness", type=int, default=None, help="ZPL ~SD 0-30")
    a = ap.parse_args()

    if a.list:
        print("printers visible to this box:")
        for p in list_printers():
            mark = "  <- looks like the Zebra" if "zebra" in p.lower() or "zp4" in p.lower() else ""
            print("  " + p + mark)
        sys.exit(0)

    con = sqlite3.connect(DB)
    sql = ("SELECT id, contents_hint FROM bins WHERE parent_bin_id IS NOT NULL "
           + ("AND parent_bin_id=? " if a.cabinet else "") + "ORDER BY id")
    rows = con.execute(sql, (a.cabinet,) if a.cabinet else ()).fetchall()
    if a.limit:
        rows = rows[:a.limit]
    if not rows:
        sys.exit("no drawers found")

    if a.preview:
        out = HERE / "label_preview"
        out.mkdir(exist_ok=True)
        for bid, hint in rows[:6]:
            render(bid, hint, a.size).save(out / f"{bid}.png")
        sheet = Image.new("1", (render(rows[0][0], None, a.size).size[0],
                                render(rows[0][0], None, a.size).size[1] * min(6, len(rows))), 1)
        for i, (bid, hint) in enumerate(rows[:6]):
            im = render(bid, hint, a.size)
            sheet.paste(im, (0, i * im.size[1]))
        sheet.save(out / "_sheet.png")
        w, h = render(rows[0][0], None, a.size).size
        print(f"{min(6,len(rows))} preview PNGs → {out}  ({w}x{h}px @ {DPI}dpi = {a.size}in)")
        print("nothing was printed")
        sys.exit(0)

    if a.test:
        rows = rows[:1]
    enc = to_zpl if a.lang == "zpl" else to_epl
    payload = b"".join(enc(render(bid, hint, a.size), *([a.darkness] if a.lang == "zpl" else []))
                       for bid, hint in rows)
    w, h = render(rows[0][0], None, a.size).size
    print(f"{len(rows)} label(s), {a.lang.upper()}, {a.size}in = {w}x{h} dots @ {DPI}dpi")
    print(send(payload, a.printer, a.host, a.port, a.outfile))
    if a.test:
        print("\nIf that came out misaligned or fed a blank label, calibrate for THIS roll:")
        print("  hold Feed until the LED flashes twice, release — auto media calibration")
        print("  still wrong? try --lang epl (ZP450s ship in both firmwares)")
