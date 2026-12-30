from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from scrapers.anti_ban import UnsafeURLError, extract_domain, validate_remote_url

logger = logging.getLogger(__name__)

# Large platforms that never run vanilla Shopify/WooCommerce on their apex host.
_SKIP_APEX_HOSTS = frozenset(
    {
        "amazon.com", "amazon.co.uk", "amazon.de", "amazon.it", "amazon.fr", "amazon.es",
        "ebay.com", "ebay.co.uk", "ebay.de", "ebay.it", "walmart.com", "aliexpress.com",
        "etsy.com", "temu.com", "shein.com", "cardmarket.com", "tcgplayer.com", "rakuten.co.jp",
    }
)

_SHOPIFY_PATH_MARKERS = ("/products/", "/product/")


class StorefrontSearchClient:
    """Discovers product URLs via public Shopify Suggest and WooCommerce Store APIs.

    Protocol-based (works on any merchant running those platforms, no hardcoded store list).
    Positive/negative platform fingerprints cached 24h in memory to avoid repeat probes.
    """

    def __init__(self, *, timeout_sec: float = 6.0, cache_ttl_sec: float = 86_400.0) -> None:
        self.timeout_sec = timeout_sec
        self.cache_ttl_sec = cache_ttl_sec
        self._platform_cache: dict[str, tuple[str | None, float]] = {}

    @staticmethod
    def _platform_of_shopify_payload(payload: Any) -> bool:
        return isinstance(payload, dict) and isinstance((payload.get("resources") or {}).get("results"), dict)

    @staticmethod
    def _platform_of_wc_payload(payload: Any) -> bool:
        return (
            isinstance(payload, list)
            and bool(payload)
            and isinstance(payload[0], dict)
            and "permalink" in payload[0]
            and "prices" in payload[0]
        )

    async def discover_domain(
        self,
        domain: str,
        query_text: str,
        *,
        client: httpx.AsyncClient | None = None,
        limit: int = 8,
    ) -> tuple[str | None, list[dict[str, str]]]:
        """Return (platform, items). platform is 'shopify', 'woocommerce' or None."""
        clean_dom = extract_domain(domain)
        if not clean_dom or clean_dom in _SKIP_APEX_HOSTS:
            return None, []
        q = (query_text or "").strip()
        if len(q) < 2:
            return None, []

        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout_sec, follow_redirects=False)
        try:
            now = time.monotonic()
            cached = self._platform_cache.get(clean_dom)
            if cached is not None and (now - cached[1]) < self.cache_ttl_sec:
                cached_plat = cached[0]
                if cached_plat is None:
                    return None, []
                try:
                    if cached_plat == "shopify":
                        items = await self._query_shopify(clean_dom, q, http, limit)
                        return "shopify", items
                    if cached_plat == "woocommerce":
                        items = await self._query_wc(clean_dom, q, http, limit)
                        return "woocommerce", items
                except Exception:
                    return cached_plat, []

            plat, items = await self._probe(clean_dom, q, http, limit)
            self._platform_cache[clean_dom] = (plat, now)
            return plat, items
        except (UnsafeURLError, httpx.HTTPError, ValueError) as exc:
            logger.debug("Storefront probe skipped on %s (%s)", clean_dom, type(exc).__name__)
            return None, []
        finally:
            if owns_client:
                await http.aclose()

    async def _probe(
        self,
        domain: str,
        q: str,
        http: httpx.AsyncClient,
        limit: int,
    ) -> tuple[str | None, list[dict[str, str]]]:
        try:
            shop_payload = await self._get_json_bounded(
                f"https://{domain}/search/suggest.json",
                {
                    "q": q,
                    "resources[type]": "product",
                    "resources[limit]": str(max(1, min(limit, 10))),
                    "resources[options][unavailable_products]": "last",
                },
                http,
            )
            if self._platform_of_shopify_payload(shop_payload):
                return "shopify", self._shopify_items_from_payload(shop_payload, domain, limit)
        except Exception:
            pass

        try:
            wc_items = await self._query_wc(domain, q, http, limit)
            if wc_items:
                return "woocommerce", wc_items
        except Exception:
            pass
        return None, []

    async def _get_json_bounded(self, url: str, params: dict[str, Any], http: httpx.AsyncClient) -> Any | None:
        cur = url
        for _hop in range(3):
            safe = await asyncio.to_thread(validate_remote_url, cur, resolve_dns=True)
            async with http.stream("GET", safe, params=params if cur == url else None, headers={"Accept": "application/json"}) as resp:
                if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                    from urllib.parse import urljoin

                    cur = urljoin(safe, resp.headers["location"])
                    continue
                if resp.status_code != 200:
                    return None
                ctype = (resp.headers.get("content-type") or "").lower()
                if "json" not in ctype:
                    return None
                raw = bytearray()
                async for chunk in resp.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 2 * 1024 * 1024:
                        return None
                import json

                try:
                    return json.loads(bytes(raw).decode("utf-8", errors="replace"))
                except ValueError:
                    return None
        return None

    async def _query_shopify(
        self,
        domain: str,
        q: str,
        http: httpx.AsyncClient,
        limit: int,
    ) -> list[dict[str, str]]:
        payload = await self._get_json_bounded(
            f"https://{domain}/search/suggest.json",
            {
                "q": q,
                "resources[type]": "product",
                "resources[limit]": str(max(1, min(limit, 10))),
                "resources[options][unavailable_products]": "last",
            },
            http,
        )
        return self._shopify_items_from_payload(payload, domain, limit)

    def _shopify_items_from_payload(self, payload: Any, domain: str, limit: int) -> list[dict[str, str]]:
        if not self._platform_of_shopify_payload(payload):
            return []
        products = payload["resources"]["results"].get("products") or []
        out: list[dict[str, str]] = []
        for prod in products:
            if not isinstance(prod, dict):
                continue
            handle = str(prod.get("handle") or "").strip()
            raw_url = str(prod.get("url") or "").strip()
            url = ""
            if raw_url.startswith("http"):
                parsed = urlparse(raw_url)
                if parsed.hostname and extract_domain(parsed.hostname) == extract_domain(domain):
                    url = f"https://{domain}{parsed.path}" if not parsed.path.startswith("/products/") else f"https://{domain}/products/{handle}"
            elif handle:
                url = f"https://{domain}/products/{handle}"
            elif raw_url.startswith("/products/"):
                url = f"https://{domain}{raw_url.split('?')[0]}"
            if not url or not any(m in url for m in _SHOPIFY_PATH_MARKERS):
                continue
            title = str(prod.get("title") or "").strip()[:300]
            price = str(prod.get("price") or "").strip()
            avail = prod.get("available")
            out.append(
                {
                    "url": url,
                    "title": title,
                    "snippet": f"price {price}" if price else "",
                    "platform": "shopify",
                    "price_hint": price,
                    "in_stock": "1" if avail is not False else "0",
                }
            )
            if len(out) >= limit:
                break
        return out

    async def _query_wc(
        self,
        domain: str,
        q: str,
        http: httpx.AsyncClient,
        limit: int,
    ) -> list[dict[str, str]]:
        payload = await self._get_json_bounded(
            f"https://{domain}/wp-json/wc/store/v1/products",
            {"search": q, "per_page": str(max(1, min(limit, 10)))},
            http,
        )
        if not isinstance(payload, list):
            return []
        out: list[dict[str, str]] = []
        for prod in payload:
            if not isinstance(prod, dict) or "permalink" not in prod:
                continue
            url = str(prod.get("permalink") or "").strip()
            if not url.startswith("http"):
                continue
            title = str(prod.get("name") or "").strip()[:300]
            prices = prod.get("prices") or {}
            minor = int(prices.get("currency_minor_unit") or 2) if str(prices.get("currency_minor_unit") or "2").isdigit() else 2
            raw_p = prices.get("price")
            price_str = ""
            if raw_p is not None and str(raw_p).isdigit():
                from decimal import Decimal

                pdec = Decimal(int(raw_p)) / (Decimal(10) ** minor)
                cur = str(prices.get("currency_code") or "").strip()
                price_str = f"{pdec} {cur}".strip()
            avail = prod.get("is_in_stock")
            out.append(
                {
                    "url": url,
                    "title": title,
                    "snippet": price_str,
                    "platform": "woocommerce",
                    "price_hint": price_str,
                    "in_stock": "1" if avail is not False else "0",
                }
            )
            if len(out) >= limit:
                break
        return out
