#!/usr/bin/env python3
"""End-to-end check of a FRESH install: copy the app to a temp folder, start it with an
empty database, and drive the HTTP API the phone uses.

    python tests/test_public.py

Exit 0 only if every check passed. Nothing is printed on a real printer, no email is
sent and no AI is called: those need your own printer, relay and key, and the last lines
say so (NOT MEASURED) rather than letting a pass imply them.
"""
import json, os, pathlib, shutil, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ckinv-test-"))
    for d in ("service", "vision", "relay"):
        shutil.copytree(ROOT / d, tmp / d, ignore=shutil.ignore_patterns(
            "inventory.db*", "token.txt", "settings.json", "photos", "__pycache__",
            "access.log", "certs"))
    port = free_port()
    env = dict(os.environ)
    for k in list(env):
        if k.startswith("CKI_") or k in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
            del env[k]
    proc = subprocess.Popen([sys.executable, "app.py", str(port)], cwd=tmp / "service",
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/", timeout=1)
                break
            except Exception:
                time.sleep(0.25)
        token = (tmp / "service" / "token.txt").read_text().strip()

        def call(path, body=None, auth=True):
            data = json.dumps(body).encode() if body is not None else None
            r = urllib.request.Request(base + path, data=data,
                                       method="POST" if data is not None else "GET")
            r.add_header("Content-Type", "application/json")
            if auth:
                r.add_header("X-CK-Token", token)
            try:
                return json.loads(urllib.request.urlopen(r, timeout=30).read())
            except urllib.error.HTTPError as e:
                return {"_status": e.code}

        check("new database created", (tmp / "service" / "inventory.db").exists())
        check("API refuses without the token", call("/api/bins", auth=False).get("_status") == 401)

        # settings
        st = call("/api/settings")
        keys = {s["key"]: s for s in st.get("settings", [])}
        check("settings listed", "printer_host" in keys and "ai_provider" in keys)
        r = call("/api/settings", {"values": {"printer_host": "bad host; rm -rf"}})
        check("bad printer address refused", r.get("ok") is False)
        r = call("/api/settings", {"values": {"printer_port": "70000"}})
        check("out-of-range port refused", r.get("ok") is False)
        r = call("/api/settings", {"values": {"google_api_key": "test-key-0123456789abcd"}})
        check("secret saved", r.get("ok") and "google_api_key" in r.get("changed", []))
        g = {s["key"]: s for s in call("/api/settings")["settings"]}["google_api_key"]
        check("secret never read back", g.get("set") and "value" not in g
              and "test-key-0123456789abcd" not in json.dumps(call("/api/settings")))
        r = call("/api/settings", {"values": {"google_api_key": ""}})
        g = {s["key"]: s for s in call("/api/settings")["settings"]}["google_api_key"]
        check("blank secret keeps the saved key", g.get("set"))
        call("/api/settings", {"clear": ["google_api_key"]})
        g = {s["key"]: s for s in call("/api/settings")["settings"]}["google_api_key"]
        check("secret can be removed", not g.get("set"))
        r = call("/api/settings", {"values": {"ai_provider": "nonsense"}})
        check("unknown AI provider refused", r.get("ok") is False)

        # cabinets
        lib = call("/api/library")
        check("a fresh install has no cabinet designs of anyone else's",
              lib.get("designs") == [] and lib.get("blocks") == [], lib)
        check("drawer sizes can be added to the library",
              call("/api/library", {"action": "add_block", "name": "Small drawer",
                                    "w": 2.5, "h": 1.6, "unit": "in"}).get("ok"))
        check("a duplicate drawer size is refused",
              call("/api/library", {"action": "add_block", "name": "small drawer",
                                    "w": 1, "h": 1}).get("ok") is False)
        # Drawn in the designer: 5 rows of 6 small over 3 rows of 3 large, on a 15 x 18.6 in
        # cabinet. Given out of order on purpose: the server numbers top row first, left
        # to right, whatever order the blocks were dropped in.
        blocks = [{"x": 2.5 * i, "y": 1.6 * r, "w": 2.5, "h": 1.6, "type": "Small drawer"}
                  for r in range(5) for i in range(6)]
        blocks += [{"x": 5.0 * i, "y": 8.0 + 2.7 * r, "w": 5.0, "h": 2.7, "type": "Large drawer"}
                   for r in range(3) for i in range(3)]
        blocks.reverse()
        drawn = {"v": 2, "unit": "in", "w": 15, "h": 18.6, "blocks": blocks}
        r = call("/api/cabinet", {"id": "C1", "layout": drawn, "label": "Wall cabinet",
                                  "save_design": "39-drawer wall cabinet"})
        check("cabinet drawn in the designer", r.get("ok") and r.get("drawers") == 39
              and r.get("saved_design"), r)
        m = call("/api/map?cabinet=C1")
        first = {b["id"]: b for b in m.get("blocks", [])}
        check("its map draws the 39 blocks where they were put", m.get("free")
              and len(m.get("blocks", [])) == 39 and first.get("C1-01", {}).get("x") == 0
              and first.get("C1-01", {}).get("y") == 0
              and first.get("C1-06", {}).get("x") == 12.5
              and first.get("C1-31", {}).get("kind") == "Large drawer"
              and first.get("C1-31", {}).get("y") == 8.0, m)
        lib = call("/api/library")
        check("the design was saved to the library", len(lib.get("designs", [])) == 1
              and lib["designs"][0]["drawers"] == 39 and lib["designs"][0]["in_use"], lib)
        did = lib["designs"][0]["id"]
        r = call("/api/cabinet", {"id": "C4", "model": did})
        m = call("/api/map?cabinet=C4")
        check("a second cabinet from the saved design", r.get("ok") and r.get("drawers") == 39
              and len(m.get("blocks", [])) == 39, r)
        check("a design in use cannot be deleted",
              call("/api/library", {"action": "delete_design", "id": did}).get("ok") is False)
        over = {"v": 2, "unit": "in", "w": 10, "h": 10, "blocks": [
            {"x": 0, "y": 0, "w": 4, "h": 4, "type": "Bin"},
            {"x": 3, "y": 3, "w": 4, "h": 4, "type": "Bin"}]}
        check("overlapping blocks refused",
              call("/api/cabinet", {"id": "C5", "layout": over}).get("ok") is False)
        out = {"v": 2, "unit": "mm", "w": 100, "h": 100, "blocks": [
            {"x": 80, "y": 0, "w": 40, "h": 40, "type": "Bin"}]}
        check("a block sticking out refused",
              call("/api/cabinet", {"id": "C5", "layout": out}).get("ok") is False)
        check("nothing made by the refused layouts", not call("/api/map?cabinet=C5").get("found"))
        lay = "1 large, 4 small, 1 large\n4 small\n3 large @1.5\nlarge = 2 wide"
        r = call("/api/cabinet", {"id": "C2", "layout_text": lay, "dry_run": True})
        check("layout text preview", r.get("ok") and r.get("drawers") == 13 and r.get("dry_run"), r)
        check("preview created nothing", not call("/api/map?cabinet=C2").get("found"))
        r = call("/api/cabinet", {"id": "C2", "layout_text": lay, "label": "Bench"})
        m = call("/api/map?cabinet=C2")
        check("cabinet from layout text", r.get("ok") and m.get("drawers") == 13
              and m.get("cols") == 8, m)
        check("bad layout line refused",
              call("/api/cabinet", {"id": "C3", "layout_text": "six drawers"}).get("ok") is False)
        check("duplicate cabinet refused", call("/api/cabinet", {"id": "C1", "drawers": 4}).get("ok") is False)
        r = call("/api/cabinet", {"id": "S1", "drawers": 4})
        check("plain drawer-count cabinet", r.get("ok") and r.get("drawers") == 4)
        r = call("/api/cabinet_layout", {"url": "http://127.0.0.1:1/x"})
        check("product link to a private address refused", r.get("ok") is False)

        # stow, use, labels
        r = call("/api/stow", {"name": "M3 x 8 socket head screw", "bin": "C1-01", "qty": 50})
        check("stow a part", r.get("ok") and r.get("item_id"), r)
        iid = r.get("item_id")
        r = call("/api/use", {"item_id": iid, "qty": 5})
        check("used some", r.get("ok") and r.get("on_hand") == 45, r)
        check("cannot use more than on hand",
              call("/api/use", {"item_id": iid, "qty": 999}).get("ok") is False)
        r = call("/api/print", {"bin": "C1-01", "dry_run": True})
        check("label preview", r.get("ok") and r.get("dry_run") and r.get("bytes", 0) > 1000, r)
        r = call("/api/print", {"bin": "C1-01"})
        check("print without a printer says so", r.get("ok") is False and "printer" in r.get("error", ""), r)

        # dividers: one drawer, two compartments, either one tag or one per part
        r = call("/api/divide", {"drawer": "C1-31", "split": "front-back"})
        check("drawer divided front / back", r.get("ok") and
              [p["id"] for p in r.get("compartments", [])] == ["C1-31-F", "C1-31-B"], r)
        check("dividing it twice refused",
              call("/api/divide", {"drawer": "C1-31", "split": "left-right"}).get("ok") is False)
        check("a cabinet cannot be divided",
              call("/api/divide", {"drawer": "C1", "split": "front-back"}).get("ok") is False)
        check("13 sections refused",
              call("/api/divide", {"drawer": "C1-32", "split": "13"}).get("ok") is False)
        r = call("/api/stow", {"name": "Brushless motor 2216", "bin": "C1-31-B", "qty": 2})
        check("stow into the back compartment", r.get("ok"), r)
        motor = r.get("item_id")
        cell = {b["id"]: b for b in call("/api/map?cabinet=C1").get("blocks", [])}.get("C1-31", {})
        check("map shows the drawer in use, back part filled", cell.get("items") == 1
              and [(p["code"], p["items"]) for p in cell.get("parts", [])] == [("F", 0), ("B", 1)], cell)
        d = call("/api/drawer?id=C1-31")
        check("drawer sheet lists it as in the back", d.get("count") == 1
              and d["items"][0].get("compartment") == "back" and not d.get("is_container"), d)
        r = call("/api/print", {"bin": "C1-31", "dry_run": True})
        check("one label for the divided drawer names the part",
              r.get("ok") and (r.get("hint") or "").startswith("B: Brushless"), r)
        r = call("/api/print", {"bin": "C1-31-B", "dry_run": True})
        check("a label for the back compartment alone says BACK over the part",
              r.get("ok") and r.get("title") == "C1-31 BACK"
              and (r.get("hint") or "").startswith("Brushless"), r)
        r = call("/api/print", {"bin": "C1-31-F", "dry_run": True})
        check("a label for the empty front says FRONT, empty",
              r.get("ok") and r.get("title") == "C1-31 FRONT" and r.get("hint") == "empty", r)
        r = call("/api/move", {"item_id": motor, "from": "C1-31-B", "to": "C1-31-F"})
        check("moved front", r.get("ok") and r.get("from") == "C1-31-B", r)
        r = call("/api/divide", {"drawer": "C1-31", "split": "none"})
        d = call("/api/drawer?id=C1-31")
        check("removing dividers puts parts back in the drawer", r.get("ok") and r.get("moved") == 1
              and d.get("count") == 1 and d["items"][0].get("bin") == "C1-31"
              and not d.get("compartments"), d)
        r = call("/api/divide", {"drawer": "C1-32", "split": "3"})
        check("three sections", [p["id"] for p in r.get("compartments", [])] ==
              ["C1-32-1", "C1-32-2", "C1-32-3"], r)

        # Amazon CSV
        csv_text = ("Website,Order ID,Order Date,Currency,Unit Price,ASIN,Quantity,Order Status,Product Name\n"
                    "Amazon.com,TEST-1001,2026-01-05T10:00:00Z,USD,12.99,B0TESTAAA1,2,Closed,M3 heat-set inserts 100 pcs\n"
                    "Amazon.com,TEST-1001,2026-01-05T10:00:00Z,USD,8.50,B0TESTAAA2,1,Closed,PLA filament 1kg\n"
                    "Amazon.com,TEST-1002,2026-02-01T10:00:00Z,USD,5.00,B0TESTAAA3,1,Cancelled,Cancelled thing\n")
        r = call("/api/import_amazon_csv", {"csv": csv_text, "dry_run": True})
        check("CSV preview", r.get("ok") and r.get("lines") == 2 and r.get("skipped", {}).get("cancelled") == 1, r)
        r = call("/api/import_amazon_csv", {"csv": csv_text})
        check("CSV import", r.get("ok") and r.get("purchases_added") == 2, r)
        r = call("/api/import_amazon_csv", {"csv": csv_text})
        check("re-import adds nothing", r.get("ok") and r.get("new_lines") == 0, r)
        check("not an order file refused",
              call("/api/import_amazon_csv", {"csv": "a,b\n1,2\n"}).get("ok") is False)
        rp = call("/api/recent_purchases?days=100000")
        check("imported purchases offered after a scan",
              any("heat-set" in (p.get("description") or "") for p in rp.get("purchases", [])), rp)

        # requests
        r = call("/api/request", {"kind": "feature", "message": "hi"})
        check("too-short request refused", r.get("ok") is False)
        call("/api/settings", {"values": {"request_relay_url": f"http://127.0.0.1:{free_port()}"}})
        r = call("/api/request", {"kind": "feature", "message": "Please add a thing."})
        check("unreachable relay reported, not claimed sent", r.get("ok") is False and "nothing was sent" in r.get("error", ""), r)

        # AI not configured: says so, does not pretend
        call("/api/settings", {"values": {"ai_provider": "gemini"}})
        r = call("/api/cabinet_layout", {"images_b64": ["aGVsbG8="]})
        check("AI not set up is reported", r.get("ok") is False and "Settings" in r.get("error", ""), r)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    print("NOT MEASURED: a real label printed, a real email sent, a real AI answer "
          "(photo naming, cabinet reading). Test those from the Settings tab.")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
