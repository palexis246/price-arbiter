from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable

import httpx

from config import Settings
from models import (
    ZERO,
    AlertEvaluation,
    AlertLog,
    OptimizationCandidate,
    PriceSnapshot,
    ensure_utc,
    quantize_money,
    utcnow,
)

logger = logging.getLogger(__name__)
HUNDRED = Decimal("100")


@dataclass(frozen=True)
class PriceStats:
    avg_30d: Decimal | None
    historical_low: Decimal | None
    sample_count_30d: int
    total_samples: int
    lowest_30d: Decimal | None = None
    median_30d: Decimal | None = None
    history_span_days: Decimal = ZERO
    omnibus_30d_verified: bool = False


def _median_decimal(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return quantize_money(ordered[mid])
    return quantize_money((ordered[mid - 1] + ordered[mid]) / Decimal("2"))


def compute_price_stats(
    snapshots: Iterable[PriceSnapshot],
    *,
    window_days: int = 30,
    now: datetime | None = None,
) -> PriceStats:
    ref_time = ensure_utc(now or utcnow())
    cutoff = ref_time - timedelta(days=window_days)

    all_prices: list[Decimal] = []
    window_prices: list[Decimal] = []
    earliest: datetime | None = None

    for snap in snapshots:
        unit_equiv = snap.effective_unit_cost if snap.effective_unit_cost > ZERO else snap.total_cost
        if unit_equiv <= ZERO:
            continue
        all_prices.append(unit_equiv)
        ts = ensure_utc(snap.recorded_at)
        if earliest is None or ts < earliest:
            earliest = ts
        if ts >= cutoff:
            window_prices.append(unit_equiv)

    avg_30d: Decimal | None = None
    if window_prices:
        avg_30d = quantize_money(sum(window_prices, ZERO) / Decimal(len(window_prices)))

    historical_low = quantize_money(min(all_prices)) if all_prices else None
    lowest_30d = quantize_money(min(window_prices)) if window_prices else None
    median_30d = _median_decimal(window_prices)
    span_days = (
        quantize_money(Decimal(str((ref_time - earliest).total_seconds())) / Decimal("86400"))
        if earliest is not None
        else ZERO
    )
    # EU Omnibus "30-day prior price" label is only honest once >= 30 days of history were observed.
    omnibus_ok = bool(earliest is not None and (ref_time - earliest) >= timedelta(days=30))

    return PriceStats(
        avg_30d=avg_30d,
        historical_low=historical_low,
        sample_count_30d=len(window_prices),
        total_samples=len(all_prices),
        lowest_30d=lowest_30d,
        median_30d=median_30d,
        history_span_days=span_days,
        omnibus_30d_verified=omnibus_ok,
    )


def _cooldown_blocks(
    last_alert: AlertLog | None,
    current_price: Decimal,
    settings: Settings,
    ref_time: datetime,
) -> bool:
    if last_alert is None:
        return False
    cooldown_delta = timedelta(hours=settings.alert_cooldown_hours)
    within_cooldown = (ref_time - ensure_utc(last_alert.created_at)) < cooldown_delta
    meaningfully_lower = current_price <= (last_alert.triggered_price - settings.min_price_drop_eur)
    return bool(within_cooldown and not meaningfully_lower)


def evaluate_alert(
    candidate: OptimizationCandidate,
    snapshots: Iterable[PriceSnapshot],
    settings: Settings,
    *,
    last_alert: AlertLog | None = None,
    now: datetime | None = None,
    target_price: Decimal | None = None,
) -> AlertEvaluation:
    """Compare a candidate price strictly against real observed history (same offer/basis).

    Store-advertised MSRP or 'original_price' fields are deliberately ignored
    so inflated anchor prices cannot trigger fake discount alerts.
    """
    ref_time = ensure_utc(now or utcnow())
    current_price = quantize_money(candidate.effective_unit_cost)
    stats = compute_price_stats(snapshots, window_days=30, now=ref_time)
    clean_target = quantize_money(target_price) if target_price is not None and target_price > ZERO else None

    if clean_target is not None and current_price <= clean_target:
        savings = (
            quantize_money(stats.avg_30d - current_price)
            if stats.avg_30d is not None and stats.avg_30d > current_price
            else quantize_money(clean_target - current_price)
        )
        disc_pct = (
            quantize_money((savings / stats.avg_30d) * HUNDRED)
            if stats.avg_30d is not None and stats.avg_30d > ZERO
            else ZERO
        )
        is_low = stats.historical_low is not None and current_price < stats.historical_low
        cooled = _cooldown_blocks(last_alert, current_price, settings, ref_time)
        return AlertEvaluation(
            should_alert=not cooled,
            reason="cooldown_active" if cooled else "target_price_reached",
            triggered_price=current_price,
            baseline_avg_30d=stats.avg_30d,
            historical_low=stats.historical_low,
            discount_percent=max(ZERO, disc_pct),
            savings_amount=max(ZERO, savings),
            is_historical_low=is_low,
            target_price=clean_target,
            shipping_known=candidate.shipping_known,
            domain=candidate.domain,
            offer_url=candidate.url,
            currency=candidate.currency,
        )

    if stats.avg_30d is None or stats.avg_30d <= ZERO:
        return AlertEvaluation(
            should_alert=False,
            reason="insufficient_history",
            triggered_price=current_price,
            baseline_avg_30d=stats.avg_30d,
            historical_low=stats.historical_low,
            discount_percent=ZERO,
            savings_amount=ZERO,
            is_historical_low=False,
            shipping_known=candidate.shipping_known,
            domain=candidate.domain,
            offer_url=candidate.url,
            currency=candidate.currency,
        )

    savings = quantize_money(stats.avg_30d - current_price)
    discount_pct = quantize_money((savings / stats.avg_30d) * HUNDRED)
    is_low = stats.historical_low is not None and current_price < stats.historical_low

    meets_pct = discount_pct >= settings.min_discount_percent
    meets_abs = savings >= settings.min_price_drop_eur

    if not (meets_pct and meets_abs):
        reason = "fake_discount_blocked" if candidate.on_sale else "below_alert_threshold"
        return AlertEvaluation(
            should_alert=False,
            reason=reason,
            triggered_price=current_price,
            baseline_avg_30d=stats.avg_30d,
            historical_low=stats.historical_low,
            discount_percent=max(ZERO, discount_pct),
            savings_amount=max(ZERO, savings),
            is_historical_low=is_low,
            shipping_known=candidate.shipping_known,
            domain=candidate.domain,
            offer_url=candidate.url,
            currency=candidate.currency,
        )

    if _cooldown_blocks(last_alert, current_price, settings, ref_time):
        return AlertEvaluation(
            should_alert=False,
            reason="cooldown_active",
            triggered_price=current_price,
            baseline_avg_30d=stats.avg_30d,
            historical_low=stats.historical_low,
            discount_percent=discount_pct,
            savings_amount=savings,
            is_historical_low=is_low,
            shipping_known=candidate.shipping_known,
            domain=candidate.domain,
            offer_url=candidate.url,
            currency=candidate.currency,
        )

    reason = "historical_low_drop" if is_low else "verified_30d_drop"
    return AlertEvaluation(
        should_alert=True,
        reason=reason,
        triggered_price=current_price,
        baseline_avg_30d=stats.avg_30d,
        historical_low=stats.historical_low,
        discount_percent=discount_pct,
        savings_amount=savings,
        is_historical_low=is_low,
        shipping_known=candidate.shipping_known,
        domain=candidate.domain,
        offer_url=candidate.url,
        currency=candidate.currency,
    )


async def send_telegram_alert(
    evaluation: AlertEvaluation,
    product_name: str,
    settings: Settings,
    *,
    applied_coupons: list[str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Send an optional Telegram alert when both token and chat ID are configured."""
    if not settings.telegram_enabled or not evaluation.should_alert:
        return False

    safe_name = html.escape(product_name)
    safe_domain = html.escape(evaluation.domain)
    safe_url = html.escape(evaluation.offer_url, quote=True)
    if evaluation.reason == "target_price_reached":
        badge = "Target Price Reached"
    elif evaluation.is_historical_low:
        badge = "Historical Low"
    else:
        badge = "Verified Price Drop"
    coupons_line = ""
    if applied_coupons:
        coupons_line = f"\nCoupons: <code>{html.escape(', '.join(applied_coupons))}</code>"
    ship_label = "Landed cost" if evaluation.shipping_known else "Price (shipping not included)"
    avg_line = ""
    if evaluation.baseline_avg_30d is not None:
        avg_line = (
            f"\n30d avg: {evaluation.baseline_avg_30d} {evaluation.currency} "
            f"(-{evaluation.discount_percent}% / -{evaluation.savings_amount} {evaluation.currency})"
        )

    message = (
        f"<b>{badge}</b>\n"
        f"Product: {safe_name}\n"
        f"Store: {safe_domain}\n"
        f"{ship_label}: <b>{evaluation.triggered_price} {evaluation.currency}</b>"
        f"{avg_line}"
        f"{coupons_line}\n"
        f'<a href="{safe_url}">Open offer</a>'
    )
    if evaluation.target_price is not None:
        message += f"\nTarget: {evaluation.target_price} {evaluation.currency}"

    return await _post_telegram(message, settings, disable_preview=False, client=client)


async def _post_telegram(
    text: str,
    settings: Settings,
    *,
    disable_preview: bool,
    client: httpx.AsyncClient | None = None,
) -> bool:
    api_url = f"https://api.telegram.org/bot{settings.telegram_bot_token.strip()}/sendMessage"
    payload: dict[str, object] = {
        "chat_id": settings.telegram_chat_id.strip(),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    }
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await http.post(api_url, json=payload)
        if resp.status_code == 429:
            retry_after = 1.0
            try:
                data = resp.json()
                retry_after = float((data.get("parameters") or {}).get("retry_after") or 1.0)
            except Exception:
                retry_after = 1.0
            await asyncio.sleep(min(max(0.0, retry_after), 60.0))
            resp = await http.post(api_url, json=payload)
        resp.raise_for_status()
        return True
    except httpx.HTTPStatusError as exc:
        logger.warning("Telegram delivery failed with HTTP status %s", exc.response.status_code)
        return False
    except Exception as exc:
        # Never log exception text containing the bot-token URL.
        logger.warning("Telegram delivery failed (%s)", type(exc).__name__)
        return False
    finally:
        if owns_client:
            await http.aclose()


async def send_consolidated_alert_telegram(
    entries: list[tuple[AlertEvaluation, list[str]]],
    product_name: str,
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Send at most one compact Telegram message for all offers triggered in a refresh cycle."""
    if not settings.telegram_enabled or not entries:
        return False
    chosen = entries[:5]
    any_target = any(ev.reason == "target_price_reached" for ev, _ in chosen)
    any_low = any(ev.is_historical_low for ev, _ in chosen)
    badge = "Target Price Reached" if any_target else ("Historical Low Deal" if any_low else "Verified Price Drop")
    lines = [f"<b>{badge}</b>", f"Product: {html.escape(product_name[:160])}"]
    for ev, codes in chosen:
        basis = "landed" if ev.shipping_known else "excl. ship"
        safe_dom = html.escape(ev.domain)
        safe_u = html.escape(ev.offer_url, quote=True)
        line = f'- {ev.triggered_price} {ev.currency} ({basis}) on <a href="{safe_u}">{safe_dom}</a>'
        if ev.reason == "target_price_reached" and ev.target_price is not None:
            line += f" (target {ev.target_price})"
        elif ev.discount_percent > ZERO:
            line += f" (-{ev.discount_percent}% vs its 30d avg)"
        if codes:
            line += f" [coupon {html.escape(', '.join(codes[:2]))}]"
        lines.append(line)
    lines.append("Open store page to confirm live checkout price and shipping.")
    return await _post_telegram("\n".join(lines), settings, disable_preview=True, client=client)


async def send_discovery_summary_telegram(
    *,
    product_id: int,
    product_name: str,
    identifier: str | None,
    postal_code: str,
    country_code: str,
    target_qty: int,
    priced_count: int,
    total_offers: int,
    best_offer: OptimizationCandidate | None,
    blocked_urls: list[str],
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Send a one-shot Telegram summary when initial product discovery completes."""
    if not settings.telegram_enabled:
        return False

    lines = [
        f"<b>Discovery Complete (#{product_id})</b>",
        f"Product: {html.escape(product_name)}",
    ]
    meta = f"Dest: {html.escape(postal_code)}/{html.escape(country_code)} | Qty: {target_qty}"
    if identifier:
        meta += f" | ID: <code>{html.escape(identifier)}</code>"
    lines.append(meta)
    lines.append(f"Offers priced: {priced_count}/{total_offers}")

    if best_offer is not None:
        ship_txt = (
            f"ship {best_offer.shipping_cost}"
            if best_offer.shipping_known
            else "ship TBD"
        )
        safe_url = html.escape(best_offer.url, quote=True)
        lang_txt = f", lang {html.escape(best_offer.detected_language)}" if best_offer.detected_language else ""
        lines.append(
            f"Best: <b>{best_offer.total_cost} {html.escape(best_offer.currency)}</b> "
            f'on <a href="{safe_url}">{html.escape(best_offer.domain)}</a> '
            f"({ship_txt}{lang_txt}; {html.escape(best_offer.confidence_label)})"
        )
        if best_offer.is_cross_customs_ship_unknown:
            lines.append("Note: non-EU offer; international shipping and carrier clearance fee are not included yet.")
        if best_offer.is_stale:
            lines.append("Note: price snapshot is older than 24h.")
        if "price_outlier_check_variant" in best_offer.notes:
            lines.append("Warning: price outlier, verify single-unit variant.")
    else:
        lines.append("Best: no eligible offers yet.")

    if blocked_urls:
        lines.append(f"\nManual check needed ({len(blocked_urls)} blocked):")
        for url in blocked_urls[:6]:
            safe_u = html.escape(url, quote=True)
            lines.append(f'- <a href="{safe_u}">{html.escape(url)}</a>')

    return await _post_telegram("\n".join(lines), settings, disable_preview=True, client=client)
