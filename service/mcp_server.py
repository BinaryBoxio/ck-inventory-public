"""CK Inventory — MCP server. Stdlib only, no dependencies.

Two transports over one dispatcher:
  * stdio      — `python mcp_server.py`            for a session's .mcp.json
  * HTTP       — `python mcp_server.py --http 8078`  for agents on other machines

Registering this with `register_tool` is what makes stock visible to CK Chat, MAT seats
and the VS sessions on both boxes without anyone hand-editing a config.

Read tools are free and autonomous-safe. Mutations touch only our own DB and never money —
the money boundary is a human checking out a cart, and it stays there.
"""
import json, sys, inspect, os, pathlib
from urllib.parse import urlparse, parse_qs
import tools as T

PROTOCOL = "2025-06-18"

DESCRIPTIONS = {
    "inv__categories": "List the part categories in use with item counts, plus how many "
                       "items are still uncategorised.",
    "inv__suggest_purchase": "Given a part's name/description, suggest UNLINKED past "
                             "purchases that look like it, above a confidence floor, so it "
                             "can be linked to the order it came from. Read only; links "
                             "nothing — a human confirms.",
    "inv__rebuild_usage": "Recompute consumption-driven reorder points from the event log. "
                          "Parts never consumed get no reorder point rather than a guess.",
    "inv__where_used": "Given a part, list every project, BOM and shop product that "
                       "references it — the reverse of a BOM. A part used by nothing is a "
                       "normal answer, not an error.",
    "inv__value": "Total value of stock on hand, counting only parts with a real linked "
                  "purchase price. Unpriced and never-counted stock are returned as counts "
                  "beside the number, never folded into it.",
    "inv__search": "Search the workshop parts inventory by name, MPN, value or package "
                   "(e.g. '0.1uF 0603'). Returns stock on hand, reserved, and available. "
                   "Items flagged identity_state != 'confirmed' must NOT be treated as "
                   "stock you have.",
    "inv__check": "Resolve ONE part by item_id, CK QR code, MPN or any barcode alias. Call "
                  "this before deciding use-vs-order. A missing part means UNKNOWN, not zero.",
    "inv__whats_in": "List everything in a bin, by bin id or printed label.",
    "inv__low_stock": "Parts at or below their reorder point, with the auto_cart/alert_only "
                      "action implied by their usage class.",
    "inv__carts_outstanding": "Carts that were filled and never checked out, with value. "
                              "Money sitting still.",
    "inv__reserve": "Reserve qty of a part for a project: name an EXISTING project and a "
                    "quantity. Refuses if the identity is unconfirmed, the quantity is "
                    "unknown, the project is unknown, or you asked for more than is "
                    "AVAILABLE (on hand minus what other projects already hold).",
    "inv__release": "Release a project's reservation of a part back to available. qty "
                    "omitted releases all of it. Refuses when nothing is reserved for "
                    "that project.",
    "inv__consume": "Record that qty of a part was used up. Writes an audit event and feeds "
                    "usage-driven reorder points.",
    "inv__add": "Create an item, optionally with a starting quantity and bin.",
    "inv__move": "Move a part's stock to a different bin.",
    "inv__bom_check": "Take a BOM (list of {mpn, qty, designators}) and split it into what "
                      "is already on the shelf, what is partially covered, and what must be "
                      "ordered. Reserves nothing — returns a plan.",
}

# Anything that changes the world, INCLUDING the physical one. A print consumes the
# operator's label roll and can stick a wrong tag on a drawer -- that is a write even
# though it touches no row. inv__unstow and inv__delete remove stock and items and were
# never listed at all, so both ran unauthenticated from anywhere on the tailnet.
# ADDING A TOOL WITHOUT ADDING IT HERE IS HOW A CAPABILITY ARRIVES UNGATED.
MUTATIONS = {"inv__reserve", "inv__release", "inv__consume", "inv__add", "inv__move",
             "inv__rebuild_usage", "inv__unstow", "inv__delete",
             "inv__print_label"}

_PY_JSON = {"str": "string", "int": "number", "float": "number", "bool": "boolean",
            "list": "array", "dict": "object"}


def schema_for(fn):
    """Derive the input schema from the signature — one source of truth, no drift."""
    props, required = {}, []
    for name, p in inspect.signature(fn).parameters.items():
        typ = "array" if name == "lines" else "string"
        if name in ("qty", "limit"):
            typ = "number"
        props[name] = {"type": typ}
        if p.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": props, "required": required}


def tool_list():
    out = []
    for name, fn in T.TOOLS.items():
        out.append({
            "name": name,
            "description": DESCRIPTIONS.get(name, fn.__doc__ or name),
            "inputSchema": schema_for(fn),
            "annotations": {"readOnlyHint": name not in MUTATIONS,
                            "destructiveHint": False},
        })
    return out


def _token():
    f = pathlib.Path(__file__).resolve().parent / "token.txt"
    try:
        return f.read_text(encoding="utf-8").strip()
    except Exception:
        return None


def authorised(headers, query_token=None):
    """True only when the caller proved it holds the token.

    A MISSING token file means nobody can be authenticated, so mutations are REFUSED
    rather than allowed. A check that cannot measure must fail closed -- that is this
    project's most expensive lesson and it applies to its own auth first.
    """
    import hmac
    want = _token()
    if not want:
        return False
    got = None
    if headers is not None:
        got = headers.get("X-CK-Token") or headers.get("x-ck-token")
    got = got or query_token
    return bool(got) and hmac.compare_digest(str(got), want)


# A front end that already authenticates its users (a dashboard on the same host, for
# example) may forward writes without the token. The networks trusted to do that are a
# setting (Settings > Advanced), localhost by default. Everything outside them needs the
# token to change stock.
import ipaddress


def _trusted_nets():
    import settings
    out = []
    for part in settings.get("trusted_write_nets").split(","):
        try:
            out.append(ipaddress.ip_network(part.strip(), strict=False))
        except ValueError:
            pass
    return out


def _trusted_write_ip(client_ip):
    if not client_ip:
        return False
    try:
        a = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(a in n for n in _trusted_nets())


def dispatch(req, headers=None, query_token=None, client_ip=None):
    mid, method = req.get("id"), req.get("method")
    try:
        if method == "initialize":
            res = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                   "serverInfo": {"name": "ck-inventory", "version": "1.0.0"}}
        elif method in ("tools/list", "notifications/initialized"):
            res = {"tools": tool_list()} if method == "tools/list" else None
        elif method == "tools/call":
            p = req.get("params") or {}
            name = p.get("name")
            if name not in T.TOOLS:
                raise ValueError(f"no such tool: {name}")
            # Writes need the token OR to come from a trusted network
            # (see _trusted_write_ip). Reads stay open because ufw opens this port to LAN
            # and tailnet sessions deliberately, and they are read consumers -- shutting
            # them all out unannounced would break callers the operator relies on.
            if name in MUTATIONS and not (authorised(headers, query_token)
                                          or _trusted_write_ip(client_ip)):
                raise PermissionError(
                    "%s changes stock and requires the token "
                    "(header X-CK-Token, or ?k= on the URL)" % name)
            out = T.TOOLS[name](**(p.get("arguments") or {}))
            res = {"content": [{"type": "text",
                                "text": json.dumps(out, indent=1, default=str)}],
                   "isError": bool(isinstance(out, dict) and out.get("ok") is False)}
        else:
            raise ValueError(f"unknown method: {method}")
    except Exception as e:
        # A tool that fails says so. It never returns a plausible empty result.
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32000, "message": f"{type(e).__name__}: {e}"}}
    if res is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def serve_stdio():
    for line in sys.stdin:
        line = line.lstrip("﻿").strip()      # some clients prepend a UTF-8 BOM
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            # One malformed line must not take the server down with it. Report the parse
            # error on the wire and keep serving.
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32700,
                                                   "message": f"parse error: {e}"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = dispatch(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def serve_http(port):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            resp = dispatch(json.loads(self.rfile.read(n) or "{}"),
                            headers=self.headers,
                            query_token=parse_qs(urlparse(self.path).query)
                                        .get("k", [None])[0],
                            client_ip=self.client_address[0]) or {}
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    print(f"ck-inventory MCP on :{port}", flush=True)
    HTTPServer((os.environ.get("CK_INV_BIND", "0.0.0.0"), port), H).serve_forever()


if __name__ == "__main__":
    if "--http" in sys.argv:
        serve_http(int(sys.argv[sys.argv.index("--http") + 1]))
    else:
        serve_stdio()
