from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Any

from sqlmodel import Session

from config import Settings
from engine.currency import CurrencyService
from models import ZERO, Offer, StoreKnowledge, utcnow
from discovery.global_finder import is_non_product_url
from scrapers.anti_ban import BLOCKED_RESOURCE_TYPES, AntiBanRateLimiter, extract_domain, validate_remote_url
from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError, clean_html_for_llm
from scrapers.store_templates import (
    RawOfferData,
    apply_destination_localization,
    apply_localization_and_taxes,
    detect_currency,
    detect_store_hints,
    dismiss_cookie_banners,
    extract_json_ld_offer,
    extract_meta_or_dom_offer,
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
    # Catch short interstitial verification pages (e.g. "Validating please wait" + reCAPTCHA).
    compact = clean_html_for_llm(html, max_chars=600).lower()
    if len(compact) < 500 and ("recaptcha" in compact or "validating" in compact):
        return True
    return False


def _build_raw_from_llm(data: dict[str, Any], url: str, domain: str, fallback_currency: str) -> RawOfferData | None:
    unit_price = parse_price_decimal(data.get("unit_price"))
    if unit_price is None or unit_price <= ZERO:
        return None
    currency = detect_currency(data.get("currency"), domain, fallback_currency)
    shipping = parse_price_decimal(data.get("shipping_cost")) or ZERO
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
        free_shipping_threshold=threshold,
        in_stock=True if data.get("in_stock") is None else bool(data.get("in_stock")),
        on_sale=bool(data.get("on_sale")) if data.get("on_sale") is not None else (orig_price is not None and orig_price > unit_price),
        condition=str(data.get("condition") or "new").strip().lower(),
        ships_from_country=(str(data["ships_from_country"]).strip().upper()[:8] if data.get("ships_from_country") else None),
        courier=(str(data["courier"]).strip()[:120] if data.get("courier") else None),
        delivery_days=delivery_days,
        payment_methods=methods,
        extraction_method="llm_fallback",
        store_notes=str(data.get("store_notes") or "")[:500],
    )


class OfferScraper:
    """Cascading scraper: JSON-LD -> Universal Meta Template -> LLM HTML Fallback."""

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

    async def fetch_html_via_browserless(
        self,
        url: str,
        *,
        postal_code: str,
        country_code: str,
    ) -> tuple[str, int]:
        from playwright.async_api import async_playwright

        safe_url = await asyncio.to_thread(validate_remote_url, url, resolve_dns=True)
        domain = extract_domain(safe_url)

        async with self.rate_limiter.acquire(domain) as profile:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(self.settings.browserless_endpoint)
                context = None
                try:
                    # Preserve Browserless Chromium's native User-Agent and client hints
                    # so TLS/JS/header fingerprints remain consistent.
                    context = await browser.new_context(
                        locale=profile.accept_language.split(",")[0],
                        viewport={"width": profile.viewport_width, "height": profile.viewport_height},
                    )
                    page = await context.new_page()

                    async def _route_filter(route: Any) -> None:
                        if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                            await route.abort()
                        else:
                            await route.continue_()

                    await page.route("**/*", _route_filter)
                    response = await page.goto(safe_url, wait_until="domcontentloaded", timeout=35_000)
                    status = response.status if response else 0
                    if status in {403, 429}:
                        delay = await self.rate_limiter.record_block(domain, status)
                        logger.warning("Domain %s returned HTTP %d; backing off for %.1fs", domain, status, delay)
                        return "", status

                    try:
                        await page.wait_for_load_state("networkidle", timeout=6_000)
                    except Exception:
                        await page.wait_for_timeout(1_500)

                    await dismiss_cookie_banners(page)
                    await apply_destination_localization(page, postal_code, country_code)

                    html = ""
                    for attempt in range(2):
                        try:
                            html = await page.content()
                            break
                        except Exception:
                            if attempt == 0:
                                await page.wait_for_timeout(1_500)
                            else:
                                raise

                    await self.rate_limiter.record_success(domain)
                    return html[: self.settings.max_html_bytes], status
                finally:
                    if context is not None:
                        await context.close()
                    await browser.close()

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
            raw.store_notes = hints["notes"]
            return raw

        raw = extract_meta_or_dom_offer(html, url, domain, target_currency)
        if raw is not None:
            return raw

        if self.llm_client.enabled:
            if is_non_product_url(url) or _is_bot_wall_html(html):
                logger.info("Skipping LLM HTML fallback for non-product or bot-wall page: %s", url)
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
                return _build_raw_from_llm(data, url, domain, target_currency)
            except TokenBudgetExceededError:
                logger.warning("Skipping LLM fallback for %s due to daily token budget", url)
            except Exception as exc:
                logger.warning("LLM HTML fallback failed for %s: %s", url, exc)

        return None

    async def scrape_offer(
        self,
        offer: Offer,
        *,
        session: Session,
        postal_code: str,
        country_code: str,
        target_currency: str,
        html_override: str | None = None,
    ) -> Offer:
        domain = extract_domain(offer.url)
        store_rule = session.get(StoreKnowledge, domain)
        now = utcnow()

        try:
            if html_override is not None:
                html = html_override
            else:
                html, status = await self.fetch_html_via_browserless(
                    offer.url,
                    postal_code=postal_code,
                    country_code=country_code,
                )
                if status in {403, 429} or not html:
                    if status == 403:
                        offer.last_error = "bot_challenge_blocked"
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
            )
            if raw is None or raw.unit_price is None:
                offer.last_error = "bot_challenge_blocked" if _is_bot_wall_html(html) else "extraction_failed"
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

            offer.domain = domain
            offer.title = raw.title or offer.title or domain
            offer.condition = "deposit" if raw.is_deposit else (raw.condition or "new")
            offer.unit_price = localized["unit_price"]
            offer.original_price = raw.original_price
            offer.currency = raw.currency
            offer.converted_unit_price = localized["converted_unit_price"]
            offer.shipping_cost = localized["shipping_cost"]
            offer.converted_shipping_cost = localized["converted_shipping_cost"]
            offer.free_shipping_threshold = raw.free_shipping_threshold
            offer.estimated_vat = localized["estimated_vat"]
            offer.estimated_duty = localized["estimated_duty"]
            offer.ships_from_country = localized["origin_country"]
            offer.courier = raw.courier or (store_rule.default_courier if store_rule else offer.courier)
            offer.delivery_days = raw.delivery_days if raw.delivery_days is not None else offer.delivery_days
            offer.payment_methods = raw.payment_methods or offer.payment_methods
            offer.in_stock = raw.in_stock
            offer.on_sale = raw.on_sale or (raw.original_price is not None and raw.original_price > localized["unit_price"])
            offer.extraction_method = raw.extraction_method
            offer.last_error = None
            offer.last_checked_at = now
            offer.updated_at = now

            if raw.store_notes or raw.payment_methods:
                self._merge_store_knowledge(session, domain, raw)

            session.add(offer)
            session.commit()
            session.refresh(offer)
            return offer
        except Exception as exc:
            logger.warning("Scraping failed for %s: %s", offer.url, exc)
            offer.last_error = str(exc)[:450]
            offer.last_checked_at = now
            offer.updated_at = now
            session.add(offer)
            session.commit()
            return offer

    def _merge_store_knowledge(self, session: Session, domain: str, raw: RawOfferData) -> None:
        rule = session.get(StoreKnowledge, domain)
        if rule is None:
            rule = StoreKnowledge(domain=domain)
        if raw.payment_methods:
            merged = sorted({m.lower() for m in (rule.payment_methods or [])} | {m.lower() for m in raw.payment_methods})
            rule.payment_methods = merged
        if raw.vat_included is not None and not rule.notes:
            rule.vat_included = raw.vat_included
        if raw.store_notes and raw.store_notes not in rule.notes:
            rule.notes = (f"{rule.notes}; {raw.store_notes}".strip("; "))[:2000]
        rule.updated_at = utcnow()
        session.add(rule)
        session.commit()
