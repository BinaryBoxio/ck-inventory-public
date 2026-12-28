# CK Inventory

A parts inventory for a workshop, run from your phone. Scan a part, put it in a drawer,
and find it again later, along with what it cost, when you bought it, and where to
reorder it.

## Why I built it

I built CK Inventory to manage my own workshop's inventory. I build electronics, drones
and machines, and the parts for all of it — sensors, boards, connectors, screws, springs,
lead screws — came from years of Amazon orders and lived in a wall of drawer cabinets.
I could never answer the two questions that matter at the bench: **do I already have
one, and which drawer is it in?** So I bought things twice and lost time hunting for the
ones I had.

The answer had to cost less effort than the hunting, so the whole app is built around
my phone's camera:

- **Unpacking a delivery:** scan the barcode or take a photo. The app works out what it
  is, offers the matching Amazon order, and tells me which drawer to put it in.
- **Looking for something:** search by name, part number or any word in the title, and
  the app tells me which drawer it is in.
- **Using something:** tap "Used some" and the count stays right, and the app warns me
  when I run low.
- **Labels:** every drawer gets a printed tag with a QR code. Scanning the tag opens the
  drawer in the app.

It started as a tool for one workshop. It is public now so anyone with a garage full of
parts can use it.

— Jesse Kloberdanz

## What it does

- **Stow:** scan a barcode (UPC/EAN, Amazon X00 stickers, DataMatrix), or take a photo.
  The part is named from the barcode database, from your purchase history, or by AI from
  the photo, and you confirm the name. Pick a drawer from a picture of the cabinet.
- **Your purchases:** load your Amazon order history once and every purchase becomes
  searchable. When you scan something new, the app suggests "is it one of these?" from
  what you bought recently, and links the part to its price, date and reorder link.
- **A map of the room:** scan the space with a LiDAR phone (export OBJ, PLY or GLB from
  a scanning app), or use a photo or a blank grid, then **drag each cabinet to where it
  stands** and add labelled areas ("North wall", "Under the bench"). A drawer then says
  which room and which wall, and one tap shows its cabinet on the map. The scan is
  flattened on your phone; only the picture is saved.
- **Cabinets, your own:** nothing is built in. **Add new storage** (on the Wall, on Stow
  and in Settings, phone or desktop) offers every way in: **take a photo** with the
  device's camera and the AI counts the drawers for you to check; **find it in your
  orders** and it reads the layout from the listing; **rows x columns**, dragged out
  like inserting a table; **draw it to size** in the designer (give the cabinet size,
  add your drawer and bin sizes to a library, drag them on, they snap to the edges and
  each other); or **one bin or tote** with no drawers. Save a design and the next
  cabinet like it is one tap. Each cabinet gets a tappable map at its real proportions.
- **Labels:** drawer tags for Zebra-style label printers (ZPL over raw TCP port 9100),
  or printable label sheets for any printer (`service/make_labels.py`).
- **Stock:** counts, "used some", low-stock warnings (your own minimum, or learned from
  use), reservations for projects, a list of what needs attention.
- **For AI agents:** an MCP server (`service/mcp_server.py`) exposes the same inventory
  as tools, so an assistant can answer "do we have M3 heat-set inserts?". Changing stock
  needs the token.
- **Settings tab (⚙):** printer, AI provider, API keys, cabinets, Amazon import and
  "Send a request", all from the phone.

## Quick start

Needs Python 3.10 or newer and two libraries for labels:

```sh
git clone <this repo> ck-inventory
cd ck-inventory
python -m pip install segno pillow
python service/app.py 8077
```

On first start it creates an empty database (`service/inventory.db`) and a random access
token (`service/token.txt`). Open `http://<this computer>:8077/?k=<token>` once on your
phone; the app remembers the token after that.

**The phone camera needs HTTPS.** Browsers only allow the camera on a secure page. The
easiest ways to get one:

- [Tailscale](https://tailscale.com): `tailscale serve --bg 8077` gives the app an HTTPS
  address on your own devices only.
- A Cloudflare Tunnel or any reverse proxy with a certificate.
- Or put `server.crt` and `server.key` in `service/certs/` and start with
  `python service/app.py 8443 --https`, then install the certificate on the phone.

Then, in the app: **⚙ Settings**, add your first cabinet, set up the AI and the printer if
you have one, and load your Amazon order history.

## AI: free options

The AI names parts from photos and reads cabinet layouts. It is optional: without it you
type names yourself. Pick one in Settings > AI:

| Option | Cost | What you need |
|---|---|---|
| **Google Gemini** | Free tier (a daily limit) | A free key from [aistudio.google.com](https://aistudio.google.com) > Get API key. No card. |
| **Ollama on your own computer** | Free, nothing leaves your network | [Ollama](https://ollama.com) and a model that reads images: `ollama pull gemma3`. Address `http://localhost:11434/v1`, model `gemma3`. |
| **OpenRouter, OpenAI, LM Studio** | Depends on the service | Any OpenAI-compatible address, key and a vision model. |
| **A helper on another machine** | — | Run `vision/vision_service.py` where the key lives; only images travel to it. |

Only the photos you take, and the text already known about that part, are sent.

## Amazon purchases, without your Amazon password

Amazon has no order API for personal accounts, and this app never asks for your Amazon
password. Instead, download your own order history and load the file in Settings >
Amazon purchases:

- **Personal account:** Account > *Request your data* > *Your Orders*. Amazon emails a
  zip; open it and pick `Retail.OrderHistory.1.csv`.
- **Amazon Business:** Business Analytics > Reports > orders CSV.

Loading a newer file later only adds orders that are new. Cancelled lines are left out.

## Label printer

Any label printer that accepts ZPL on a raw TCP port (most networked Zebras) works: put
its address in Settings > Label printer and press Test. A USB-only printer works behind a
small raw-9100 forwarder on the computer it is plugged into. Tags are rendered for
1.5 x 0.5 inch labels at 203 dpi.

Set **App address for drawer QR codes** to the HTTPS address your phone uses, so scanning
a tag with the phone's own camera opens that drawer. Without it, tags hold `CKB:<drawer>`,
which the in-app scanner reads.

## Send a request

Settings > Send a request emails the maintainer: ask for API access, suggest a feature,
report a bug, or ask a question. Only what you type is sent, plus a random install id and
the app version. Add a reply address if you want an answer.

Requests go through a small relay (`relay/request_relay.py`). To receive requests from
your own installs instead, run the relay with your own mail settings and put its address
in Settings > Help and requests.

## Your data

Everything stays on the computer that runs the app: one SQLite file
(`service/inventory.db`), your photos (`service/photos/`), and your settings
(`service/settings.json`, owner-only permissions). API keys are write-only in the app:
the Settings tab can save or replace a key but never shows it again.

`python backup.py` takes a consistent copy of the database into `backups/`, keeping 14.
Copy that folder somewhere else as well.

## Tests

```sh
python tests/test_public.py
node tests/test_scan.js        # optional: the LiDAR scan reader, needs Node
node tests/test_qty.js         # optional: the count filled into the stow form
```

Starts the app on a fresh, empty copy and checks settings, cabinets, stowing, labels
(preview only, nothing is printed), Amazon import and requests. Exit 0 means every check
passed; it prints what it did not check.

## Licence

MIT, see [LICENSE](LICENSE). The bundled barcode decoder (`service/pwa/vendor/zxing.js`)
is [ZXing](https://github.com/zxing-js/library), Apache 2.0.

Maintainer: Jesse Kloberdanz, jesse@kaos.cloud
