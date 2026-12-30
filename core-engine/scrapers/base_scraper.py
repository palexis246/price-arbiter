from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

import httpx
from sqlmodel import Session

from config import Settings
from engine.currency import CurrencyService, normalize_country
from engine.url_utils import (
    is_comparison_host,
    is_excluded_host,
    is_non_product_url,
    locale_for_market,
)
from models import ZERO, Offer, StoreKnowledge, utcnow
from scrapers.anti_ban import (
    BLOCKED_RESOURCE_TYPES,
    AntiBanRateLimiter,
    RobotsPolicy,
    UnsafeURLError,
    extract_domain,
    is_safe_subresource_url,
    validate_remote_url,
)
from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError, clean_html_for_llm
from scrapers.store_templates import (
    RawOfferData,
    apply_destination_localization,
    apply_localization_and_taxes,
    detect_currency,
    detect_store_hints,
    detect_variant_mismatch,
    dismiss_cookie_banners,
    extract_json_ld_offer,
    extract_meta_or_dom_offer,
    extract_promo_hints,
    parse_price_decimal,
)

logger = logging.getLogger(__name__)

_BOT_WALL_MARKERS: tuple[str, ...] = (
    "enter the characters you see below",
    "sorry, we just need to make sure you're not a robot",
    "verify you are human",
    "enable javascript and cookies to continue",
    "just a moment...",
    "attention required! | cloudflare",
    "ci siamo quasi…",
    "sicherheitscheck",
    "cf-turnstile",
)


def _is_bot_wall_html(html: str) -> bool:
    lowered = html[:12_000].lower()
    if any(marker in lowered for marker in _BOT_WALL_MARKERS):
        return True
    compact = clean_html_for_llm(html, max_chars=600).lower()
    if len(compact) < 500 and ("recaptcha" in compact or "validating" in compact):
        return True
    return False


_PRICE_SIGNAL_RE = re.compile(
    r"(?:[€$£]\s*\d{1,6}(?:[.,]\d{1,2})?|\d{1,6}(?:[.,]\d{2})\s*(?:€|EUR|USD|GBP|CHF|zł|PLN)|\b(?:EUR|USD|GBP|CHF)\s*\d{1,6})",
    re.IGNORECASE,
)
_BUY_SIGNAL_RE = re.compile(
    r"\b(?:add to cart|add to basket|buy now|buy|in stock|acquista|aggiungi al carrello|disponibile|"
    r"kaufen|in den warenkorb|lieferbar|auf lager|acheter|ajouter au panier|en stock|comprar|"
    r"anadir al carrito|bestellen|order now|pre-order|preorder)\b",
    re.IGNORECASE,
)


def _looks_like_priced_product_html(html: str) -> bool:
    """Cheap deterministic gate before spending LLM tokens on noisy pages."""
    text = clean_html_for_llm(html, max_chars=12_000)
    if not text:
        return False
    return bool(_PRICE_SIGNAL_RE.search(text) and _BUY_SIGNAL_RE.search(text))


def _build_raw_from_llm(data: dict[str, Any], url: str, domain: str, fallback_currency: str) -> RawOfferData | None:
    unit_price = parse_price_decimal(data.get("unit_price"))
    if unit_price is None or unit_price <= ZERO:
        return None
    currency = detect_currency(data.get("currency"), domain, fallback_currency)
    raw_shipping = data.get("shipping_cost")
    parsed_shipping = parse_price_decimal(raw_shipping) if raw_shipping is not None else None
    shipping = parsed_shipping if parsed_shipping is not None else ZERO
    shipping_known = parsed_shipping is not None
    threshold = parse_price_decimal(data.get("free_shipping_threshold"))
    orig_price = parse_price_decimal(data.get("original_price"))
    raw_methods = data.get("payment_methods") or []
    methods = [str(m).strip().lower() for m in raw_methods if isinstance(m, str) and m.strip()]
    delivery_days = data.get("delivery_days")
    if delivery_days is not None:
        try:
            delivery_days = int(delivery_days)
        except (ValueError, TypeError):
            delivery_days = None

    return RawOfferData(
        url=url,
        domain=domain,
        title=str(data.get("title") or domain)[:400],
        unit_price=unit_price,
        original_price=orig_price,
        currency=currency,
        shipping_cost=shipping,
        shipping_known=shipping_known,
        free_shipping_threshold=threshold,
        in_stock=True if data.get("in_stock") is None else bool(data.get("in_stock")),
        on_sale=bool(data.get("on_sale")) if data.get("on_sale") is not None else (orig_price is not None and orig_price > unit_price),
        condition=str(data.get("condition") or "new").strip().lower(),
        ships_from_country=(str(data["ships_from_country"]).strip().upper()[:8] if data.get("ships_from_country") else None),
        courier=(str(data["courier"]).strip()[:120] if data.get("courier") else None),
        delivery_days=delivery_days,
        payment_methods=methods,
        shipping_currency=currency if shipping_known else None,
        extraction_method="llm_fallback",
        store_notes="",
    )


class OfferScraper:
    """Tiered scraper: HTTP+ETag/JSON-LD -> persistent Browserless CDP -> LLM HTML fallback."""

    def __init__(
        self,
        settings: Settings,
        rate_limiter: AntiBanRateLimiter,
        currency_service: CurrencyService,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.settings = settings
        self.rate_limiter = rate_limiter
        self.currency_service = currency_service
        self.llm_client = llm_client or LLMClient(settings)
        self.robots_policy = RobotsPolicy()
        self._http_client: httpx.AsyncClient | None = None
        self._http_sem = asyncio.Semaphore(max(4, settings.max_concurrent_scrapes * 3))
        self._shopify_countries_cache: dict[str, tuple[list[str] | None, float]] = {}
        self._pw: Any = None
        self._browser: Any = None
        self._browser_lock = asyncio.Lock()

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
        async with self._browser_lock:
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
                self._pw = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(12.0, connect=8.0),
                follow_redirects=False,
                headers={
                    "User-Agent": "PriceArbiter/1.1 (+https://github.com/palexis246/price-arbiter)",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
        return self._http_client

    @staticmethod
    def _extract_ships_to_countries(payload: Any) -> list[str] | None:
        if not isinstance(payload, dict):
            return None
        raw = payload.get("ships_to_countries")
        if not isinstance(raw, list):
            return None
        codes = sorted(
            {
                str(c).strip().upper()
                for c in raw
                if isinstance(c, str) and len(str(c).strip()) == 2 and str(c).strip().isalpha()
            }
        )
        return codes or None

    async def _fetch_shopify_shipping_countries(self, domain: str) -> list[str] | None:
        """Read public Shopify /meta.json ships_to_countries (cached per domain)."""
        now = time.monotonic()
        cached = self._shopify_countries_cache.get(domain)
        if cached is not None and (now - cached[1]) < (86_400.0 if cached[0] else 3_600.0):
            return cached[0]
        countries: list[str] | None = None
        meta_url = f"https://{domain}/meta.json"
        try:
            allowed, _delay = await self.robots_policy.check(meta_url, enabled=self.settings.respect_robots_txt)
            if not allowed:
                self._shopify_countries_cache[domain] = (None, now)
                return None
            client = self._get_http_client()
            cur = await asyncio.to_thread(validate_remote_url, meta_url, resolve_dns=True)
            for _hop in range(3):
                async with client.stream("GET", cur, headers={"Accept": "application/json"}) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                        cur = urljoin(cur, resp.headers["location"])
                        cur = await asyncio.to_thread(validate_remote_url, cur, resolve_dns=True)
                        continue
                    if resp.status_code != 200:
                        break
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "json" not in ctype:
                        break
                    raw = bytearray()
                    async for chunk in resp.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 512 * 1024:
                            break
                    payload = json.loads(bytes(raw).decode("utf-8", errors="replace"))
                    countries = self._extract_ships_to_countries(payload)
                    break
        except (httpx.HTTPError, UnsafeURLError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
            countries = None
        self._shopify_countries_cache[domain] = (countries, now)
        return countries

    async def _destination_shipping_supported(self, domain: str, country_code: str) -> bool | None:
        dest = normalize_country(country_code)
        if not dest:
            return None
        countries = await self._fetch_shopify_shipping_countries(domain)
        if not countries:
            return None
        return dest in countries

    async def _fetch_html_via_http(
        self,
        offer: Offer,
        *,
        postal_code: str,
        country_code: str,
        crawl_delay: float | None = None,
    ) -> tuple[str | None, int, str | None, str | None]:
        """Conditional HTTP GET with bounded stream body and manual SSRF-checked redirects.

        Returns (html_or_None, status, etag, last_modified). Status 304 means unchanged.
        """
        domain = extract_domain(offer.url)
        client = self._get_http_client()
        _locale, accept_lang, _tz = locale_for_market(country_code, domain)
        cur = offer.url

        for _hop in range(6):
            safe_url = await asyncio.to_thread(validate_remote_url, cur, resolve_dns=True)
            headers: dict[str, str] = {"Accept-Language": accept_lang}
            if offer.etag:
                headers["If-None-Match"] = offer.etag
            if offer.last_modified_header:
                headers["If-Modified-Since"] = offer.last_modified_header

            async with self.rate_limiter.http_acquire(domain, min_delay_sec=crawl_delay):
                async with self._http_sem:
                    async with client.stream("GET", safe_url, headers=headers) as resp:
                        status = resp.status_code
                        if status in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                            nxt = urljoin(safe_url, resp.headers["location"])
                            # Validate next hop before following; loop revalidates DNS too.
                            await asyncio.to_thread(validate_remote_url, nxt, resolve_dns=True)
                            cur = nxt
                            continue
                        et = resp.headers.get("etag")
                        lm = resp.headers.get("last-modified")
                        if status == 304:
                            return None, 304, et, lm
                        if status != 200:
                            return None, status, et, lm
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) >= self.settings.max_html_bytes:
                                break
                        encoding = resp.charset_encoding or "utf-8"
                        text = bytes(buf).decode(encoding, errors="replace")
                        return text, 200, et, lm
        return None, 0, None, None

    async def _get_browser(self) -> Any:
        from playwright.async_api import async_playwright

        async with self._browser_lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            self._browser = None
            if self._pw is None:
                self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(self.settings.browserless_endpoint)
            return self._browser

    async def fetch_html_via_browserless(
        self,
        url: str,
        *,
        postal_code: str,
        country_code: str,
        crawl_delay: float | None = None,
    ) -> tuple[str, int]:
        safe_url = await asyncio.to_thread(validate_remote_url, url, resolve_dns=True)
        domain = extract_domain(safe_url)
        _locale, accept_lang, tz_id = locale_for_market(country_code, domain)

        async with self.rate_limiter.acquire(domain, min_delay_sec=crawl_delay) as profile:
            browser = await self._get_browser()
            context = None
            try:
                # Keep Browserless native User-Agent and client hints; localize language/timezone
                # like a normal local user so merchants render local currency and VAT.
                context = await browser.new_context(
                    locale=_locale,
                    timezone_id=tz_id,
                    extra_http_headers={"Accept-Language": accept_lang},
                    viewport={"width": profile.viewport_width, "height": profile.viewport_height},
                )
                page = await context.new_page()

                async def _route_filter(route: Any) -> None:
                    req = route.request
                    if req.resource_type in BLOCKED_RESOURCE_TYPES:
                        await route.abort()
                        return
                    if not is_safe_subresource_url(req.url):
                        await route.abort()
                        return
                    if req.resource_type == "document" and req.is_navigation_request():
                        try:
                            await asyncio.to_thread(validate_remote_url, req.url, resolve_dns=True)
                        except UnsafeURLError:
                            await route.abort()
                            return
                    await route.continue_()

                await page.route("**/*", _route_filter)
                response = await page.goto(safe_url, wait_until="domcontentloaded", timeout=35_000)
                status = response.status if response else 0
                if status in {403, 429, 503}:
                    delay = await self.rate_limiter.record_block(domain, status)
                    logger.warning("Domain %s returned HTTP %d; backing off for %.1fs", domain, status, delay)
                    return "", status

                # SSRF guard on redirect targets and client-side navigation chains.
                try:
                    final_url = page.url or safe_url
                    await asyncio.to_thread(validate_remote_url, final_url, resolve_dns=True)
                except UnsafeURLError as exc:
                    raise UnsafeURLError("Redirect target failed SSRF validation") from exc

                try:
                    await page.wait_for_load_state("networkidle", timeout=5_000)
                except Exception:
                    await page.wait_for_timeout(1_000)

                await dismiss_cookie_banners(page)
                await apply_destination_localization(page, postal_code, country_code, domain=domain)

                html = ""
                for attempt in range(2):
                    try:
                        html = await page.content()
                        break
                    except Exception:
                        if attempt == 0:
                            await page.wait_for_timeout(1_000)
                        else:
                            raise

                return html[: self.settings.max_html_bytes], status
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass

    async def parse_html_snapshot(
        self,
        html: str,
        url: str,
        *,
        session: Session,
        store_rule: StoreKnowledge | None = None,
        postal_code: str,
        country_code: str,
        target_currency: str,
        allow_llm: bool = True,
    ) -> RawOfferData | None:
        domain = extract_domain(url)
        raw = extract_json_ld_offer(html, url, domain, target_currency)
        if raw is not None:
            hints = detect_store_hints(html, domain)
            raw.payment_methods = sorted(set(raw.payment_methods) | set(hints["payment_methods"]))
            if raw.free_shipping_threshold is None:
                raw.free_shipping_threshold = hints["free_shipping_threshold"]
            if raw.vat_included is None:
                raw.vat_included = hints["vat_included"]
            note_parts = [p for p in (raw.store_notes, hints["notes"]) if p]
            raw.store_notes = "; ".join(dict.fromkeys(note_parts))
            return raw

        raw = extract_meta_or_dom_offer(html, url, domain, target_currency)
        if raw is not None:
            return raw

        if allow_llm and self.llm_client.enabled:
            if is_non_product_url(url) or is_excluded_host(domain) or _is_bot_wall_html(html):
                logger.info("Skipping LLM HTML fallback for non-product or bot-wall page: %s", url)
                return None
            if not _looks_like_priced_product_html(html):
                logger.info("Skipping LLM HTML fallback (no visible price + buy-box signals) on %s", domain)
                return None
            try:
                data = await self.llm_client.extract_offer_from_html(
                    session,
                    url=url,
                    raw_html=html,
                    store_rule=store_rule,
                    postal_code=postal_code,
                    country_code=country_code,
                )
                llm_raw = _build_raw_from_llm(data, url, domain, target_currency)
                if llm_raw is not None:
                    # Only attach promo codes verbatim from raw merchant HTML, never from LLM output.
                    llm_raw.promo_hints = extract_promo_hints(html, domain)
                    hints = detect_store_hints(html, domain)
                    llm_raw.store_notes = hints["notes"]
                    if llm_raw.vat_included is None:
                        llm_raw.vat_included = hints["vat_included"]
                    if llm_raw.free_shipping_threshold is None:
                        llm_raw.free_shipping_threshold = hints["free_shipping_threshold"]
                return llm_raw
            except TokenBudgetExceededError:
                logger.warning("Skipping LLM fallback for %s due to daily token budget", url)
            except Exception as exc:
                logger.warning("LLM HTML fallback failed on %s (%s)", domain, type(exc).__name__)

        return None

    async def _persist_raw(
        self,
        offer: Offer,
        raw: RawOfferData,
        localized: dict[str, Any],
        session: Session,
        *,
        now: Any,
        product_name: str,
        product_identifier: str | None,
        needs_browser: bool,
        shipping_destination_supported: bool | None = None,
    ) -> Offer:
        domain = extract_domain(offer.url)
        store_rule = session.get(StoreKnowledge, domain) if session is not None else None
        offer.domain = domain
        offer.title = raw.title or offer.title or domain
        offer.seller = raw.seller or offer.seller
        offer.condition = "deposit" if raw.is_deposit else (raw.condition or "new")
        offer.unit_price = localized["unit_price"]
        offer.original_price = raw.original_price
        offer.currency = raw.currency
        offer.converted_unit_price = localized["converted_unit_price"]
        offer.shipping_cost = localized["shipping_cost"]
        offer.converted_shipping_cost = localized["converted_shipping_cost"]
        offer.shipping_known = raw.shipping_known
        if shipping_destination_supported is not None:
            offer.shipping_destination_supported = shipping_destination_supported
        offer.is_aggregate_offer = raw.is_aggregate_offer
        offer.free_shipping_threshold = raw.free_shipping_threshold
        offer.free_shipping_threshold_currency = raw.currency if raw.free_shipping_threshold is not None else None
        offer.estimated_vat = localized["estimated_vat"]
        offer.estimated_duty = localized["estimated_duty"]
        offer.estimated_handling_fee = localized.get("estimated_handling_fee", ZERO)
        offer.vat_included = localized.get("vat_included", True)
        offer.gtin = raw.gtin or offer.gtin
        offer.mpn = raw.mpn or offer.mpn
        offer.promo_hints = raw.promo_hints
        offer.variant_flag = detect_variant_mismatch(
            product_name,
            offer.title,
            offer.url,
            product_identifier=product_identifier,
            offer_gtin=offer.gtin,
            offer_mpn=offer.mpn,
        )
        offer.ships_from_country = localized["origin_country"]
        offer.courier = raw.courier or (store_rule.default_courier if store_rule else offer.courier)
        offer.delivery_days = raw.delivery_days if raw.delivery_days is not None else offer.delivery_days
        offer.payment_methods = raw.payment_methods or offer.payment_methods
        offer.in_stock = raw.in_stock
        offer.on_sale = raw.on_sale or (raw.original_price is not None and raw.original_price > localized["unit_price"])
        offer.extraction_method = raw.extraction_method
        offer.needs_browser = needs_browser
        offer.last_error = None
        offer.last_checked_at = now
        offer.price_last_verified_at = now
        offer.updated_at = now

        if session is not None and (raw.store_notes or raw.payment_methods):
            self._merge_store_knowledge(session, domain, raw)

        session.add(offer)
        session.commit()
        session.refresh(offer)
        return offer

    async def scrape_offer(
        self,
        offer: Offer,
        *,
        session: Session,
        postal_code: str,
        country_code: str,
        target_currency: str,
        html_override: str | None = None,
        product_name: str = "",
        product_identifier: str | None = None,
    ) -> Offer:
        domain = extract_domain(offer.url)
        store_rule = session.get(StoreKnowledge, domain) if session is not None else None
        now = utcnow()
        shipping_destination_supported: bool | None = None

        try:
            if html_override is None:
                if is_excluded_host(domain):
                    offer.last_error = "comparison_site_not_merchant" if is_comparison_host(domain) else "non_merchant_domain"
                    offer.last_checked_at = now
                    offer.updated_at = now
                    session.add(offer)
                    session.commit()
                    return offer

                if is_non_product_url(offer.url) and (offer.extraction_method or "") != "manual_entry":
                    offer.variant_flag = offer.variant_flag or "non_product_page"
                    offer.last_error = "non_product_page"
                    offer.last_checked_at = now
                    offer.updated_at = now
                    session.add(offer)
                    session.commit()
                    return offer

                crawl_delay: float | None = None
                if self.settings.respect_robots_txt:
                    allowed, crawl_delay = await self.robots_policy.check(offer.url, enabled=True)
                    if not allowed:
                        offer.last_error = "robots_disallowed"
                        offer.last_checked_at = now
                        offer.updated_at = now
                        session.add(offer)
                        session.commit()
                        return offer

                shipping_destination_supported = await self._destination_shipping_supported(domain, country_code)

            else:
                crawl_delay = None

            # Tier 1: plain HTTP + conditional ETag + JSON-LD/meta (zero browser slots, zero LLM tokens).
            if html_override is None and not offer.needs_browser:
                http_html, http_status, et, lm = await self._fetch_html_via_http(
                    offer,
                    postal_code=postal_code,
                    country_code=country_code,
                    crawl_delay=crawl_delay,
                )
                has_cached_price = (offer.converted_unit_price or ZERO) > ZERO or (offer.unit_price or ZERO) > ZERO
                if http_status == 304 and has_cached_price:
                    offer.last_error = None
                    if shipping_destination_supported is not None:
                        offer.shipping_destination_supported = shipping_destination_supported
                    offer.last_checked_at = now
                    offer.price_last_verified_at = now
                    offer.updated_at = now
                    session.add(offer)
                    session.commit()
                    session.refresh(offer)
                    await self.rate_limiter.record_success(domain)
                    return offer

                if http_status in {403, 429, 503}:
                    await self.rate_limiter.record_block(domain, http_status)
                elif http_status in {404, 410}:
                    offer.last_error = f"http_{http_status}"
                    offer.last_checked_at = now
                    offer.updated_at = now
                    session.add(offer)
                    session.commit()
                    return offer
                elif http_html and http_status == 200:
                    if _is_bot_wall_html(http_html):
                        await self.rate_limiter.record_block(domain, 429)
                    else:
                        raw_http = await self.parse_html_snapshot(
                            http_html,
                            offer.url,
                            session=session,
                            store_rule=store_rule,
                            postal_code=postal_code,
                            country_code=country_code,
                            target_currency=target_currency,
                            allow_llm=False,
                        )
                        if raw_http is not None and raw_http.unit_price and raw_http.unit_price > ZERO:
                            if et:
                                offer.etag = et[:128]
                            if lm:
                                offer.last_modified_header = lm[:120]
                            localized = await apply_localization_and_taxes(
                                raw_http,
                                session=session,
                                currency_service=self.currency_service,
                                target_currency=target_currency,
                                dest_country=country_code,
                                store_rule=store_rule,
                            )
                            await self.rate_limiter.record_success(domain)
                            return await self._persist_raw(
                                offer,
                                raw_http,
                                localized,
                                session,
                                now=now,
                                product_name=product_name,
                                product_identifier=product_identifier,
                                needs_browser=False,
                                shipping_destination_supported=shipping_destination_supported,
                            )

            # Tier 2: real Chromium via Browserless CDP for JS-rendered prices, local shipping, or HTTP blocks.
            if html_override is not None:
                html = html_override
            else:
                html, status = await self.fetch_html_via_browserless(
                    offer.url,
                    postal_code=postal_code,
                    country_code=country_code,
                    crawl_delay=crawl_delay,
                )
                if status in {403, 429, 503} or not html:
                    if status in {403, 503}:
                        offer.last_error = "bot_challenge_blocked"
                        await self.rate_limiter.record_block(domain, status)
                    else:
                        offer.last_error = f"http_{status}" if status else "empty_response"
                    offer.last_checked_at = now
                    offer.updated_at = now
                    session.add(offer)
                    session.commit()
                    return offer

            raw = await self.parse_html_snapshot(
                html,
                offer.url,
                session=session,
                store_rule=store_rule,
                postal_code=postal_code,
                country_code=country_code,
                target_currency=target_currency,
                allow_llm=True,
            )
            if raw is None or raw.unit_price is None or raw.unit_price <= ZERO:
                is_wall = _is_bot_wall_html(html)
                offer.last_error = "bot_challenge_blocked" if is_wall else "extraction_failed"
                if is_wall:
                    await self.rate_limiter.record_block(domain, 429)
                offer.last_checked_at = now
                offer.updated_at = now
                session.add(offer)
                session.commit()
                return offer

            localized = await apply_localization_and_taxes(
                raw,
                session=session,
                currency_service=self.currency_service,
                target_currency=target_currency,
                dest_country=country_code,
                store_rule=store_rule,
            )
            await self.rate_limiter.record_success(domain)
            return await self._persist_raw(
                offer,
                raw,
                localized,
                session,
                now=now,
                product_name=product_name,
                product_identifier=product_identifier,
                needs_browser=(html_override is None),
                shipping_destination_supported=shipping_destination_supported,
            )
        except UnsafeURLError:
            offer.last_error = "unsafe_url_blocked"
        except Exception as exc:
            # Store clean error class names only (no URLs, query tokens, or internal stack traces).
            offer.last_error = f"scrape_error:{type(exc).__name__}"[:120]
            logger.warning("Scraping failed on %s (%s)", domain, type(exc).__name__)

        offer.last_checked_at = now
        offer.updated_at = now
        session.add(offer)
        session.commit()
        return offer

    def _merge_store_knowledge(self, session: Session, domain: str, raw: RawOfferData) -> None:
        if is_excluded_host(domain):
            return
        rule = session.get(StoreKnowledge, domain)
        if rule is None:
            rule = StoreKnowledge(domain=domain)
        if raw.payment_methods:
            merged = sorted({m.lower() for m in (rule.payment_methods or [])} | {m.lower() for m in raw.payment_methods})
            rule.payment_methods = merged
        if raw.vat_included is not None and not rule.notes:
            rule.vat_included = raw.vat_included
        # Persist only deterministic store-level policy hints, never product-specific notes.
        safe_notes = [
            part.strip()
            for part in raw.store_notes.split(";")
            if part.strip().startswith(("free shipping detected at ", "prices may exclude VAT"))
        ]
        for note in safe_notes:
            if note not in rule.notes:
                rule.notes = (f"{rule.notes}; {note}".strip("; "))[:2000]
        rule.updated_at = utcnow()
        session.add(rule)
        session.commit()
