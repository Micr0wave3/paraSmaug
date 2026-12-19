"""Tests: python -m unittest test_server  (set OFFLINE=1 to skip LCSC network tests)"""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

os.environ["PARTS_DATA"] = tempfile.mkdtemp()
import server  # noqa: E402

QR = "{pbn:PICK2104150042,on:SO2104150031,pc:C25804,pm:0603WAF1002T5E,qty:100,mc:,cc:1,pdi:43573395,hp:null,wc:ZH}"
OFFLINE = os.environ.get("OFFLINE") == "1"


class ParseTests(unittest.TestCase):
    def test_qr(self):
        p = server.parse_code(QR)
        self.assertEqual(p["lcsc"], "C25804")
        self.assertEqual(p["mpn"], "0603WAF1002T5E")
        self.assertEqual(p["qty"], 100)
        self.assertEqual(p["pick"], "PICK2104150042")

    def test_barcode_and_plain(self):
        self.assertEqual(server.parse_code("C2040")["lcsc"], "C2040")
        self.assertEqual(server.parse_code(" c1525 ")["lcsc"], "C1525")
        self.assertIsNone(server.parse_code("hello")["lcsc"])
        self.assertIsNone(server.parse_code("")["lcsc"])

    def test_summarize_value(self):
        r = {"productCode": "C1", "productModel": "X", "parentCatalogName": "Capacitors",
             "catalogName": "Ceramic", "encapStandard": "0402",
             "paramVOList": [{"paramNameEn": "Capacitance", "paramValueEn": "100nF"},
                             {"paramNameEn": "Voltage Rating", "paramValueEn": "16V"}]}
        s = server.summarize_lcsc(r)
        self.assertEqual((s["value"], s["specs"], s["footprint"]), ("100nF", "16V", "0402"))
        r["paramVOList"] = []
        self.assertEqual(server.summarize_lcsc(r)["value"], "X")


@unittest.skipIf(OFFLINE, "offline")
class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.init_db()
        cls.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def j(self, *a):
        s, b = self.call(*a)
        return s, json.loads(b)

    def test_flow(self):
        s, r = self.j("POST", "/api/lookup", {"code": QR})
        self.assertTrue(r["ok"])
        self.assertEqual(r["part"]["value"], "10kΩ")
        self.assertEqual(r["part"]["footprint"], "0603")
        self.assertEqual(r["part"]["category"], "Resistors")
        self.assertFalse(r["already_scanned"])

        s, r = self.j("POST", "/api/scan", {"code": QR})
        self.assertEqual((s, r["status"], r["part"]["qty"]), (200, "added", 100))

        s, r = self.j("POST", "/api/scan", {"code": QR})          # same bag again
        self.assertEqual((s, r["status"]), (409, "duplicate"))
        s, r = self.j("POST", "/api/scan", {"code": QR, "force": True})
        self.assertEqual(r["part"]["qty"], 200)

        s, r = self.j("POST", "/api/parts", {"lcsc": "C1525", "qty": 50, "location": "Box A"})
        self.assertEqual((r["part"]["value"], r["part"]["footprint"], r["part"]["qty"]), ("100nF", "0402", 50))

        s, r = self.j("PATCH", "/api/parts/C1525", {"delta": -60})
        self.assertEqual(r["part"]["qty"], 0)                     # never negative
        s, r = self.j("PATCH", "/api/parts/C1525", {"qty": 33, "notes": "decoupling"})
        self.assertEqual((r["part"]["qty"], r["part"]["notes"]), (33, "decoupling"))

        s, r = self.j("GET", "/api/parts?q=10k%200603")
        self.assertEqual([p["lcsc"] for p in r["parts"]], ["C25804"])

        s, b = self.call("GET", "/api/export.csv")
        self.assertIn("C1525", b.decode("utf-8-sig"))

        s, r = self.j("POST", "/api/scan", {"code": "nonsense"})
        self.assertEqual(s, 422)

        s, r = self.j("DELETE", "/api/parts/C1525")
        self.assertTrue(r["ok"])
        s, r = self.j("GET", "/api/parts/C1525")
        self.assertEqual(s, 404)

        s, b = self.call("GET", "/")
        self.assertIn(b"Parts Inventory", b)
        s, b = self.call("GET", "/../server.py")
        self.assertEqual(s, 404)


if __name__ == "__main__":
    unittest.main()
