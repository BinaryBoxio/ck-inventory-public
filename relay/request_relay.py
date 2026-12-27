"""CK Inventory request relay: receives "Send a request" from any install and emails it.

Runs on the maintainer's server (or yours, if you want requests from your own installs).
Stdlib only. Who receives the mail, and the SMTP account that sends it, come from the
ENVIRONMENT, so neither ever appears in the code:

    RELAY_TO          where requests are delivered (required)
    RELAY_SMTP_HOST   SMTP server (required), RELAY_SMTP_PORT (default 587, STARTTLS)
    RELAY_SMTP_USER / RELAY_SMTP_PASS   login, if the server needs one
    RELAY_FROM        From: address (default RELAY_SMTP_USER)
    RELAY_BIND        default 127.0.0.1 -- put a TLS reverse proxy in front of it
    RELAY_LOG         JSONL of every request received (default ./requests.jsonl)

    python request_relay.py 8090

Routes:  GET /health   -> {"ok": true} only when it is configured to send
         POST /request -> {"ok": true, "ticket": "..."} once the mail server took it

A request that could not be emailed is still written to RELAY_LOG and the caller is TOLD
it was not delivered. Abuse limits: 5 per hour per address, 200 per day in total, 4,000
characters per message.
"""
import datetime, json, os, secrets, smtplib, sys, threading, time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TO = os.environ.get("RELAY_TO", "")
HOST = os.environ.get("RELAY_SMTP_HOST", "")
PORT = int(os.environ.get("RELAY_SMTP_PORT", "587"))
USER = os.environ.get("RELAY_SMTP_USER", "")
PASS = os.environ.get("RELAY_SMTP_PASS", "")
FROM = os.environ.get("RELAY_FROM", USER)
BIND = os.environ.get("RELAY_BIND", "127.0.0.1")
LOG = os.environ.get("RELAY_LOG", "requests.jsonl")
KINDS = {"api_access": "API access", "feature": "Feature idea", "bug": "Bug",
         "question": "Question", "other": "Other"}

_lock = threading.Lock()
_per_ip, _all = {}, []


def configured():
    return bool(TO and HOST and FROM)


def _limited(ip):
    now = time.time()
    with _lock:
        hits = [t for t in _per_ip.get(ip, []) if now - t < 3600]
        _all[:] = [t for t in _all if now - t < 86400]
        if len(hits) >= 5 or len(_all) >= 200:
            return True
        hits.append(now)
        _per_ip[ip] = hits
        _all.append(now)
    return False


def _clean(v, n):
    return " ".join(str(v or "").split())[:n] if n <= 200 else str(v or "")[:n]


def send(req, ticket):
    msg = EmailMessage()
    kind = KINDS.get(req["kind"], "Other")
    msg["Subject"] = f"[CK Inventory] {kind} request {ticket}"
    msg["From"] = FROM
    msg["To"] = TO
    if req.get("reply_to"):
        msg["Reply-To"] = req["reply_to"]
    msg.set_content(
        f"{kind} request {ticket}\n"
        f"From: {req.get('name') or '(no name given)'}\n"
        f"Reply to: {req.get('reply_to') or '(none given: cannot be answered)'}\n"
        f"Install: {req.get('install_id')}  app {req.get('app_version')}\n"
        f"\n{req['message']}\n")
    with smtplib.SMTP(HOST, PORT, timeout=20) as s:
        s.starttls()
        if USER:
            s.login(USER, PASS)
        s.send_message(msg)


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _ip(self):
        # Behind a reverse proxy the real address is in X-Forwarded-For; trust it only
        # when the connection itself comes from localhost (the proxy).
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1") and self.headers.get("X-Forwarded-For"):
            ip = self.headers["X-Forwarded-For"].split(",")[0].strip()
        return ip

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/healthz"):
            return self._send(200, {"ok": configured()})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/request":
            return self._send(404, {"ok": False, "error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if not 0 < n <= 16384:
            return self._send(413, {"ok": False, "error": "empty or too large"})
        try:
            body = json.loads(self.rfile.read(n))
        except Exception:
            return self._send(400, {"ok": False, "error": "not JSON"})
        msg = str(body.get("message") or "").strip()
        if body.get("kind") not in KINDS or not 5 <= len(msg) <= 4000:
            return self._send(400, {"ok": False, "error": "kind and a 5-4000 character message"})
        if _limited(self._ip()):
            return self._send(429, {"ok": False, "error": "too many requests, try later"})
        reply = _clean(body.get("reply_to"), 200)
        if reply and ("@" not in reply or "\n" in reply or "\r" in reply):
            reply = ""
        req = {"kind": body["kind"], "message": msg, "reply_to": reply or None,
               "name": _clean(body.get("name"), 80) or None,
               "install_id": _clean(body.get("install_id"), 24),
               "app_version": _clean(body.get("app_version"), 16)}
        ticket = datetime.datetime.utcnow().strftime("%y%m%d") + "-" + secrets.token_hex(3)
        delivered, err = False, None
        if configured():
            try:
                send(req, ticket)
                delivered = True
            except Exception as e:
                err = type(e).__name__
        else:
            err = "relay not configured"
        with _lock, open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": datetime.datetime.utcnow().isoformat(timespec="seconds"),
                                "ticket": ticket, "delivered": delivered, "error": err,
                                "ip": self._ip(), **req}) + "\n")
        if not delivered:
            return self._send(502, {"ok": False, "error": "could not deliver it: " + err})
        return self._send(200, {"ok": True, "ticket": ticket})

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8090
    if not configured():
        print("WARNING: RELAY_TO / RELAY_SMTP_HOST / RELAY_FROM not all set: every request "
              "will be logged and refused as undelivered", file=sys.stderr, flush=True)
    print(f"CK Inventory request relay -> http://{BIND}:{port}", flush=True)
    ThreadingHTTPServer((BIND, port), H).serve_forever()
