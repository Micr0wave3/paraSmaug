#!/usr/bin/env python3
"""
LCSC parts inventory server.

Standard library only: run with `python3 server.py`.

Environment variables:
  PARTS_PORT   port to listen on            (default 8000)
  PARTS_DATA   folder for the database file  (default ./data)
  PARTS_TOKEN  optional access key; when set, every /api call must send it
               as header "X-Token" (or ?token=...)
  PARTS_CERT / PARTS_KEY  optional TLS certificate + key files -> serves https
"""
import csv
import io
import json
import os
import re
import sqlite3
import ssl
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


class Handler(BaseHTTPRequestHandler):
    server_version = "PartsInventory/1.0"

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
                if not self.authorized(query):
                    raise ApiError(401, "Missing or wrong access key")
                return self.api(method, path, query)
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
            return self.send(200, {"ok": True, "token_required": bool(TOKEN)})

        raise ApiError(404, "Unknown API call")


def main():
    init_db()
    port = int(os.environ.get("PARTS_PORT", "8000"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    scheme = "http"
    cert, key = os.environ.get("PARTS_CERT"), os.environ.get("PARTS_KEY")
    if cert and key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    print(f"Parts inventory on {scheme}://0.0.0.0:{port}  (database: {DB_PATH})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
