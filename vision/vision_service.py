#!/usr/bin/env python3
"""CK Inventory — vision identification endpoint. Stdlib only.

    POST /vision   {"image_b64": "<base64 jpeg>"}
      200 -> {"candidate","confidence","reasoning","model","elapsed_ms"}
      4xx/5xx -> {"error": "..."}   with NO "candidate" key, ever.

WHY THIS EXISTS: the Google key can live on a different machine from the inventory app.
Rather than copy a credential onto another box, the image travels here and only the verdict
goes back. The app can also load this module in-process when it has a key of its own.

THE ONE INVARIANT — a service that is DOWN must not look like a part that cannot be identified.
Those are different facts and the operator must not see them as the same one. Every failure path
returns non-2xx AND omits "candidate", so the caller re-queues instead of telling him his part is
a mystery. There is deliberately no default/empty candidate anywhere in this file: a plausible
empty answer is worse than an error, because it is indistinguishable from a real low-confidence
identification. Enforced by test_vision.py case 4.

THE ANSWER IS A SUGGESTION. It is confirm/reject fodder that leaves identity_state='probable'.
A black SOT-23-6 is compatible with thousands of parts and the model will still sound certain,
so confidence is clamped and never allowed to reach 1.0 from this path.
"""
import base64, binascii, json, os, sys, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# The moving alias by default: a pinned model name expires (gemini-2.5-flash now 404s for
# new keys) and the failure looks exactly like a bad key.
MODEL     = os.environ.get("CK_VISION_MODEL", "gemini-flash-latest")
API_KEY   = os.environ.get("GOOGLE_API_KEY", "")
# PROVIDER "gemini" (Google, free tier with a free key) or "openai": any OpenAI-compatible
# chat API that takes images -- Ollama on your own computer (free, offline), OpenRouter,
# OpenAI, LM Studio. For "openai", MODEL must name a vision-capable model.
PROVIDER  = os.environ.get("CK_AI_PROVIDER", "gemini")
AI_BASE   = os.environ.get("CK_AI_BASE_URL", "").rstrip("/")   # e.g. http://localhost:11434/v1
AI_KEY    = os.environ.get("CK_AI_API_KEY", "")
TIMEOUT   = float(os.environ.get("CK_VISION_TIMEOUT", "45"))
MAX_BYTES = int(os.environ.get("CK_VISION_MAX_BYTES", str(12 * 1024 * 1024)))
BIND      = os.environ.get("CK_VISION_BIND", "0.0.0.0")
MAX_CONF  = 0.95   # never 1.0 from a photo — see module docstring

# HOW A PART IS NAMED. Shared by /vision and /name so a photo guess and a considered name
# follow one rule. The operator: "we don't need every IC number, but enough to find it later
# and know what it is" -- the old rule ("a short name an electronics person would use")
# produced "Adafruit breakout board" for an Adafruit MicroSD breakout, and "Magnetic door
# switch" while the reasoning itself cited the MC-31B printed on the label.
NAME_RULE = (
    "NAME RULES: 2 to 7 words, at most 48 characters -- what the operator would type to find "
    "it in a drawer. Shape: [brand, if printed or in the title] + [what it SPECIFICALLY is] + "
    "[the ONE identifier a person would search: the main chip or module number such as "
    "TP4056, VL53L0X, AS5600, MC-31B, or the product line] + [one defining spec ONLY if it "
    "tells it apart, e.g. 0.1uF 50V, 32GB, 0.96 inch]. Be specific about function: "
    "'MicroSD Card Breakout', never just 'breakout board'. LEAVE OUT every other IC number, "
    "orderable-code suffixes, pack counts, colours, and marketing words such as compatible, "
    "for Arduino, high quality, upgraded. Never put an identifier in the name that you "
    "cannot read in the image or find in the text given. Good: 'Adafruit MicroSD Card "
    "Breakout', 'TP4056 USB-C LiPo Charger Module', 'MC-31B Magnetic Door Switch', "
    "'SanDisk Ultra 32GB microSD Card'."
)

PROMPT = (
    "You are identifying a workshop part from a photo for a parts inventory. Reply with ONLY "
    'compact JSON: {"candidate":"<the name, per the NAME RULES below>",'
    '"confidence":<0..1>,"reasoning":"<12 words max, cite the marking or package>",'
    '"text_seen":["<every legible string, verbatim>"],'
    '"quantity":{"count":<whole number or null>,"text":"<the printed words it came from>"}}. '
    "READ ANY TEXT IN THE IMAGE FIRST. Bag labels, printed part numbers, silkscreen, "
    "manufacturer names, values and package codes. Copy them into text_seen EXACTLY as "
    "printed - do not translate, expand, correct or interpret them, and do not invent text "
    "you cannot actually read. Use [] if there is genuinely no legible text. "
    "Then let that text drive the candidate: a label that says what the part is beats any "
    "inference from its shape. "
    "QUANTITY: only when the label PRINTS how many pieces are in this package, such as "
    "'Qty: 5', '10 PCS', 'Pack of 25' or '100 ct', put that number in quantity.count and "
    "copy those printed words into quantity.text. Never count the objects in the picture, "
    "and never use a part number, a value (10K, 5V, 100mm), a size, a date or a barcode "
    "number. If no piece count is printed, quantity.count is null. "
    "If you cannot tell, use confidence 0.2 and say what is ambiguous. Prefer the package "
    "and any printed marking over guessing a function. " + NAME_RULE
)

NAME_PROMPT = (
    "Name this part for a workshop parts inventory. You get EVIDENCE gathered by the "
    "inventory -- barcode/ASIN lookups, purchase-history titles, text already read off the "
    "part, an earlier photo guess, the operator's current name -- and photos when there are "
    "any. Purchase titles are long marketing copy: extract from them, do not copy them. When "
    "a photo or label disagrees with a purchase title about WHAT the part is, trust what is "
    "printed on the part and say so. Reply with ONLY compact JSON: "
    '{"name":"<per the NAME RULES>","why":"<15 words max: which evidence decided it>",'
    '"confidence":<0..1>,"text_seen":["<every string you read in the photos, verbatim>"],'
    '"manufacturer":"<brand/maker if printed or in a title, else empty>",'
    '"mpn":"<the ONE main part/model number a search would use, e.g. TP4056, VL53L0X, '
    'MC-31B; empty if none>",'
    '"category":"<one of: sensor, microcontroller, power, motor & driver, display, '
    'connector, cable, wireless & RF, storage, LED & lighting, passive, mechanical, '
    'fastener, tool, module>",'
    '"keywords":["<6-12 short search terms someone might type to find it: what it does, '
    'common synonyms and abbreviations (time of flight, ToF, distance), the interface '
    '(I2C, SPI, USB-C), other printed identifiers (vendor product numbers like Adafruit '
    'PID 3317)>"],'
    '"description":"<one or two plain sentences, max 220 characters: what it is and what '
    'it is used for, so someone who has never seen it knows. No marketing. NO numbers, ratings or part numbers in this sentence -- every figure goes in specs.>",'
    '"specs":["<key specs PRINTED on the label, board or in a title, short form: 6-12V, '
    '10000 RPM, 2.54mm pitch, 26AWG, 100mm, I2C, 3.3-5V, 30 pcs. Only what you can read '
    'or find in the evidence.>"]}. Keywords are for FINDING the part later -- by a person or by another '
    'program asking whether one is already in stock. Never put an identifier in them '
    'that is not in the evidence or readable in a photo. '
    + NAME_RULE
)

STATS = {"ok": 0, "fail": 0, "started": time.time(), "last_error": None, "last_ok_ms": None}


class Upstream(Exception):
    """Anything that means 'we could not get an answer'. Never a low-confidence answer."""


def sniff(raw: bytes) -> str:
    if raw[:3] == b"\xff\xd8\xff":                     return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":                return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":    return "image/webp"
    if raw[:2] in (b"II", b"MM"):                      return "image/tiff"
    raise Upstream("payload is not a recognisable image (jpeg/png/webp/tiff)")


# THE COUNT PRINTED ON THE LABEL. The model reads "10 PCS" off a bag as easily as the part
# number, and the stow form was still starting at 1. It is taken only when the model also
# hands back the printed words, those words contain the same number standing alone, and a
# quantity word sits with it. That is what separates "Qty: 5" from 10K, 5V, 100mm and
# M3x10, which a model asked for "a quantity" will happily offer. Anything else is None: an
# absent count leaves the box alone, a wrong one fills a drawer with a number nobody typed.
_QTY_WORD = r"(?:qty|quantity|pcs?|pieces?|packs?|pk|count|ct|units?|ea|each)"


def label_qty(got):
    """-> (count, printed words) or (None, "")."""
    import re
    q = got.get("quantity") if isinstance(got, dict) else None
    if not isinstance(q, dict):
        return None, ""
    n, words = q.get("count"), q.get("text")
    if isinstance(n, bool) or not isinstance(n, (int, float)) or n != int(n):
        return None, ""
    n = int(n)
    if not (1 <= n <= 100000) or not isinstance(words, str) or not words.strip():
        return None, ""
    words = " ".join(words.split())[:60]
    low = words.lower().replace(",", "")
    num = r"(?<![\w.])%d(?!\d|\.\d)" % n
    if not re.search(num + r"\s*-?\s*" + _QTY_WORD + r"\b", low) and \
       not re.search(r"\b" + _QTY_WORD + r"\b\W{0,3}(?:of\s+)?" + num, low):
        return None, ""
    return n, words


def identify(image_b64: str) -> dict:
    if not configured():
        raise Upstream("no AI is configured for this service")
    s = (image_b64 or "").strip()
    if not s:
        raise Upstream("image_b64 was empty")
    if s.startswith("data:"):                    # tolerate a data: URL
        s = s.split(",", 1)[-1]
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as e:
        raise Upstream(f"image_b64 is not valid base64: {e}")
    if not raw:
        raise Upstream("image_b64 decoded to zero bytes")
    if len(raw) > MAX_BYTES:
        raise Upstream(f"image too large: {len(raw)} bytes > {MAX_BYTES}")
    mime = sniff(raw)

    t0 = time.time()
    text = generate([{"text": PROMPT},
                     {"inline_data": {"mime_type": mime,
                                      "data": base64.b64encode(raw).decode()}}], 2048)
    elapsed = int((time.time() - t0) * 1000)
    got = _json(text)

    name = str(got.get("candidate") or "").strip()
    if not name:
        # The model answered but named nothing. That is still "no identification" and must
        # NOT become a blank candidate the operator sees as a verdict.
        raise Upstream("gemini produced no candidate name")
    try:
        conf = float(got.get("confidence", 0.2))
    except (TypeError, ValueError):
        conf = 0.2
    # Verbatim strings only. The model is told not to interpret them, and anything that is
    # not a plain string is dropped rather than coerced -- a hallucinated object in this
    # field would look exactly like a real marking to everything downstream.
    seen = got.get("text_seen") or []
    if isinstance(seen, str):
        seen = [seen]
    seen = [str(x).strip()[:120] for x in seen
            if isinstance(x, (str, int, float)) and str(x).strip()][:12]
    qty, qty_text = label_qty(got)
    return {
        "text_seen":  seen,
        "quantity":   qty,            # printed on the label, or None; never counted by eye
        "quantity_text": qty_text,
        "candidate":  name[:200],
        "confidence": round(max(0.0, min(MAX_CONF, conf)), 3),
        "reasoning":  str(got.get("reasoning") or "").strip()[:300],
        "model":      MODEL,
        "elapsed_ms": elapsed,
        "identity_state": "probable",   # explicit: this NEVER confirms an identity
    }


def configured():
    return bool(AI_BASE) if PROVIDER == "openai" else bool(API_KEY)


def generate(parts, max_tokens=2048):
    """Send text + images to the configured model and return its text reply.

    `parts` is a list of {"text": ...} and {"inline_data": {"mime_type", "data"}}, the
    Gemini shape; for an OpenAI-compatible API it is translated to content parts with
    data: URLs. Any failure is Upstream -- never an empty answer.
    """
    if PROVIDER == "openai":
        if not AI_BASE:
            raise Upstream("no AI address is set (CK_AI_BASE_URL / Settings)")
        content = []
        for p in parts:
            if "text" in p:
                content.append({"type": "text", "text": p["text"]})
            else:
                d = p["inline_data"]
                content.append({"type": "image_url", "image_url": {
                    "url": f"data:{d['mime_type']};base64,{d['data']}"}})
        body = json.dumps({"model": MODEL, "temperature": 0.1, "max_tokens": max_tokens,
                           "messages": [{"role": "user", "content": content}]}).encode()
        headers = {"Content-Type": "application/json"}
        if AI_KEY:
            headers["Authorization"] = "Bearer " + AI_KEY
        req = urllib.request.Request(AI_BASE + "/chat/completions", data=body,
                                     method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=max(TIMEOUT, 120)) as r:
                payload = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise Upstream(f"AI HTTP {e.code}: {(e.read() or b'')[:300].decode('utf-8', 'replace')}")
        except Exception as e:
            raise Upstream(f"AI unreachable: {type(e).__name__}: {e}")
        try:
            text = (payload["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            raise Upstream("AI returned no answer")
    else:
        if not API_KEY:
            raise Upstream("no Google API key is set")
        body = json.dumps({"contents": [{"parts": parts}],
                           "generationConfig": {"temperature": 0.1,
                                                "maxOutputTokens": max_tokens,
                                                "responseMimeType": "application/json"}}).encode()
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{MODEL}:generateContent?key={API_KEY}")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                payload = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise Upstream(f"gemini HTTP {e.code}: {(e.read() or b'')[:300].decode('utf-8', 'replace')}")
        except Exception as e:
            raise Upstream(f"gemini unreachable: {type(e).__name__}: {e}")
        cands = payload.get("candidates") or []
        if not cands:
            fb = (payload.get("promptFeedback") or {}).get("blockReason")
            raise Upstream(f"gemini returned no candidates{f' (blocked: {fb})' if fb else ''}")
        text = "".join(p.get("text", "") for p in
                       ((cands[0].get("content") or {}).get("parts") or [])).strip()
    if not text:
        raise Upstream("the model returned empty text")
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1].rsplit("```", 1)[0]
    return text.strip()


def _json(text):
    """The first JSON object in a reply. Local models like to wrap it in prose."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        a, b = text.find("{"), text.rfind("}")
        if a >= 0 and b > a:
            try:
                return json.loads(text[a:b + 1])
            except json.JSONDecodeError:
                pass
    raise Upstream(f"the model did not return JSON: {text[:200]}")


def _image_part(image_b64: str) -> dict:
    s = (image_b64 or "").strip()
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as e:
        raise Upstream(f"image is not valid base64: {e}")
    if not raw or len(raw) > MAX_BYTES:
        raise Upstream("image empty or too large")
    return {"inline_data": {"mime_type": sniff(raw), "data": base64.b64encode(raw).decode()}}


def name_part(evidence: dict, images: list) -> dict:
    """A considered NAME from everything the inventory knows, not one photo.

    The evidence is assembled by the inventory app (barcode lookups, purchase titles, text
    already read off the part); this only adds the model and keeps the key here. Same
    failure contract as /vision: no answer -> Upstream -> 502, never a blank name.
    """
    if not configured():
        raise Upstream("no AI is configured for this service")
    if not evidence and not images:
        raise Upstream("nothing to name it from")
    parts = [{"text": NAME_PROMPT},
             {"text": "EVIDENCE:\n" + json.dumps(evidence, ensure_ascii=False)[:6000]}]
    for im in (images or [])[:3]:
        parts.append(_image_part(im))
    t0 = time.time()
    got = _json(generate(parts, 4096))
    name = " ".join(str(got.get("name") or "").split())
    if not name:
        raise Upstream("gemini produced no name")
    try:
        conf = float(got.get("confidence", 0.3))
    except (TypeError, ValueError):
        conf = 0.3
    seen = got.get("text_seen") or []
    seen = [str(x).strip()[:120] for x in (seen if isinstance(seen, list) else [seen])
            if isinstance(x, (str, int, float)) and str(x).strip()][:20]
    kw = got.get("keywords") or []
    kw = [str(x).strip()[:40] for x in (kw if isinstance(kw, list) else [kw])
          if isinstance(x, (str, int, float)) and str(x).strip()][:12]
    return {"name": name[:80], "why": str(got.get("why") or "").strip()[:200],
            "text_seen": seen,
            "manufacturer": str(got.get("manufacturer") or "").strip()[:60],
            "mpn": str(got.get("mpn") or "").strip()[:60],
            "category": str(got.get("category") or "").strip().lower()[:40],
            "keywords": kw,
            "description": " ".join(str(got.get("description") or "").split())[:260],
            "specs": [str(x).strip()[:40] for x in (got.get("specs") or [])
                      if isinstance(x, (str, int, float)) and str(x).strip()][:10]
                     if isinstance(got.get("specs"), list) else [],
            "confidence": round(max(0.0, min(MAX_CONF, conf)), 3),
            "model": MODEL, "elapsed_ms": int((time.time() - t0) * 1000)}


LAYOUT_PROMPT = (
    "You are looking at parts storage: a drawer cabinet, a bin rack, a cart with hanging "
    "bins, or a box with compartments: a photo of it, or its product page. Work out how its "
    "drawers, bins or compartments (all called 'drawers' below) are laid out on the FRONT "
    "FACE, so an inventory app can draw it and number every one. Count carefully, row by "
    "row, top to bottom; use the product text (e.g. '39 drawers', '24 bins') to check your "
    "total. If the photo shows the frame without its bins, use the product text. Drawers "
    "come in at most two sizes: 'small' (the most common, narrowest) and 'large'. "
    "Reply with ONLY compact JSON: "
    '{"name":"<maker and model if known, else a plain description, under 50 chars>",'
    '"total":<drawers you counted>,'
    '"stated_total":<drawer count the product text states, or null>,'
    '"large_span":<how many small-drawer widths one large drawer takes: 1, 2 or 3>,'
    '"rows":[{"height":<row height in small-drawer heights, e.g. 1 or 1.7>,'
    '"runs":[["small",6]] }],'
    '"confidence":<0..1>,"notes":"<anything you were unsure of, 20 words max>"}. '
    "Each row's runs go left to right, e.g. [[\"large\",1],[\"small\",4],[\"large\",1]]. "
    "If one side of a cart or cabinet is hidden, describe only what you can see and say so "
    "in notes.")


def layout_part(images: list, page_text: str = "") -> dict:
    """Propose a cabinet's drawer layout from photos and/or product-page text.

    A PROPOSAL: the app shows it, the person corrects it, and only then is anything created.
    """
    if not configured():
        raise Upstream("no AI is configured for this service")
    if not images and not page_text:
        raise Upstream("nothing to read the layout from")
    parts = [{"text": LAYOUT_PROMPT}]
    if page_text:
        parts.append({"text": "PRODUCT PAGE TEXT:\n" + page_text[:6000]})
    for im in (images or [])[:3]:
        parts.append(_image_part(im))
    t0 = time.time()
    got = _json(generate(parts, 4096))
    rows = got.get("rows")
    if not isinstance(rows, list) or not rows:
        raise Upstream("the model described no rows of drawers")
    return {"name": " ".join(str(got.get("name") or "").split())[:60],
            "rows": rows, "large_span": got.get("large_span"),
            "total": got.get("total"), "stated_total": got.get("stated_total"),
            "confidence": got.get("confidence"),
            "notes": " ".join(str(got.get("notes") or "").split())[:200],
            "model": MODEL, "elapsed_ms": int((time.time() - t0) * 1000)}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/healthz"):
            return self._send(200, {"ok": True, "model": MODEL,
                                    "key_present": configured(), "provider": PROVIDER,
                                    "uptime_s": int(time.time() - STATS["started"]),
                                    "served_ok": STATS["ok"], "served_fail": STATS["fail"],
                                    "last_error": STATS["last_error"],
                                    "last_ok_ms": STATS["last_ok_ms"]})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        route = self.path.split("?")[0]
        if route not in ("/vision", "/name", "/layout"):
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            STATS["fail"] += 1
            return self._send(400, {"error": "empty body"})
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError as e:
            STATS["fail"] += 1
            return self._send(400, {"error": f"body is not JSON: {e}"})
        try:
            if route == "/name":
                out = name_part(req.get("evidence") or {}, req.get("images_b64") or [])
            elif route == "/layout":
                out = layout_part(req.get("images_b64") or [], req.get("page_text") or "")
            else:
                out = identify(req.get("image_b64") or req.get("image") or "")
        except Upstream as e:
            STATS["fail"] += 1; STATS["last_error"] = str(e)[:300]
            # 502: we could not obtain an answer. NOT an unidentifiable part. No 'candidate'.
            return self._send(502, {"error": str(e)[:400], "model": MODEL})
        except Exception as e:
            STATS["fail"] += 1; STATS["last_error"] = f"{type(e).__name__}: {e}"[:300]
            return self._send(500, {"error": f"{type(e).__name__}: {e}"[:400], "model": MODEL})
        STATS["ok"] += 1; STATS["last_ok_ms"] = out["elapsed_ms"]
        return self._send(200, out)

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8079
    if not configured():
        print("WARNING: no AI configured (GOOGLE_API_KEY, or CK_AI_PROVIDER=openai with "
              "CK_AI_BASE_URL) — every request will 502 (by design)",
              file=sys.stderr, flush=True)
    print(f"CK vision → http://{BIND}:{port}/vision  model={MODEL}", flush=True)
    ThreadingHTTPServer((BIND, port), H).serve_forever()
