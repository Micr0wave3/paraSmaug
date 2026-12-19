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

Then open `http://<server-ip>:8000` on your phone. In the browser menu, choose "Add to Home screen" to get an app icon.

To back up, copy `data/parts.db`. To move the inventory to a new server, copy that file over.

### Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PARTS_PORT` | `8000` | Port |
| `PARTS_DATA` | `./data` | Folder for `parts.db` |
| `PARTS_TOKEN` | *(empty)* | Access key. When set, the phone asks for it once, and devices must send it |
| `PARTS_CERT`, `PARTS_KEY` | *(empty)* | Certificate and key files. When set, the server uses **https** |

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

### Live camera vs photo mode

Phone browsers only allow the live camera on **https** pages. Over plain `http://` on your LAN, Scan switches to **photo mode**: you take a picture of the QR code and the app reads it from the photo. It works fine, it just takes one more tap.

To get the live camera, serve over https in one of two ways:

- **Self-signed certificate.** The phone shows a warning once, which you accept:
  ```sh
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout data/key.pem -out data/cert.pem -subj "/CN=parts.local" \
    -addext "subjectAltName=IP:192.168.1.50"   # your server's IP
  ```
  Then set `PARTS_CERT=/data/cert.pem` and `PARTS_KEY=/data/key.pem`. In docker-compose.yml those lines are already there, commented out.
- **Your existing reverse proxy** (Caddy, Nginx Proxy Manager, Traefik …). Point it at port 8000.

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
