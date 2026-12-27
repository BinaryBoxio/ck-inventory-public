"""CK Inventory settings: everything that differs between one workshop and the next.

Nothing machine-specific lives in the code. A printer address, an API key, the URL a
label's QR code opens, where help requests go: each is a setting, edited from the app's
Settings tab or set in the environment.

Where a value comes from, highest first:
  1. the environment, CKI_<KEY> (for example CKI_PRINTER_HOST). The Settings tab shows
     these as "set by the server" and cannot change them.
  2. settings.json beside the database, written by the Settings tab. Owner-only
     permissions, and it is never copied anywhere by this app.
  3. the default below.

SECRETS ARE WRITE-ONLY. The Settings tab can save, replace or clear a key, but it never
reads one back: GET reports only whether it is set. A browser that once held the token
must not be able to walk away with every key the workshop owns.
"""
import json, os, pathlib, re, threading

HERE = pathlib.Path(__file__).resolve().parent
FILE = HERE / "settings.json"
_LOCK = threading.Lock()

# Where "Send a request" goes when a workshop has not chosen its own relay. It is the
# maintainer's relay (see relay/request_relay.py). Left empty, the button says so plainly
# instead of pretending a message went somewhere.
DEFAULT_REQUEST_RELAY = ""

AI = "AI (naming parts, reading cabinets)"

# For kind "choice": the allowed values and what the Settings tab calls them.
CHOICES = {"ai_provider": [
    ("gemini", "Google Gemini (free tier)"),
    ("openai", "OpenAI-compatible: Ollama on your computer, OpenRouter, OpenAI"),
    ("helper", "A helper on another machine"),
    ("off", "Off"),
]}

# key: (group, label, kind, default, help). kind: text | secret | int | url | cidrs | choice
SPEC = {
    "printer_host": ("Label printer", "Printer address", "text", "",
                     "Host or IP of a label printer that accepts raw ZPL on a TCP port "
                     "(most networked Zebras, or a USB printer behind a raw-9100 forwarder)."),
    "printer_port": ("Label printer", "Printer port", "int", 9100,
                     "Raw printing port, almost always 9100."),
    "label_base_url": ("Label printer", "App address for drawer QR codes", "url", "",
                       "The address phones use to reach this app, e.g. "
                       "https://inventory.example.com. Drawer QR codes open <this>/b/<drawer>. "
                       "Empty: QR codes hold just the drawer id, which the in-app scanner "
                       "reads but a phone camera cannot open. Changing it means reprinting "
                       "labels."),
    "ai_provider": (AI, "Which AI", "choice", "gemini",
                    "Names parts from photos and reads a cabinet's drawer layout. "
                    "Google Gemini has a free tier: a free key, no card. Ollama runs a model "
                    "on your own computer for free, with nothing leaving it."),
    "google_api_key": (AI, "Google Gemini API key", "secret", "",
                       "Free from aistudio.google.com > Get API key. Only the photos you "
                       "take and the text of the part are sent."),
    "ai_base_url": (AI, "OpenAI-compatible address", "url", "",
                    "For 'OpenAI-compatible'. Ollama on this computer: "
                    "http://localhost:11434/v1 . OpenRouter: https://openrouter.ai/api/v1"),
    "ai_api_key": (AI, "OpenAI-compatible API key", "secret", "",
                   "Leave empty for Ollama. OpenRouter and OpenAI need one."),
    "ai_model": (AI, "Model name", "text", "",
                 "Empty uses gemini-flash-latest for Gemini. For OpenAI-compatible it must "
                 "be a model that reads images, e.g. gemma3 or qwen2.5vl in Ollama."),
    "vision_helper_url": (AI, "Vision helper address", "url", "",
                          "For 'A helper on another machine': the address of a running "
                          "vision/vision_service.py, so the key lives on that machine."),
    "upcitemdb_key": ("Barcode lookup", "UPCitemdb API key (optional)", "secret", "",
                      "Without a key the free trial lookup is used (about 100 a day). "
                      "A paid key from upcitemdb.com raises that."),
    "request_relay_url": ("Help and requests", "Request relay address", "url", "",
                          "Where 'Send a request' delivers. Empty uses the project "
                          "maintainer's relay. Run relay/request_relay.py to receive "
                          "requests yourself."),
    "trusted_write_nets": ("Advanced", "Networks allowed to write via MCP without the token",
                           "cidrs", "127.0.0.0/8,::1/128",
                           "Comma-separated networks. Anything outside them needs the "
                           "token to change stock through the MCP server."),
}

# Older single-purpose files and variables, still honoured so an existing install keeps
# working without anyone touching it.
_LEGACY_FILES = {"google_api_key": "google_api_key.txt",
                 "label_base_url": "label_base_url.txt"}
_LEGACY_ENV = {"google_api_key": ("GOOGLE_API_KEY", "GEMINI_API_KEY")}


def _read_file():
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:
        # A corrupt settings file must not silently become "nothing configured".
        raise RuntimeError(f"settings.json is unreadable: {type(e).__name__}: {e}")


def _env(key):
    v = os.environ.get("CKI_" + key.upper())
    if v:
        return v
    for name in _LEGACY_ENV.get(key, ()):
        if os.environ.get(name):
            return os.environ[name]
    return None


def source(key):
    if _env(key) is not None:
        return "environment"
    if key in _read_file():
        return "settings"
    lf = _LEGACY_FILES.get(key)
    if lf and (HERE / lf).exists() and (HERE / lf).read_text(encoding="utf-8").strip():
        return "file"
    return "default"


def get(key):
    if key not in SPEC:
        raise KeyError(key)
    kind, default = SPEC[key][2], SPEC[key][3]
    v = _env(key)
    if v is None:
        v = _read_file().get(key)
    if v is None:
        lf = _LEGACY_FILES.get(key)
        if lf and (HERE / lf).exists():
            v = (HERE / lf).read_text(encoding="utf-8").strip() or None
    if v is None:
        v = default
    if kind == "int":
        try:
            return int(v)
        except (TypeError, ValueError):
            return default
    v = str(v).strip()
    if kind == "choice" and not v:
        v = default
    if kind == "url":
        v = v.rstrip("/")
    if key == "request_relay_url" and not v:
        v = DEFAULT_REQUEST_RELAY
    return v


_HOST = re.compile(r"^[A-Za-z0-9.:\-\[\]]{1,253}$")


def _validate(key, value):
    kind = SPEC[key][2]
    if kind == "int":
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{SPEC[key][1]}: must be a whole number")
        if not 1 <= n <= 65535:
            raise ValueError(f"{SPEC[key][1]}: out of range")
        return n
    value = str(value).strip()
    if len(value) > 500:
        raise ValueError(f"{SPEC[key][1]}: too long")
    if not value:
        return value
    if kind == "url" and not re.match(r"^https?://[^\s]+$", value):
        raise ValueError(f"{SPEC[key][1]}: must start with http:// or https://")
    if key == "printer_host" and not _HOST.match(value):
        raise ValueError(f"{SPEC[key][1]}: a host name or IP address only")
    if kind == "choice" and value not in [v for v, _ in CHOICES[key]]:
        raise ValueError(f"{SPEC[key][1]}: not one of the choices")
    if kind == "cidrs":
        import ipaddress
        for part in value.split(","):
            try:
                ipaddress.ip_network(part.strip(), strict=False)
            except ValueError:
                raise ValueError(f"{SPEC[key][1]}: {part.strip()!r} is not a network")
    return value


def update(values=None, clear=()):
    """Save some settings. Returns the keys actually changed.

    An empty string for a SECRET means "leave it as it is": the form shows secrets blank,
    so submitting the form untouched must not wipe them. Clearing a secret is explicit.
    """
    values, changed = dict(values or {}), []
    for k in list(values) + list(clear):
        if k not in SPEC:
            raise ValueError(f"unknown setting {k!r}")
        if _env(k) is not None:
            raise ValueError(f"{SPEC[k][1]} is set by the server's environment "
                             f"(CKI_{k.upper()}) and cannot be changed here")
    with _LOCK:
        cur = _read_file()
        for k, v in values.items():
            if SPEC[k][2] == "secret" and (v is None or str(v).strip() == ""):
                continue
            v = _validate(k, v)
            if cur.get(k) != v:
                cur[k] = v
                changed.append(k)
        for k in clear:
            if k in cur:
                del cur[k]
                changed.append(k)
        if changed:
            tmp = FILE.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cur, f, indent=1)
            os.replace(tmp, FILE)
            try:
                os.chmod(FILE, 0o600)
            except OSError:
                pass
    return changed


def describe():
    """What the Settings tab shows. Secrets: whether set, never the value."""
    out = []
    for k, (group, label, kind, default, help_) in SPEC.items():
        v = get(k)
        row = {"key": k, "group": group, "label": label, "kind": kind, "help": help_,
               "source": source(k), "locked": _env(k) is not None}
        if kind == "secret":
            row["set"] = bool(v)
            if v:
                row["hint"] = "ends in " + v[-4:] if len(v) >= 12 else "set"
        else:
            row["value"] = v
        if kind == "choice":
            row["options"] = [{"value": a, "label": b} for a, b in CHOICES[k]]
        out.append(row)
    return out


def install_id():
    """A random id for this install, so a maintainer can tell requests from one workshop
    apart from another without learning anything about it."""
    cur = _read_file()
    if cur.get("_install_id"):
        return cur["_install_id"]
    import secrets
    iid = secrets.token_hex(6)
    with _LOCK:
        cur = _read_file()
        cur.setdefault("_install_id", iid)
        tmp = FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cur, f, indent=1)
        os.replace(tmp, FILE)
    return cur["_install_id"]
