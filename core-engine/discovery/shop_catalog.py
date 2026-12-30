from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any

import httpx

from engine.url_utils import canonicalize_url, is_excluded_host
from scrapers.anti_ban import UnsafeURLError, extract_domain, validate_remote_url
from scrapers.store_templates import detect_variant_mismatch

logger = logging.getLogger(__name__)

_ZERO_DECIMAL_CURRENCIES = frozenset({"JPY", "KRW", "CLP", "VND", "HUF"})
_PROTOCOL_VERSION = "2026-07-28"
ZERO_DEC = Decimal("0")


class ShopCatalogClient:
    """Stateless JSON-RPC client for Shopify's official keyless Shop MCP search_catalog tool.

    Returns candidate merchant product URLs only. Prices and GTINs are still verified by OfferScraper.
    """

    def __init__(self, url: str = "https://mcp.shop.com/", *, timeout_sec: float = 25.0, max_bytes: int = 3 * 1024 * 1024) -> None:
        self.url = url.rstrip("/") + "/"
        self.timeout_sec = timeout_sec
        self.max_bytes = max_bytes
        self.last_error: str | None = None

    @staticmethod
    def _meta() -> dict[str, Any]:
        return {
            "io.modelcontextprotocol/protocolVersion": _PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "price-arbiter", "version": "1.1.0"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }

    async def search(
        self,
        query: str,
        *,
        country_code: str = "IT",
        currency: str = "EUR",
        product_name: str = "",
        product_identifier: str | None = None,
        limit: int = 30,
        client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if len(q) < 2:
            return []
        self.last_error = None
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout_sec)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": _PROTOCOL_VERSION,
            "Mcp-Method": "tools/call",
            "Mcp-Name": "search_catalog",
            "User-Agent": "PriceArbiter/1.1 (+https://github.com/palexis246/price-arbiter)",
        }
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "search_catalog",
                "arguments": {
                    "catalog": {
                        "query": q,
                        "context": {
                            "address_country": (country_code or "IT").upper(),
                            "currency": (currency or "EUR").upper(),
                        },
                    }
                },
                "_meta": self._meta(),
            },
        }
        try:
            cur = self.url
            payload: dict[str, Any] | None = None
            for _hop in range(3):
                safe = await asyncio.to_thread(validate_remote_url, cur, resolve_dns=True)
                async with http.stream("POST", safe, json=body, headers=headers) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                        from urllib.parse import urljoin

                        cur = urljoin(safe, resp.headers["location"])
                        continue
                    if resp.status_code == 429:
                        self.last_error = "http_429_rate_limited"
                        return []
                    if resp.status_code != 200:
                        self.last_error = f"http_{resp.status_code}"
                        return []
                    raw = bytearray()
                    async for chunk in resp.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > self.max_bytes:
                            self.last_error = "response_too_large"
                            return []
                    ctype = (resp.headers.get("content-type") or "").lower()
                    text = bytes(raw).decode("utf-8", errors="replace")
                    if "text/event-stream" in ctype:
                        data_str = ""
                        for line in text.splitlines():
                            if line.startswith("data:"):
                                data_str = line[5:].strip()
                                break
                        payload = json.loads(data_str) if data_str else None
                    else:
                        payload = json.loads(text)
                    break

            if not isinstance(payload, dict):
                self.last_error = "invalid_jsonrpc_payload"
                return []
            if payload.get("error"):
                self.last_error = "jsonrpc_error"
                return []
            result = payload.get("result") or {}
            if result.get("isError"):
                self.last_error = "tool_error"
                return []
            inner: dict[str, Any] | None = None
            for block in result.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    try:
                        cand = json.loads(block["text"])
                        if isinstance(cand, dict):
                            inner = cand
                            break
                    except ValueError:
                        continue
            if inner is None and isinstance(result.get("structuredContent"), dict):
                inner = result["structuredContent"]
            if not inner:
                return []
            return self._extract_offers_from_products(
                inner.get("products") or [],
                query=q,
                product_name=product_name or query,
                product_identifier=product_identifier,
                limit=limit,
            )
        except (UnsafeURLError, httpx.HTTPError, ValueError, KeyError) as exc:
            self.last_error = type(exc).__name__
            logger.warning("Shop catalog search failed (%s)", type(exc).__name__)
            return []
        finally:
            if owns_client:
                await http.aclose()

    @staticmethod
    def _price_hint(variant: dict[str, Any]) -> str:
        price = variant.get("price")
        if not isinstance(price, dict):
            return ""
        amount = price.get("amount")
        cur = str(price.get("currency") or "").upper()
        try:
            raw = Decimal(str(amount))
        except Exception:
            return ""
        minor = 0 if cur in _ZERO_DECIMAL_CURRENCIES else 2
        dec = raw / (Decimal(10) ** minor) if amount is not None else ZERO_DEC
        return f"{dec:.2f} {cur}".strip() if cur else f"{dec:.2f}"

    @staticmethod
    def _extract_offers_from_products(
        products: list[Any],
        *,
        query: str,
        product_name: str,
        product_identifier: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        target_q = product_name or query
        out: list[dict[str, Any]] = []
        for prod in products:
            if not isinstance(prod, dict):
                continue
            prod_title = str(prod.get("title") or "").strip()
            variants = prod.get("variants") or []
            best_item: dict[str, Any] | None = None
            best_key: tuple[int, int, int] | None = None
            for var in variants:
                if not isinstance(var, dict):
                    continue
                raw_url = str(var.get("url") or "").strip()
                if not raw_url.startswith("http"):
                    continue
                canon = canonicalize_url(raw_url)
                domain = extract_domain(canon)
                if not domain or is_excluded_host(domain):
                    continue
                var_title = str(var.get("title") or "").strip()
                full_title = prod_title if (not var_title or var_title.lower() == "default title" or var_title in prod_title) else f"{prod_title} {var_title}"
                flag = detect_variant_mismatch(
                    target_q,
                    full_title,
                    canon,
                    product_identifier=product_identifier,
                )
                if flag is not None:
                    continue

                avail = (var.get("availability") or {}).get("available")
                in_stock_rank = 1 if avail is not False else 0
                # Token overlap with target query for variant selection inside a single product.
                q_tokens = {t.lower() for t in query.replace("-", " ").split() if len(t) >= 2}
                h_tokens = full_title.lower()
                overlap = sum(1 for t in q_tokens if t in h_tokens)
                price_hint = ShopCatalogClient._price_hint(var)
                item = {
                    "url": canon,
                    "title": full_title[:300],
                    "snippet": price_hint,
                    "engine": "shop_catalog",
                    "source": "shop_catalog",
                    "price_hint": price_hint,
                    "in_stock_hint": "1" if avail is not False else "0",
                }
                # Prefer variants matching query tokens, then in-stock, then shorter clean URLs.
                key = (overlap, in_stock_rank, -len(canon))
                if best_key is None or key > best_key:
                    best_key = key
                    best_item = item
            if best_item is not None:
                out.append(best_item)
                if len(out) >= limit:
                    break
        return out
