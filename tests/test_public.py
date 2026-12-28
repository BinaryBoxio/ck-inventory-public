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

        # Tag-once: an emptied drawer's old tag names what LEFT; a new part there needs a tag.
        # A fake printer on loopback, so these prints really happen and are remembered.
        fake = socket.socket(); fake.bind(("127.0.0.1", 0)); fake.listen(8)
        got = []
        def _printer():
            while True:
                try: s, _ = fake.accept()
                except OSError: return
                data = b""
                while True:
                    k = s.recv(65536)
                    if not k: break
                    data += k
                got.append(len(data)); s.close()
        import threading; threading.Thread(target=_printer, daemon=True).start()
        r = call("/api/settings", {"values": {"printer_host": "127.0.0.1",
                                              "printer_port": fake.getsockname()[1]}})
        check("fake printer set", r.get("ok"), r)
        r = call("/api/stow", {"name": "Lever wire connectors", "bin": "C1-33", "qty": 8})
        lever = r.get("item_id")
        check("new drawer: no tag yet", r.get("ok") and r.get("drawer_labelled") is False, r)
        call("/api/print", {"bin": "C1-33"})
        r = call("/api/stow", {"name": "Lever wire connectors", "bin": "C1-33", "qty": 2, "mode": "add"})
        check("topping up a tagged drawer: tag still right", r.get("ok") and r.get("drawer_labelled") is True, r)
        r = call("/api/move", {"item_id": lever, "from": "C1-33", "to": "C1-34"})
        r = call("/api/stow", {"name": "Ferrite beads", "bin": "C1-33", "qty": 5})
        check("emptied drawer, different part: old tag is stale, print",
              r.get("ok") and r.get("drawer_labelled") is False, r)
        beads = r.get("item_id")
        call("/api/print", {"bin": "C1-33"})
        call("/api/move", {"item_id": beads, "from": "C1-33", "to": "C1-35"})
        r = call("/api/stow", {"name": "Ferrite beads", "bin": "C1-33", "qty": 5})
        check("emptied drawer, same part back: its tag is still right",
              r.get("ok") and r.get("drawer_labelled") is True, r)
        check("the two tags reached the fake printer", len(got) == 2 and all(got), got)
        call("/api/settings", {"values": {"printer_host": ""}}); fake.close()

        # Places: a map of the real space, cabinets pinned on it, labelled areas.
        d = call("/api/places")
        tops = [l["id"] for l in d.get("locations", [])]
        check("no maps on a new install, cabinets offered for pinning",
              d.get("places") == [] and "C1" in tops and len(tops) >= 2, d)
        other = [x for x in tops if x != "C1"][0]
        r = call("/api/place", {"action": "save", "name": "  ", "kind": "room"})
        check("a map needs a name", not r.get("ok"), r)
        r = call("/api/place", {"action": "save", "name": "Garage", "kind": "room", "aspect": 1.4})
        garage = r.get("id")
        check("blank map made", r.get("ok") and r.get("new") and garage and r.get("image_url") is None, r)
        r = call("/api/place", {"action": "save", "name": "garage", "kind": "wall"})
        check("same name twice refused", not r.get("ok"), r)
        r = call("/api/place", {"action": "save", "id": garage, "image": "data:image/png;base64,iVBORw0KGgo="})
        check("a picture that is not a JPEG is refused", not r.get("ok"), r)
        r = call("/api/place", {"action": "save", "id": garage, "image": "data:image/jpeg;base64,/9j/2Q==",
                                "aspect": 1.25, "span_m": 5.0})
        check("scan picture saved with its real width", r.get("ok") and (r.get("image_url") or "").startswith("/photos/place-"), r)
        pins = [{"kind": "area", "label": "North wall", "color": "amber", "x": 0.0, "y": 0.0, "w": 1.0, "h": 0.3},
                {"kind": "area", "label": "By the door", "color": "blue", "x": 0.05, "y": 0.05, "w": 0.3, "h": 0.2},
                {"kind": "cabinet", "ref": "C1", "x": 0.1, "y": 0.08, "w": 0.16, "h": 0.12},
                {"kind": "cabinet", "ref": other, "x": 0.6, "y": 0.6, "w": 0.16, "h": 0.12}]
        r = call("/api/place", {"action": "pins", "id": garage, "pins": pins})
        check("two cabinets and two areas pinned", r.get("ok") and r.get("pins") == 4 and r.get("moved") == [], r)
        for why, bad in [("a cabinet that does not exist", [dict(pins[2], ref="ZZ9")]),
                         ("the same cabinet twice", [pins[2], pins[2]]),
                         ("a pin sticking out of the map", [dict(pins[2], x=0.95)]),
                         ("an area with no label", [dict(pins[0], label="  ")]),
                         ("a drawer, not a cabinet", [dict(pins[2], ref="C1-01")]),
                         ("a position that is not a number", [dict(pins[2], x="left")])]:
            r = call("/api/place", {"action": "pins", "id": garage, "pins": bad})
            check("refused: " + why, not r.get("ok") and r.get("error"), r)
        g = [x for x in call("/api/places")["places"] if x["id"] == garage][0]
        check("after the refusals the map still holds what was saved",
              len(g["pins"]) == 4 and g["aspect"] == 1.25 and g["span_m"] == 5.0
              and [x["kind"] for x in g["pins"]] == ["area", "area", "cabinet", "cabinet"], g)
        d = call("/api/drawer?id=C1-33")
        check("a drawer says where it is: the map, and the SMALLEST area its cabinet sits in",
              d.get("where") == {"place_id": garage, "place": "Garage", "cabinet": "C1", "area": "By the door"}, d.get("where"))
        d = call("/api/drawer?id=" + other)
        check("a cabinet outside every area has a place and no area",
              (d.get("where") or {}).get("place") == "Garage" and d["where"]["area"] is None, d.get("where"))
        r = call("/api/place", {"action": "save", "name": "Bench shelves", "kind": "shelf", "aspect": 0.8})
        bench = r.get("id")
        r = call("/api/place", {"action": "pins", "id": bench, "pins": [dict(pins[2], x=0.4, y=0.4)]})
        check("pinning a cabinet on another map moves it, and says so",
              r.get("ok") and r.get("moved") == [{"ref": "C1", "was_in": "Garage"}], r)
        d = call("/api/places")
        on = {x["name"]: [n["ref"] for n in x["pins"] if n["kind"] == "cabinet"] for x in d["places"]}
        check("it is on one map only", on == {"Garage": [other], "Bench shelves": ["C1"]}, on)
        before = call("/api/stats")
        r = call("/api/place", {"action": "delete", "id": bench})
        d = call("/api/drawer?id=C1-33")
        check("deleting a map removes only the map", r.get("ok") and r.get("pins_removed") == 1
              and d.get("found") and d.get("where") is None and call("/api/stats") == before, [r, d.get("where")])
        r = call("/api/place", {"action": "pins", "id": bench, "pins": []})
        check("a deleted map cannot be written to", not r.get("ok"), r)

        # add new storage: one tote, and the purchases it can be matched to
        sp = call("/api/storage_purchases")
        check("no order history is said as that, not as nothing matching",
              sp.get("ok") and sp.get("orders_loaded") == 0 and sp.get("purchases") == [], sp)
        st0 = call("/api/stats")
        r = call("/api/cabinet", {"id": "T91", "single": True, "kind": "tote", "label": "Black tote", "dry_run": True})
        check("a tote can be checked first, and that creates nothing",
              r.get("ok") and r.get("dry_run") and r.get("single") and call("/api/stats") == st0, r)
        r = call("/api/cabinet", {"id": "T91", "single": True, "kind": "tote", "label": "Black tote"})
        d = call("/api/drawer?id=T91")
        check("one tote is added as one container with no drawers",
              r.get("ok") and r.get("single") and r.get("drawers") == 0 and d.get("found"), [r, d])
        bl = call("/api/bins")
        check("it is listed with the cabinets and has no drawers of its own",
              any(x["id"] == "T91" for x in bl["cabinets"])
              and not any(x["parent_bin_id"] == "T91" for x in bl["drawers"]), bl["cabinets"])
        r = call("/api/cabinet", {"id": "T91", "single": True, "kind": "tote"})
        check("refused: an id already in use", r.get("ok") is False and "in use" in r.get("error", ""), r)
        r = call("/api/cabinet", {"id": "T92", "single": True, "kind": "shed"})
        check("refused: a single container that is not a tote, box or bin",
              r.get("ok") is False and call("/api/drawer?id=T92").get("found") is not True, r)
        r = call("/api/cabinet", {"id": "G1", "layout_text": "6 small\n6 small\n3 large",
                                  "label": "Grid test", "save_design": "Grid test",
                                  "source_note": "from order TEST-9: a cabinet"})
        lib = call("/api/library")
        check("rows by columns makes the drawers and keeps the design for next time",
              r.get("ok") and r.get("drawers") == 15 and r.get("saved_design")
              and any(x["name"] == "Grid test" and x["drawers"] == 15 for x in lib["designs"]), [r, lib.get("designs")])
        r = call("/api/cabinet", {"id": "G2", "model": r.get("saved_design")})
        check("the next one like it is one tap from the saved design",
              r.get("ok") and r.get("drawers") == 15, r)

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

        # add new storage: match it to a purchase
        sp = call("/api/storage_purchases")
        check("with orders loaded and none of them storage, the list is empty and says orders exist",
              sp.get("orders_loaded") == 2 and sp.get("count") == 0, sp)
        more = ("Website,Order ID,Order Date,Currency,Unit Price,ASIN,Quantity,Order Status,Product Name\n"
                "Amazon.com,TEST-2001,2026-03-01T10:00:00Z,USD,39.99,B0TESTCAB1,2,Closed,Hardware Storage Cabinet with 44 Drawers\n"
                "Amazon.com,TEST-2001,2026-03-01T10:00:00Z,USD,9.99,B0TESTCAB2,1,Closed,Robin Cabin Binder\n")
        call("/api/import_amazon_csv", {"csv": more})
        sp = call("/api/storage_purchases")
        got = [p["description"] for p in sp.get("purchases", [])]
        check("a storage purchase is offered, with its listing link; a near-miss word is not",
              got == ["Hardware Storage Cabinet with 44 Drawers"]
              and sp["purchases"][0].get("url_exact") and "B0TESTCAB1" in (sp["purchases"][0].get("url") or ""), sp)
        sp = call("/api/storage_purchases?q=filament")
        check("searching looks through every purchase, not only storage",
              [p["description"] for p in sp.get("purchases", [])] == ["PLA filament 1kg"], sp)
        page0 = (tmp / "service" / "pwa" / "index.html").read_text(encoding="utf-8")
        check("the page has the add-storage sheet, three ways in, and the device camera",
              'id="addBox"' in page0 and all(('id="%s"' % b) in page0 for b in
                                             ("setAddBtn", "wallAddBtn", "stowAddBtn"))
              and 'id="cabCamIn" type="file" accept="image/*" capture="environment"' in page0, None)

        # the count, filled for you: from the order a scan is paired with
        hs = [p for p in rp.get("purchases", []) if "heat-set" in (p.get("description") or "")]
        check("a recent purchase carries its piece count: 2 bought x 100 in a pack",
              hs and hs[0].get("pieces") == 200 and "2 bought x 100" in hs[0].get("pieces_from", ""), hs)
        pla = [p for p in rp.get("purchases", []) if "PLA" in (p.get("description") or "")]
        check("a line with no pack size counts what was ordered, no more",
              pla and pla[0].get("pieces") == 1, pla)
        lk = call("/api/lookup?code=B0TESTAAA1")
        check("a scan matched to an order by its code brings the count with it",
              lk.get("found_in") == "history" and lk.get("line_id") and lk.get("pieces") == 200
              and "from the order" in lk.get("pieces_from", ""), lk)
        sg = call("/api/suggest?limit=1&q=" + urllib.request.quote("M3 heat-set inserts"))
        check("a name match offers the same count",
              sg.get("suggestions") and sg["suggestions"][0].get("pieces") == 200, sg)
        sys.path.insert(0, str(tmp / "service"))
        sys.path.insert(0, str(tmp / "vision"))
        import tools as _tools, vision_service as _vs
        po = _tools.pieces_of
        check("a mixed kit is never multiplied out",
              po("758PCS M3 Hex Socket Screw Assortment Kit", 1)["pieces"] == 1
              and po("22pcs Servo Extension Cable 5 Types", 1)["pieces"] == 1)
        check("two different counts in one title are not guessed between",
              po("2 Pack 10 Pcs widgets", 3)["pieces"] == 3
              and "not guessed" in po("2 Pack 10 Pcs widgets", 3)["pieces_from"])
        check("a part number or a spec is not a pack size",
              po("CR2032 Pack", 1)["pieces"] == 1 and po("ASA Filament 1.75mm 1KG", 1)["pieces"] == 1
              and po("PWM Fan 140mm 3000", 3)["pieces"] == 3)
        check("an order with no usable quantity gives no count, not a 1",
              po("x", None)["pieces"] is None and po("x", 1.5)["pieces"] is None
              and po("x", 0)["pieces"] is None)
        check("a pack size the importer captured is used as it is",
              po("TP4056", 2, 10)["pieces"] == 20)
        # ... and from the label in the photo
        lq = lambda count, text: _vs.label_qty({"quantity": {"count": count, "text": text}})[0]
        check("a printed count is read: 10 PCS, Qty: 5, Pack of 25, 100pcs, QTY 1,000",
              [lq(10, "10 PCS"), lq(5, "Qty: 5"), lq(25, "Pack of 25"), lq(100, "100pcs"),
               lq(1000, "QTY 1,000")] == [10, 5, 25, 100, 1000])
        check("refused: a value, a voltage or a size offered as a count (10K, 5V 2A, M3x10)",
              [lq(10, "10K"), lq(5, "5V 2A"), lq(10, "M3x10")] == [None, None, None])
        check("refused: a count that is not the number in the printed words",
              lq(10, "100 PCS") is None and lq(10, "Qty: 5") is None)
        check("refused: no printed words, a string, a fraction, zero, no answer at all",
              [lq(10, ""), lq("10", "10 pcs"), lq(2.5, "2.5 pcs"), lq(0, "0 pcs"), lq(None, "")]
              == [None] * 5 and _vs.label_qty({})[0] is None
              and _vs.label_qty({"quantity": 7})[0] is None)
        page = (tmp / "service" / "pwa" / "index.html").read_text(encoding="utf-8")
        check("the stow form has the note under the quantity box and both sources feed it",
              'id="qtyHint"' in page and page.count('offerQty("order"') == 3
              and page.count('offerQty("label"') == 2, None)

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
          "(photo naming, the count read off a label, cabinet reading). Test those from "
          "the Settings tab.")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
