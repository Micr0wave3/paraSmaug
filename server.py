#!/usr/bin/env python3
"""
LCSC parts inventory server.

Standard library only: run with `python3 server.py`.

Environment variables:
  PARTS_PORT        http port                      (default 8000)
  PARTS_HTTPS_PORT  https port                     (default 8443)
  PARTS_HTTPS       "auto" = create own certificates with openssl (default), "off" = http only
  PARTS_HOSTNAMES   extra names/IPs for the https certificate, comma separated
                    (the server's LAN IP and hostname are detected automatically)
  PARTS_DATA        folder for the database + certificates (default ./data)
  PARTS_TOKEN       optional access key; when set, every /api call must send it
                    as header "X-Token" (or ?token=...)
  PARTS_CERT / PARTS_KEY  use your own certificate + key instead of the generated ones
"""
import csv
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DATA_DIR = os.environ.get("PARTS_DATA", os.path.join(HERE, "data"))
DB_PATH = os.path.join(DATA_DIR, "parts.db")
TOKEN = os.environ.get("PARTS_TOKEN", "").strip()
TLS_DIR = os.path.join(DATA_DIR, "tls")
HTTPS_PORT = int(os.environ.get("PARTS_HTTPS_PORT", "8443"))
HTTPS_ON = False  # set in main()
LCSC_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode={}"

# --------------------------------------------------------------------------
# Scanned code parsing
# --------------------------------------------------------------------------
_LCSC_RE = re.compile(r"\bC\d{1,9}\b")


def parse_code(raw):
    """Parse the text of an LCSC bag QR code or barcode.

    QR example: {pbn:PICK2104150042,on:SO2104150031,pc:C25804,pm:0603WAF1002T5E,qty:100,...}
    Returns dict with lcsc, mpn, qty (any may be None), order, pick.
    """
    text = (raw or "").strip()
    out = {"lcsc": None, "mpn": None, "qty": None, "order": None, "pick": None}
    if not text:
        return out
    fields = dict(re.findall(r"(\w+)\s*:\s*([^,{}]*)", text)) if ":" in text else {}
    if fields.get("pc"):
        out["lcsc"] = fields["pc"].strip().upper()
        out["mpn"] = (fields.get("pm") or "").strip() or None
        q = (fields.get("qty") or "").strip()
        out["qty"] = int(q) if q.isdigit() else None
        out["order"] = (fields.get("on") or "").strip() or None
        out["pick"] = (fields.get("pbn") or "").strip() or None
        return out
    m = _LCSC_RE.search(text.upper())
    if m:
        out["lcsc"] = m.group(0)
    return out


# --------------------------------------------------------------------------
# LCSC lookup
# --------------------------------------------------------------------------
VALUE_PARAMS = ["Resistance", "Capacitance", "Inductance", "Frequency",
                "Voltage - Zener (Nom) (Vz)", "Illumination Color", "Color"]
SPEC_PARAMS = ["Tolerance", "Voltage Rating", "Power(Watts)", "Temperature Coefficient",
               "Current Rating", "Rated Current", "Drain to Source Voltage",
               "Current - Continuous Drain(Id)", "Voltage - DC Reverse(Vr)",
               "Current - Rectified", "Type"]


def summarize_lcsc(r):
    """Turn LCSC product JSON into our part fields."""
    params = {}
    for p in r.get("paramVOList") or []:
        name, val = p.get("paramNameEn"), p.get("paramValueEn")
        if name and val and val != "-":
            params[name] = val
    value = next((params[k] for k in VALUE_PARAMS if k in params), None)
    specs = " ".join(params[k] for k in SPEC_PARAMS if k in params and params[k] != value)
    if not value:
        value = r.get("productModel") or ""
    return {
        "lcsc": r.get("productCode"),
        "mpn": r.get("productModel") or "",
        "manufacturer": r.get("brandNameEn") or "",
        "category": r.get("parentCatalogName") or "",
        "subcategory": r.get("catalogName") or "",
        "value": value,
        "specs": specs,
        "footprint": r.get("encapStandard") or "",
        "description": r.get("productDescEn") or r.get("productNameEn") or "",
        "datasheet": r.get("pdfUrl") or "",
        "image": ((r.get("productImages") or [None])[0]) or "",
    }


def lookup_lcsc(code):
    req = urllib.request.Request(
        LCSC_URL.format(urllib.parse.quote(code)),
        headers={"User-Agent": "Mozilla/5.0 (parts-inventory)", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
    r = data.get("result")
    if not r or not r.get("productCode"):
        raise LookupError(f"LCSC has no part {code}")
    return summarize_lcsc(r)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
PART_FIELDS = ["lcsc", "mpn", "manufacturer", "category", "subcategory", "value", "specs",
               "footprint", "description", "datasheet", "image"]
EDITABLE = PART_FIELDS[1:] + ["qty", "location", "notes"]

_db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS parts (
            lcsc TEXT PRIMARY KEY,
            mpn TEXT, manufacturer TEXT, category TEXT, subcategory TEXT,
            value TEXT, specs TEXT, footprint TEXT, description TEXT,
            datasheet TEXT, image TEXT,
            qty INTEGER NOT NULL DEFAULT 0,
            location TEXT DEFAULT '', notes TEXT DEFAULT '',
            created REAL, updated REAL
        );
        CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raw TEXT, lcsc TEXT, qty INTEGER, ts REAL
        );
        CREATE INDEX IF NOT EXISTS scans_raw ON scans(raw);
        """)


def get_part(c, lcsc):
    row = c.execute("SELECT * FROM parts WHERE lcsc=?", (lcsc,)).fetchone()
    return dict(row) if row else None


def details_for(c, lcsc, mpn_hint=None):
    """Part details: from our DB if known, else from LCSC (fallback: bare entry)."""
    existing = get_part(c, lcsc)
    if existing:
        return existing, None
    try:
        return lookup_lcsc(lcsc), None
    except Exception as e:  # offline / unknown part: still let the user add it
        bare = {k: "" for k in PART_FIELDS}
        bare.update(lcsc=lcsc, mpn=mpn_hint or "", value=mpn_hint or "")
        return bare, f"LCSC lookup failed: {e}"


def add_stock(lcsc, qty, details=None, raw=None, location=None):
    now = time.time()
    with _db_lock, db() as c:
        part = get_part(c, lcsc)
        if part:
            c.execute("UPDATE parts SET qty=qty+?, updated=? WHERE lcsc=?", (qty, now, lcsc))
            if location:
                c.execute("UPDATE parts SET location=? WHERE lcsc=?", (location, lcsc))
        else:
            d = details or details_for(c, lcsc)[0]
            cols = PART_FIELDS + ["qty", "location", "created", "updated"]
            vals = [d.get(k, "") for k in PART_FIELDS] + [qty, location or "", now, now]
            vals[0] = lcsc
            c.execute(f"INSERT INTO parts ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        if raw:
            c.execute("INSERT INTO scans (raw, lcsc, qty, ts) VALUES (?,?,?,?)", (raw, lcsc, qty, now))
        return get_part(c, lcsc)


def was_scanned(raw):
    with db() as c:
        row = c.execute("SELECT ts FROM scans WHERE raw=? ORDER BY ts DESC LIMIT 1", (raw,)).fetchone()
        return row["ts"] if row else None


def preview(raw):
    """What a scan would do, without changing anything."""
    parsed = parse_code(raw)
    if not parsed["lcsc"]:
        return {"ok": False, "error": "No LCSC part number found in the scanned code", "raw": raw}
    with db() as c:
        part, warn = details_for(c, parsed["lcsc"], parsed["mpn"])
        existing = get_part(c, parsed["lcsc"])
    # only a full QR (with pick/order ids) identifies one physical bag
    dup = was_scanned(raw) if parsed["pick"] or parsed["order"] else None
    return {"ok": True, "parsed": parsed, "part": part, "in_stock": existing["qty"] if existing else 0,
            "known": bool(existing), "already_scanned": dup, "warning": warn}


# --------------------------------------------------------------------------
# HTTPS: own little certificate authority (CA) + server certificate
# --------------------------------------------------------------------------
CA_NAME = "paraSmaug local CA"


def local_names():
    """Names and IPs the phone may use to reach this server."""
    names = {"localhost", "127.0.0.1"}
    host = socket.gethostname()
    if host:
        names.update({host, host + ".local"})
        try:
            names.update(socket.gethostbyname_ex(host)[2])
        except OSError:
            pass
    try:  # primary LAN address (no packet is actually sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))
            names.add(sk.getsockname()[0])
    except OSError:
        pass
    names.update(n.strip() for n in os.environ.get("PARTS_HOSTNAMES", "").split(",") if n.strip())
    return sorted(n for n in names if not n.startswith("127.") or n == "127.0.0.1")


def _is_ip(name):
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def _openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def ensure_certs():
    """Create (once) a CA and (when names change or it nears expiry) a server cert.

    Returns (cert, key, ca_cert) paths, or None when openssl is missing.
    """
    if not shutil.which("openssl"):
        print("openssl not found: https disabled (install openssl, or set PARTS_CERT/PARTS_KEY)")
        return None
    os.makedirs(TLS_DIR, exist_ok=True)
    ca_key, ca_crt = os.path.join(TLS_DIR, "ca.key"), os.path.join(TLS_DIR, "ca.crt")
    key, crt = os.path.join(TLS_DIR, "server.key"), os.path.join(TLS_DIR, "server.crt")
    names_file = os.path.join(TLS_DIR, "server.names")

    if not (os.path.exists(ca_key) and os.path.exists(ca_crt)):
        _openssl("req", "-x509", "-new", "-nodes", "-newkey", "rsa:2048", "-sha256", "-days", "3650",
                 "-keyout", ca_key, "-out", ca_crt, "-subj", "/CN=" + CA_NAME + "/O=paraSmaug",
                 "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        os.chmod(ca_key, 0o600)
        print("Created new local certificate authority:", ca_crt)

    names = local_names()
    old = open(names_file).read().split() if os.path.exists(names_file) else []
    fresh = os.path.exists(crt) and os.path.exists(key) and old == names and subprocess.run(
        ["openssl", "x509", "-checkend", str(30 * 86400), "-noout", "-in", crt],
        capture_output=True).returncode == 0
    if not fresh:
        csr, ext = os.path.join(TLS_DIR, "server.csr"), os.path.join(TLS_DIR, "server.ext")
        cn = next((n for n in names if not _is_ip(n) and n != "localhost"), "paraSmaug")
        san = ",".join(("IP:" if _is_ip(n) else "DNS:") + n for n in names)
        with open(ext, "w") as f:
            f.write(f"subjectAltName={san}\nbasicConstraints=CA:FALSE\n"
                    "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
        _openssl("req", "-new", "-nodes", "-newkey", "rsa:2048", "-keyout", key, "-out", csr,
                 "-subj", "/CN=" + cn)
        # 825 days: the longest validity iPhones accept
        _openssl("x509", "-req", "-in", csr, "-CA", ca_crt, "-CAkey", ca_key, "-CAcreateserial",
                 "-out", crt, "-days", "825", "-sha256", "-extfile", ext)
        os.chmod(key, 0o600)
        for f in (csr, ext):
            os.remove(f)
        with open(names_file, "w") as f:
            f.write("\n".join(names))
        print("Created https certificate for:", ", ".join(names))
    return crt, key, ca_crt


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def as_int(v, name):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ApiError(400, f"'{name}' must be a whole number")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # phones that don't trust the certificate yet, dropped connections: not worth a traceback
        import sys
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "paraSmaug/1.0"
    timeout = 60  # also bounds a stalled TLS handshake

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args))

    # -- helpers --
    def send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw)
        except ValueError:
            # allow a device to POST the bare scanned text
            return {"code": raw.decode("utf-8", "replace")}
        if not isinstance(data, dict):
            raise ApiError(400, "Expected a JSON object")
        return data

    def authorized(self, query):
        if not TOKEN:
            return True
        return self.headers.get("X-Token") == TOKEN or query.get("token", [""])[0] == TOKEN

    def dispatch(self, method):
        url = urllib.parse.urlparse(self.path)
        path, query = url.path, urllib.parse.parse_qs(url.query)
        try:
            if path.startswith("/api/"):
                if path != "/api/info" and not self.authorized(query):
                    raise ApiError(401, "Missing or wrong access key")
                return self.api(method, path, query)
            if method == "GET" and path == "/ca.crt":
                ca = os.path.join(TLS_DIR, "ca.crt")
                if not os.path.isfile(ca):
                    raise ApiError(404, "No local certificate authority (https is off or uses your own certificate)")
                with open(ca, "rb") as f:
                    return self.send(200, f.read(), "application/x-x509-ca-cert",
                                     {"Content-Disposition": 'attachment; filename="paraSmaug-ca.crt"'})
            if method == "GET":
                return self.static(path)
            raise ApiError(404, "Not found")
        except ApiError as e:
            self.send(e.status, {"ok": False, "error": str(e)})
        except Exception as e:  # keep the server alive
            self.send(500, {"ok": False, "error": f"Server error: {e}"})

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not full.startswith(STATIC) or not os.path.isfile(full):
            raise ApiError(404, "Not found")
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                 ".json": "application/json", ".png": "image/png"}.get(os.path.splitext(full)[1],
                                                                        "application/octet-stream")
        with open(full, "rb") as f:
            self.send(200, f.read(), ctype)

    # -- API --
    def api(self, method, path, query):
        parts = path.strip("/").split("/")[1:]  # after "api"

        if parts == ["parts"] and method == "GET":
            q = (query.get("q", [""])[0]).strip().lower()
            with db() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM parts ORDER BY category, subcategory, value")]
            if q:
                words = q.split()
                rows = [r for r in rows if all(
                    w in " ".join(str(r.get(k) or "") for k in EDITABLE + ["lcsc"]).lower() for w in words)]
            return self.send(200, {"ok": True, "parts": rows})

        if parts == ["lookup"] and method == "POST":
            code = (self.body().get("code") or "").strip()
            return self.send(200, preview(code))

        if parts == ["parts"] and method == "POST":
            b = self.body()
            lcsc = parse_code(b.get("lcsc") or b.get("code") or "")["lcsc"]
            if not lcsc:
                raise ApiError(400, "Give an LCSC part number like C25804")
            qty = as_int(b.get("qty", 0), "qty")
            part = add_stock(lcsc, qty, raw=(b.get("code") or None), location=b.get("location"))
            return self.send(200, {"ok": True, "part": part})

        if parts == ["scan"] and method == "POST":
            # one-shot endpoint for scanner devices: parse, look up, add
            b = self.body()
            raw = (b.get("code") or "").strip()
            pv = preview(raw)
            if not pv["ok"]:
                return self.send(422, pv)
            if pv["already_scanned"] and not b.get("force"):
                pv.update(ok=False, status="duplicate",
                          error="This exact bag was scanned before; send force=true to add it again")
                return self.send(409, pv)
            qty = as_int(b["qty"], "qty") if b.get("qty") is not None else (pv["parsed"]["qty"] or 0)
            part = add_stock(pv["parsed"]["lcsc"], qty, details=pv["part"], raw=raw,
                             location=b.get("location"))
            return self.send(200, {"ok": True, "status": "added", "added": qty, "part": part,
                                   "warning": pv["warning"]})

        if len(parts) == 2 and parts[0] == "parts":
            lcsc = parts[1].upper()
            with _db_lock, db() as c:
                if not get_part(c, lcsc):
                    raise ApiError(404, f"{lcsc} is not in the inventory")
                if method == "GET":
                    return self.send(200, {"ok": True, "part": get_part(c, lcsc)})
                if method == "DELETE":
                    c.execute("DELETE FROM parts WHERE lcsc=?", (lcsc,))
                    return self.send(200, {"ok": True})
                if method == "PATCH":
                    b = self.body()
                    if "delta" in b:
                        c.execute("UPDATE parts SET qty=MAX(0, qty+?), updated=? WHERE lcsc=?",
                                  (as_int(b["delta"], "delta"), time.time(), lcsc))
                    for k in EDITABLE:
                        if k in b:
                            v = max(0, as_int(b[k], k)) if k == "qty" else str(b[k])
                            c.execute(f"UPDATE parts SET {k}=?, updated=? WHERE lcsc=?", (v, time.time(), lcsc))
                    return self.send(200, {"ok": True, "part": get_part(c, lcsc)})

        if parts == ["refresh"] and method == "POST":
            # re-fetch LCSC details for one part (or all) without touching qty/location/notes
            lcsc = (self.body().get("lcsc") or "").upper()
            with db() as c:
                codes = [lcsc] if lcsc else [r["lcsc"] for r in c.execute("SELECT lcsc FROM parts")]
            done, failed = 0, []
            for code in codes:
                try:
                    d = lookup_lcsc(code)
                except Exception:
                    failed.append(code)
                    continue
                with _db_lock, db() as c:
                    c.execute(f"UPDATE parts SET {','.join(k + '=?' for k in PART_FIELDS[1:])} WHERE lcsc=?",
                              [d[k] for k in PART_FIELDS[1:]] + [code])
                done += 1
            return self.send(200, {"ok": True, "updated": done, "failed": failed})

        if parts == ["export.csv"] and method == "GET":
            with db() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM parts ORDER BY category, value")]
            cols = ["lcsc", "category", "subcategory", "value", "specs", "footprint", "qty", "location",
                    "mpn", "manufacturer", "description", "notes", "datasheet"]
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
            return self.send(200, ("\ufeff" + buf.getvalue()).encode(), "text/csv; charset=utf-8",
                             {"Content-Disposition": 'attachment; filename="parts.csv"'})

        if parts == ["info"] and method == "GET":
            return self.send(200, {"ok": True, "token_required": bool(TOKEN),
                                   "https_port": HTTPS_PORT if HTTPS_ON else None,
                                   "has_ca": os.path.isfile(os.path.join(TLS_DIR, "ca.crt"))})

        raise ApiError(404, "Unknown API call")


def make_https_server(port, cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    srv = Server(("0.0.0.0", port), Handler)
    # handshake happens in the request thread, so one slow client can't block the others
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    return srv


def main():
    global HTTPS_ON
    import sys
    sys.stdout.reconfigure(line_buffering=True)  # log lines show up immediately (systemd, docker logs)
    init_db()
    port = int(os.environ.get("PARTS_PORT", "8000"))
    servers = [Server(("0.0.0.0", port), Handler)]
    print(f"paraSmaug  http://0.0.0.0:{port}   (database: {DB_PATH})")

    cert, key = os.environ.get("PARTS_CERT"), os.environ.get("PARTS_KEY")
    if not (cert and key) and os.environ.get("PARTS_HTTPS", "auto").lower() != "off":
        made = ensure_certs()
        if made:
            cert, key = made[0], made[1]
    if cert and key:
        servers.append(make_https_server(HTTPS_PORT, cert, key))
        HTTPS_ON = True
        names = [n for n in local_names() if n not in ("localhost", "127.0.0.1")]
        print(f"paraSmaug  https://0.0.0.0:{HTTPS_PORT}  -> on your phone open: " +
              ", ".join(f"https://{n}:{HTTPS_PORT}" for n in names if _is_ip(n)))

    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
