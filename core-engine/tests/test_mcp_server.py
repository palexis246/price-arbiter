from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MCP_SERVER = Path(__file__).resolve().parents[2] / "integrations" / "mcp-server" / "server.py"


def test_mcp_stdio_server_end_to_end():
    received: list[tuple[str, str, dict | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code: int, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            received.append(("GET", self.path, None))
            if self.path == "/api/products/summary":
                self._send_json(200, {
                    "count": 1, "destination": {"postal_code": "16121", "country_code": "IT"}, "currency": "EUR",
                    "products": [{
                        "id": 1, "name": "Demo Headphones", "target_price": "199.00",
                        "best_offer": {"domain": "shop.example", "total_cost": "180.00", "shipping_known": True},
                    }],
                })
            elif self.path == "/api/products/1/offers":
                self._send_json(200, {
                    "target_qty": 1, "product_name": "Demo Headphones", "currency": "EUR", "target_price": "199.00",
                    "destination": {"postal_code": "16121", "country_code": "IT"},
                    "best_for_target_qty": {"domain": "shop.example", "total_cost": "180.00", "shipping_known": True},
                    "candidates": [{"quantity": 1, "domain": "shop.example", "total_cost": "180.00", "shipping_known": True}],
                    "excluded_offers": {}, "promo_hints": [],
                })
            else:
                self._send_json(404, {"detail": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            received.append(("POST", self.path, body))
            if self.path == "/api/products/1/offers/manual":
                self._send_json(201, {"id": 10, "shipping_known": body.get("shipping_known"), "unit_price": body.get("unit_price")})
            else:
                self._send_json(200, {"status": "queued", "received": body})

        def do_PATCH(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            received.append(("PATCH", self.path, body))
            self._send_json(200, body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    env = dict(os.environ)
    env["PRICE_ARBITER_URL"] = f"http://127.0.0.1:{port}"
    env.pop("PRICE_ARBITER_API_KEY", None)

    proc = subprocess.Popen(
        [sys.executable, str(MCP_SERVER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)

    next_id = [0]

    def rpc(method: str, params: dict | None = None, *, expect_reply: bool = True):
        msg = {"jsonrpc": "2.0"}
        if expect_reply:
            next_id[0] += 1
            msg["id"] = next_id[0]
        msg["method"] = method
        if params is not None:
            msg["params"] = params
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        if not expect_reply:
            return None
        events = sel.select(timeout=8.0)
        assert events, f"Timed out waiting for MCP response to {method}; stderr={proc.stderr.read(200) if proc.poll() is not None else ''}"
        line = proc.stdout.readline()
        assert line.strip(), f"Empty MCP response line to {method}"
        resp = json.loads(line)
        assert resp["id"] == msg["id"]
        return resp

    try:
        init = rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1"}})
        assert init["result"]["protocolVersion"] == "2025-11-25"
        assert "tools" in init["result"]["capabilities"]
        assert "Never recalculate" in init["result"]["instructions"]

        rpc("notifications/initialized", {}, expect_reply=False)

        tools_resp = rpc("tools/list")
        tools = tools_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert {
            "track_product", "get_summary", "get_offers", "set_target_price", "set_monitoring_paused",
            "refresh_product", "record_observed_offer", "add_store_url", "ask_dossier",
        }.issubset(names)

        # Comma decimal string is normalized to exact dot string, never float math.
        t = rpc("tools/call", {"name": "set_target_price", "arguments": {"product_id": 1, "target_price": "199,90"}})
        assert t["result"]["isError"] is False
        patch_calls = [r for r in received if r[0] == "PATCH"]
        assert patch_calls[-1][2] == {"target_price": "199.90"}

        # Omitting shipping on manual observation sets shipping_known=False (Ship TBD).
        m = rpc("tools/call", {
            "name": "record_observed_offer",
            "arguments": {"product_id": 1, "url": "https://shop.example/item", "unit_price": "12,65"},
        })
        assert m["result"]["isError"] is False
        manual_post = [r for r in received if r[0] == "POST" and r[1].endswith("/offers/manual")][-1][2]
        assert manual_post["shipping_known"] is False and manual_post["unit_price"] == "12.65"

        s = rpc("tools/call", {"name": "get_summary", "arguments": {}})
        parsed_summary = json.loads(s["result"]["content"][0]["text"])
        assert parsed_summary["products"][0]["best_offer"]["total_cost"] == "180.00"

        # Invalid decimal is returned as tool error (isError=True) without crashing server.
        bad = rpc("tools/call", {"name": "set_target_price", "arguments": {"product_id": 1, "target_price": "abc"}})
        assert bad["result"]["isError"] is True
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.terminate()
        proc.wait(timeout=5)
        sel.close()
        httpd.shutdown()
