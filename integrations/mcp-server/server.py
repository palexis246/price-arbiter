#!/usr/bin/env python3
"""Price Arbiter official MCP server (stdio transport, Python stdlib only).

Exposes Price Arbiter REST capabilities as typed MCP tools so AI agents can track
products, read landed prices, set target prices, record user-observed prices and
query technical dossiers. The server never performs price arithmetic locally:
every Decimal figure comes pre-computed from the Price Arbiter backend.

Environment:
  PRICE_ARBITER_URL      Base URL of the running instance (default http://127.0.0.1:8000)
  PRICE_ARBITER_API_KEY  Optional X-API-Key secret (read from environment only)
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

SERVER_NAME = "price-arbiter"
SERVER_VERSION = "1.1.0"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"

_AMOUNT_RE = re.compile(r"^\d{1,10}(?:[.,]\d{1,4})?$")

INSTRUCTIONS = (
    "Price Arbiter computes all prices, shipping, VAT/duty and coupons in deterministic Decimal math. "
    "Never recalculate or round prices yourself. When an offer has shipping_known=false, say 'shipping not included (Ship TBD)' "
    "and never call its total final checkout landed cost. promo_hints are unverified and never included in totals until the user "
    "verifies them. Never invent coupon codes, store policies or GTIN barcodes. Never automate CAPTCHA solving or anti-bot bypass; "
    "for bot_challenge_blocked offers suggest opening the store in the user's browser or using the MV3 extension. "
    "Before calling track_product or refresh_product with discover=true on many items, confirm with the user."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "track_product",
        "description": "Track a product by name, EAN/UPC/GTIN barcode or direct store product URL. Optionally set a target unit price alert and delivery override. Deduplicates products already on the watchlist.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "minLength": 2, "description": "Product name, EAN/UPC barcode, or https:// product URL"},
                "identifier": {"type": "string", "description": "Optional EAN/UPC/GTIN or MPN"},
                "url": {"type": "string", "description": "Optional direct store product URL"},
                "target_price": {"type": ["string", "null"], "description": "Target unit price as decimal string, e.g. '49.90'"},
                "target_qty": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
                "postal_code": {"type": "string", "description": "Optional destination postal code override"},
                "country_code": {"type": "string", "description": "Optional ISO-2 destination country, e.g. IT"},
                "auto_discover": {"type": "boolean", "default": True, "description": "Search other stores in background after adding"},
            },
        },
    },
    {
        "name": "get_summary",
        "description": "List tracked products with their best precomputed landed offer, shipping_known status, target price and buy/wait assessment.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
    {
        "name": "get_offers",
        "description": "Get evaluated offers for a tracked product with pure Decimal totals, shipping_known, confidence labels, and unverified promo_hints.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id"],
            "properties": {
                "product_id": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 40, "default": 12},
            },
        },
    },
    {
        "name": "set_target_price",
        "description": "Set or clear (null) the target unit landed price alert for a tracked product. Alerts trigger when an offer drops at or below target.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id", "target_price"],
            "properties": {
                "product_id": {"type": "integer", "minimum": 1},
                "target_price": {"type": ["string", "null"], "description": "Decimal string such as '199.99' or null to clear"},
            },
        },
    },
    {
        "name": "set_monitoring_paused",
        "description": "Pause or resume automatic price monitoring for a tracked product without deleting it.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id", "paused"],
            "properties": {"product_id": {"type": "integer", "minimum": 1}, "paused": {"type": "boolean"}},
        },
    },
    {
        "name": "refresh_product",
        "description": "Check offers for a tracked product. By default queues in background and returns immediately; set discover=true to also search for new stores.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id"],
            "properties": {
                "product_id": {"type": "integer", "minimum": 1},
                "discover": {"type": "boolean", "default": False},
                "wait": {"type": "boolean", "default": False, "description": "If true, wait for the full check to finish before returning"},
            },
        },
    },
    {
        "name": "record_observed_offer",
        "description": "Save a price the user personally observed on a store page in their own browser. Omit shipping_cost if shipping is unknown (sets Ship TBD).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id", "url", "unit_price"],
            "properties": {
                "product_id": {"type": "integer", "minimum": 1},
                "url": {"type": "string", "description": "Exact store page URL where the price was observed"},
                "unit_price": {"type": "string", "description": "Observed price as decimal string, e.g. '19.99'"},
                "currency": {"type": "string", "default": "EUR"},
                "shipping_cost": {"type": "string", "description": "Shipping cost observed; omit if unknown"},
                "in_stock": {"type": "boolean", "default": True},
                "title": {"type": "string"},
                "gtin": {"type": "string", "description": "Barcode visible on page, if any"},
            },
        },
    },
    {
        "name": "add_store_url",
        "description": "Add a direct store product URL to a tracked product and have the backend scrape it (non-manual entry, refreshed later).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id", "url"],
            "properties": {"product_id": {"type": "integer", "minimum": 1}, "url": {"type": "string"}},
        },
    },
    {
        "name": "ask_dossier",
        "description": "Read the product's technical dossier (datasheets + reviews) or ask a grounded question indexed in local FTS5.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["product_id"],
            "properties": {
                "product_id": {"type": "integer", "minimum": 1},
                "question": {"type": "string", "description": "Optional technical question; omit to get the full dossier"},
            },
        },
    },
]


def _clean_amount(value: Any, *, allow_none: bool = False) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError("Decimal amount is required")
    text = str(value).strip().replace(" ", "")
    if not _AMOUNT_RE.match(text):
        raise ValueError(f"Invalid decimal amount: {value!r}. Use digits with dot or comma decimals, e.g. '19.90'.")
    return text.replace(",", ".")


def _int_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("product_id must be a positive integer")
    iv = int(value)
    if iv < 1:
        raise ValueError("product_id must be a positive integer")
    return iv


class PriceArbiterRestClient:
    def __init__(self) -> None:
        base = (os.environ.get("PRICE_ARBITER_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("PRICE_ARBITER_URL must be a plain http(s) origin URL without credentials")
        self.base_url = base
        self.api_key = (os.environ.get("PRICE_ARBITER_API_KEY") or "").strip()

    def request(self, method: str, path: str, body: Any | None = None, timeout: float = 30.0) -> Any:
        headers = {"Accept": "application/json"}
        data = None
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1200]
            try:
                parsed = json.loads(detail)
                detail = str(parsed.get("detail") or detail)
            except Exception:
                pass
            raise RuntimeError(f"Price Arbiter API returned HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Cannot reach Price Arbiter at {self.base_url} ({exc.reason}). Check that the service is running.") from exc


def _brief_candidate(c: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(c, dict):
        return None
    keys = (
        "offer_id", "domain", "url", "seller", "currency", "quantity", "goods_subtotal",
        "shipping_cost", "shipping_known", "estimated_vat", "estimated_duty", "estimated_handling_fee",
        "discount_total", "total_cost", "effective_unit_cost", "total_cost_complete", "applied_coupons",
        "confidence_label", "gtin_verified", "is_stale", "delivery_days", "condition", "notes",
    )
    return {k: c.get(k) for k in keys if k in c}


def dispatch_tool(name: str, args: dict[str, Any], client: PriceArbiterRestClient) -> Any:
    args = args if isinstance(args, dict) else {}
    if name == "track_product":
        body: dict[str, Any] = {
            "name": str(args.get("name") or "").strip(),
            "auto_discover": bool(args.get("auto_discover", True)),
            "target_qty": int(args.get("target_qty") or 1),
        }
        if len(body["name"]) < 2:
            raise ValueError("name must be at least 2 characters")
        if args.get("identifier"):
            body["identifier"] = str(args["identifier"]).strip()
        if args.get("url"):
            body["url"] = str(args["url"]).strip()
        if args.get("target_price") is not None:
            body["target_price"] = _clean_amount(args["target_price"])
        if args.get("postal_code"):
            body["postal_code_override"] = str(args["postal_code"]).strip()
        if args.get("country_code"):
            body["country_code_override"] = str(args["country_code"]).strip().upper()
        return client.request("POST", "/api/products/track", body, timeout=120.0)

    if name == "get_summary":
        data = client.request("GET", "/api/products/summary", timeout=30.0)
        out_products = []
        for p in data.get("products") or []:
            best = _brief_candidate(p.get("best_offer"))
            out_products.append({
                "id": p.get("id"),
                "name": p.get("name"),
                "identifier": p.get("identifier"),
                "target_qty": p.get("target_qty"),
                "target_price": p.get("target_price"),
                "monitoring_paused": p.get("monitoring_paused"),
                "currency": p.get("currency"),
                "postal_code": p.get("postal_code"),
                "country_code": p.get("country_code"),
                "offers_count": p.get("offers_count"),
                "blocked_count": p.get("blocked_count"),
                "is_refreshing": p.get("is_refreshing"),
                "best_offer": best,
                "buy_advice": p.get("buy_advice"),
            })
        return {"destination": data.get("destination"), "currency": data.get("currency"), "count": data.get("count"), "products": out_products}

    if name == "get_offers":
        pid = _int_id(args.get("product_id"))
        limit = max(1, min(40, int(args.get("limit") or 12)))
        data = client.request("GET", f"/api/products/{pid}/offers", timeout=30.0)
        target_rows = [c for c in (data.get("candidates") or []) if c.get("quantity") == data.get("target_qty")]
        return {
            "product_id": pid,
            "product_name": data.get("product_name"),
            "identifier": data.get("identifier"),
            "target_qty": data.get("target_qty"),
            "target_price": data.get("target_price"),
            "destination": data.get("destination"),
            "currency": data.get("currency"),
            "best_for_target_qty": _brief_candidate(data.get("best_for_target_qty")),
            "best_unit_deal": _brief_candidate(data.get("best_unit_deal")),
            "top_offers": [_brief_candidate(c) for c in target_rows[:limit]],
            "excluded_count": len(data.get("excluded_offers") or {}),
            "promo_hints": data.get("promo_hints") or [],
            "promo_hints_note": "Unverified promo_hints are NOT applied in any totals above.",
        }

    if name == "set_target_price":
        pid = _int_id(args.get("product_id"))
        clean = _clean_amount(args.get("target_price"), allow_none=True)
        return client.request("PATCH", f"/api/products/{pid}", {"target_price": clean}, timeout=30.0)

    if name == "set_monitoring_paused":
        pid = _int_id(args.get("product_id"))
        if not isinstance(args.get("paused"), bool):
            raise ValueError("paused must be a boolean")
        return client.request("PATCH", f"/api/products/{pid}", {"monitoring_paused": args["paused"]}, timeout=30.0)

    if name == "refresh_product":
        pid = _int_id(args.get("product_id"))
        discover = bool(args.get("discover", False))
        wait = bool(args.get("wait", False))
        bg = "false" if wait else "true"
        return client.request(
            "POST",
            f"/api/products/{pid}/refresh?discover={'true' if discover else 'false'}&background={bg}",
            {},
            timeout=240.0 if wait else 20.0,
        )

    if name == "record_observed_offer":
        pid = _int_id(args.get("product_id"))
        url = str(args.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("url must be an http(s) store page URL")
        ship_raw = args.get("shipping_cost")
        ship_known = ship_raw is not None and str(ship_raw).strip() != ""
        body = {
            "url": url,
            "unit_price": _clean_amount(args.get("unit_price")),
            "shipping_cost": _clean_amount(ship_raw) if ship_known else "0.00",
            "shipping_known": ship_known,
            "currency": str(args.get("currency") or "EUR").strip().upper(),
            "in_stock": bool(args.get("in_stock", True)),
            "title": args.get("title"),
            "gtin": args.get("gtin") or None,
        }
        return client.request("POST", f"/api/products/{pid}/offers/manual", body, timeout=30.0)

    if name == "add_store_url":
        pid = _int_id(args.get("product_id"))
        url = str(args.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("url must be an http(s) URL")
        return client.request("POST", f"/api/products/{pid}/offers", {"url": url}, timeout=90.0)

    if name == "ask_dossier":
        pid = _int_id(args.get("product_id"))
        q = str(args.get("question") or "").strip()
        if q:
            return client.request("GET", f"/api/products/{pid}/ask?q={urllib.parse.quote(q)}", timeout=60.0)
        return client.request("GET", f"/api/products/{pid}/dossier", timeout=30.0)

    raise KeyError(f"Unknown tool: {name}")


class StdioMCPServer:
    def __init__(self, client: PriceArbiterRestClient) -> None:
        self.client = client
        self._write_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=4)

    def send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def handle_message(self, msg: dict[str, Any]) -> None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return
        method = msg.get("method")
        req_id = msg.get("id")
        is_notification = "id" not in msg

        if is_notification:
            return  # notifications/initialized, cancelled, progress etc. need no reply

        if method == "initialize":
            requested = (msg.get("params") or {}).get("protocolVersion")
            version = requested if isinstance(requested, str) and requested.startswith("202") else "2025-11-25"
            self.send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "title": "Price Arbiter", "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS,
                },
            })
            return

        if method == "ping":
            self.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            self.send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            return

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            try:
                result = dispatch_tool(tool_name, tool_args, self.client)
                self.send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                })
            except KeyError as exc:
                self.send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}})
            except Exception as exc:
                self.send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Tool call failed: {exc}"}],
                        "isError": True,
                    },
                })
            return

        self.send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})

    def run(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            # Keep initialize and ping synchronous so protocol startup order is strictly preserved.
            if isinstance(msg, dict) and msg.get("method") in {"initialize", "ping"}:
                self.handle_message(msg)
            else:
                self._executor.submit(self.handle_message, msg)


def main() -> None:
    try:
        client = PriceArbiterRestClient()
    except ValueError as exc:
        sys.stderr.write(f"Invalid configuration: {exc}\n")
        raise SystemExit(2)
    StdioMCPServer(client).run()


if __name__ == "__main__":
    main()
