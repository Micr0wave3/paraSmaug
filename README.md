# paraSmaug

paraSmaug is a self-hosted inventory for electronic components bought from LCSC.

You scan the QR code on an LCSC bag with your phone (or later with a dedicated camera device). The server then looks up the part on LCSC and saves:

| Field | Example |
|---|---|
| What it is (type) | Resistors › Chip Resistor - Surface Mount |
| Value | 10kΩ (plus specs: ±1% 75V 100mW …) |
| Footprint | 0603 |
| Amount left | 87 |

It also stores the LCSC number, manufacturer part number, maker, description, a datasheet link, an optional storage location and notes.

The server is a single Python file that uses only the standard library, so it has no dependencies. All data is kept in one SQLite file, `data/parts.db`.

## Files

```
server.py            the whole backend: web server, LCSC lookup, SQLite database, API
static/index.html    the phone web app (scanner + inventory list)
static/vendor/jsQR.js  QR decoder (jsQR 1.4.0, Apache-2.0)
test_server.py       tests: python -m unittest test_server
Dockerfile, docker-compose.yml
```

## Run it on the home server

**With Docker (recommended):**

```sh
git clone https://github.com/Micr0wave3/paraSmaug.git
cd paraSmaug
docker compose up -d --build
```

**Or with plain Python 3.8+:**

```sh
python3 server.py
```

The server listens on two ports:

| Port | Use |
|---|---|
| **8443** | `https://<server-ip>:8443`. Use this on the phone; it gives the **live camera** (see [HTTPS](#https--live-camera)) |
| 8000 | `http://<server-ip>:8000`. Plain http, for scanner devices and the API. Phones get photo mode here |

The startup log prints the exact https address. On the phone, use the browser's "Add to Home screen" to get an app icon.

To back up, copy the `data/` folder. It holds `parts.db` and the `tls/` certificates. To move the inventory to a new server, copy that folder over.

### Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PARTS_PORT` | `8000` | http port |
| `PARTS_HTTPS_PORT` | `8443` | https port |
| `PARTS_HTTPS` | `auto` | `auto`: create certificates with openssl. `off`: http only |
| `PARTS_HOSTNAMES` | *(empty)* | Extra names or IPs for the certificate, comma-separated. The LAN IP and hostname are detected automatically |
| `PARTS_DATA` | `./data` | Folder for `parts.db` and `tls/` |
| `PARTS_TOKEN` | *(empty)* | Access key. When set, the phone asks for it once, and devices must send it |
| `PARTS_CERT`, `PARTS_KEY` | *(empty)* | Use your own certificate instead of the generated one |

## Scanning with the phone

1. Tap **📷 Scan**.
2. Point the camera at the **QR code**, not the barcode. The QR code also contains the quantity in the bag.
3. Check the part that appears. The quantity is already filled in from the bag. Tap **Add & scan next** to go straight to the next bag.

How the app behaves:
- Scanning a part you already have adds the bag's quantity to the existing count.
- If you scan the **same bag twice**, it warns you so nothing gets counted twice.
- On the list, **−/+** changes the amount by one. Tap a part to set the exact amount, fix the value or footprint, add a location, or delete it.
- **⋯ → Export CSV** downloads the whole list for a spreadsheet or BOM check.
- For a bag with a damaged label, use **+ Add** and type the C-number.

## HTTPS & live camera

Phone browsers only allow the live camera on **https** pages. Over plain `http://`, Scan falls back to **photo mode**: you take a picture of the QR code and the app reads it from the photo.

paraSmaug sets up https by itself. On first start it uses `openssl` to create:

- `data/tls/ca.crt` + `ca.key`: a small **certificate authority** that exists only on your server. It's valid for 10 years.
- `data/tls/server.crt` + `server.key`: the https certificate for the server's LAN IP, hostname and `localhost`, signed by that CA. It's renewed automatically when it gets within 30 days of expiry or when the server's IP changes. The CA stays the same, so phones keep trusting it.

**One-time setup per phone:**

1. Open `http://<server-ip>:8000/https.html`. You can also get there from the app through **⋯ → Live camera / https setup**, or the **Switch to live camera** button in Scan.
2. Download the certificate and install it. The page shows the Android or iPhone steps:
   - **Android:** Settings → search "CA certificate" → Install anyway → pick `paraSmaug-ca.crt`. Use Chrome, because Firefox ignores certificates installed this way.
   - **iPhone:** download it in Safari → Settings → Profile Downloaded → Install. Then Settings → General → About → **Certificate Trust Settings** → turn on *paraSmaug local CA*.
3. Open `https://<server-ip>:8443` and add it to your home screen.

If you don't want to install the certificate, open the https address and accept the browser warning (**Advanced → Proceed**). The camera works either way.

Things to know:
- **Docker:** `docker-compose.yml` uses `network_mode: host` so the server can see its real LAN IP. On Docker Desktop (Windows/Mac), use the commented `ports:` lines instead and set `PARTS_HOSTNAMES=<server-ip>`.
- **Plain Python:** `openssl` must be installed (`sudo apt install openssl`). Without it, only http runs.
- If you reach the server by another name, for example `nas.lan` or a Tailscale IP, add it to `PARTS_HOSTNAMES` and restart. The certificate is reissued with that name.
- `ca.key` can issue certificates that your phone trusts, so keep the `data/` folder private.
- Already have a reverse proxy with a real certificate (Caddy, Nginx Proxy Manager, Traefik …)? Point it at port 8000 and set `PARTS_HTTPS=off`.

## API (for the scanner device)

Your future camera device only has to read the QR code and send the raw text:

```sh
curl -X POST http://<server-ip>:8000/api/scan \
  -H "Content-Type: application/json" \
  -d '{"code": "{pbn:PICK2104150042,on:SO2104150031,pc:C25804,pm:0603WAF1002T5E,qty:100,mc:,cc:1}"}'
```

The body can also be just the raw scanned text, sent without JSON. The responses are:

- `200 {"ok":true,"status":"added","added":100,"part":{...}}` when the part was added.
- `409 {"status":"duplicate",...}` when this exact bag was already scanned. Send `"force": true` to add it anyway.
- `422` when the scanned text has no LCSC part number in it.

Optional fields: `"qty"` overrides the bag quantity, and `"location"` sets a storage location. If `PARTS_TOKEN` is set, send it in an `X-Token: <key>` header.

Here is a minimal Raspberry Pi example (`pip install opencv-python requests`):

```python
import cv2, requests, time
cam, qr, last = cv2.VideoCapture(0), cv2.QRCodeDetector(), None
while True:
    ok, frame = cam.read()
    text, *_ = qr.detectAndDecode(frame) if ok else ("",)
    if text and text != last:
        r = requests.post("http://<server-ip>:8000/api/scan", json={"code": text})
        print(r.status_code, r.json().get("part", {}).get("value"), r.json().get("error", ""))
        last = text
    time.sleep(0.05)
```

Other endpoints:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/parts?q=10k 0603` | List or search parts |
| POST | `/api/lookup` `{code}` | Preview a scan without saving it |
| POST | `/api/parts` `{lcsc, qty, location?}` | Add stock |
| PATCH | `/api/parts/C25804` `{delta: -5}` or `{qty, value, footprint, location, notes}` | Change a part |
| DELETE | `/api/parts/C25804` | Remove a part |
| POST | `/api/refresh` `{lcsc?}` | Fetch details from LCSC again |
| GET | `/api/export.csv` | Download a CSV |

## Notes

- Part details come from LCSC's public product-data service, which the website itself uses. If that service changes or the server is offline, you can still add the part with its number and quantity and fill in the details later. **⋯ → Refresh** fetches them again.
- `value` is taken from the main parameter: resistance, capacitance, inductance or frequency. For ICs and other parts without one, the manufacturer part number is used (e.g. `RP2040`). You can edit it.
