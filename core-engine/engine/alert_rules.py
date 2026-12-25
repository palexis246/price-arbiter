from __future__ import annotations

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

    for snap in snapshots:
        unit_equiv = snap.effective_unit_cost if snap.effective_unit_cost > ZERO else snap.total_cost
        if unit_equiv <= ZERO:
            continue
        all_prices.append(unit_equiv)
        if ensure_utc(snap.recorded_at) >= cutoff:
            window_prices.append(unit_equiv)

    avg_30d: Decimal | None = None
    if window_prices:
        avg_30d = quantize_money(sum(window_prices, ZERO) / Decimal(len(window_prices)))

    historical_low = quantize_money(min(all_prices)) if all_prices else None

    return PriceStats(
        avg_30d=avg_30d,
        historical_low=historical_low,
        sample_count_30d=len(window_prices),
        total_samples=len(all_prices),
    )


def evaluate_alert(
    candidate: OptimizationCandidate,
    snapshots: Iterable[PriceSnapshot],
    settings: Settings,
    *,
    last_alert: AlertLog | None = None,
    now: datetime | None = None,
) -> AlertEvaluation:
    """Compare a candidate price strictly against real observed history.

    Store-advertised MSRP or 'original_price' fields are deliberately ignored
    so inflated anchor prices cannot trigger fake discount alerts.
    """
    ref_time = ensure_utc(now or utcnow())
    current_price = quantize_money(candidate.effective_unit_cost)
    stats = compute_price_stats(snapshots, window_days=30, now=ref_time)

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
            domain=candidate.domain,
            offer_url=candidate.url,
            currency=candidate.currency,
        )

    if last_alert is not None:
        cooldown_delta = timedelta(hours=settings.alert_cooldown_hours)
        within_cooldown = (ref_time - ensure_utc(last_alert.created_at)) < cooldown_delta
        meaningfully_lower = current_price <= (last_alert.triggered_price - settings.min_price_drop_eur)
        if within_cooldown and not meaningfully_lower:
            return AlertEvaluation(
                should_alert=False,
                reason="cooldown_active",
                triggered_price=current_price,
                baseline_avg_30d=stats.avg_30d,
                historical_low=stats.historical_low,
                discount_percent=discount_pct,
                savings_amount=savings,
                is_historical_low=is_low,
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
    badge = "Historical Low" if evaluation.is_historical_low else "Verified Price Drop"
    coupons_line = ""
    if applied_coupons:
        coupons_line = f"\nCoupons: <code>{html.escape(', '.join(applied_coupons))}</code>"

    message = (
        f"<b>{badge}</b>\n"
        f"Product: {safe_name}\n"
        f"Store: {safe_domain}\n"
        f"Net price: <b>{evaluation.triggered_price} {evaluation.currency}</b>\n"
        f"30d avg: {evaluation.baseline_avg_30d} {evaluation.currency} "
        f"(-{evaluation.discount_percent}% / -{evaluation.savings_amount} {evaluation.currency})"
        f"{coupons_line}\n"
        f'<a href="{safe_url}">Open offer</a>'
    )

    api_url = f"https://api.telegram.org/bot{settings.telegram_bot_token.strip()}/sendMessage"
    payload = {
        "chat_id": settings.telegram_chat_id.strip(),
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await http.post(api_url, json=payload)
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("Telegram alert delivery failed: %s", exc)
        return False
    finally:
        if owns_client:
            await http.aclose()
