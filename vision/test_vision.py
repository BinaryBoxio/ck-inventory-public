#!/usr/bin/env python3
"""Gate for the vision endpoint. Exit 0 = all hold. Exit code is DERIVED from results.

Case 4 is the one that matters: a DOWN service must be distinguishable from an
unidentifiable part. Every failure must be non-2xx AND carry no 'candidate' key.
"""
import base64, json, sys, urllib.error, urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8079"
R = []

def post(payload, timeout=60):
    req = urllib.request.Request(BASE + "/vision", data=json.dumps(payload).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")

def case(cid, title, fn):
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, f"RAISED {type(e).__name__}: {e}"
    R.append((cid, title, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {cid:4s} {title}\n     {detail}\n")

def c1():
    with urllib.request.urlopen(BASE + "/health", timeout=10) as r:
        h = json.loads(r.read())
    return h.get("key_present") is True, f"health ok, model={h.get('model')}, key_present={h.get('key_present')}"

def c2():
    code, body = post({"image_b64": ""})
    return code >= 400 and "candidate" not in body, f"empty image -> HTTP {code}, candidate absent={('candidate' not in body)}: {body.get('error','')[:80]}"

def c3():
    code, body = post({"image_b64": "!!!not base64!!!"})
    return code >= 400 and "candidate" not in body, f"bad base64 -> HTTP {code}, candidate absent={('candidate' not in body)}"

def c4():
    """THE invariant: non-image garbage must not produce a plausible empty answer."""
    code, body = post({"image_b64": base64.b64encode(b"this is a text file, not a photo").decode()})
    return code >= 400 and "candidate" not in body, f"non-image -> HTTP {code}, candidate absent={('candidate' not in body)} — down != unidentifiable"

def c5():
    code, body = post({})
    return code >= 400 and "candidate" not in body, f"missing field -> HTTP {code}, candidate absent={('candidate' not in body)}"

def c6():
    code, body = post({"image_b64": base64.b64encode(open(sys.argv[2], "rb").read()).decode()}) if len(sys.argv) > 2 else (0, {})
    if not code:
        return False, "no test image supplied (argv[2]) — cannot verify a real identification"
    ok = code == 200 and bool(body.get("candidate")) and 0.0 <= body.get("confidence", -1) <= 0.95
    return ok, f"real photo -> HTTP {code} candidate={body.get('candidate')!r} conf={body.get('confidence')} state={body.get('identity_state')} {body.get('elapsed_ms')}ms"

def c7():
    code, body = post({"image_b64": base64.b64encode(open(sys.argv[2], "rb").read()).decode()}) if len(sys.argv) > 2 else (0, {})
    if not code:
        return False, "no test image supplied"
    return body.get("identity_state") == "probable" and body.get("confidence", 1) < 1.0, \
        f"identity_state={body.get('identity_state')!r} confidence={body.get('confidence')} — never confirmed, never 1.0"

for cid, t, f in [("V1", "health reports a key is present", c1),
                  ("V2", "empty image is an ERROR, not an empty answer", c2),
                  ("V3", "invalid base64 is an ERROR", c3),
                  ("V4", "non-image never yields a candidate (down != unidentifiable)", c4),
                  ("V5", "missing field is an ERROR", c5),
                  ("V6", "a real photo yields a real candidate", c6),
                  ("V7", "answer is a SUGGESTION: probable, confidence < 1.0", c7)]:
    case(cid, t, f)

passed = sum(1 for *_, ok, _ in [(a,b,c,d) for a,b,c,d in R] if ok)
print("=" * 68)
print(f"{passed}/{len(R)} cases pass")
if not R:
    print("ZERO CASES RAN"); sys.exit(1)
sys.exit(0 if passed == len(R) else 1)
