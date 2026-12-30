from __future__ import annotations

import hashlib
import math
import statistics
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable

from models import ZERO, PriceSnapshot, ensure_utc, quantize_money, utcnow

HUNDRED = Decimal("100")
DEFAULT_CHANGE_RATE_DAY = 0.18  # Empirical online buy-box daily change-rate prior.


def compute_discount_honesty(
    unit_price_raw: Decimal,
    original_price_raw: Decimal | None,
    net_item_unit_now: Decimal,
    prior_min_item: Decimal | None,
    history_span_days: Decimal,
) -> dict[str, Any]:
    """Compare merchant-advertised discount against observed prior low (EU Omnibus style check).

    `unit_price_raw` and `original_price_raw` are in the same merchant currency, so ratios are currency-safe.
    """
    adv_pct = ZERO
    if original_price_raw is not None and original_price_raw > ZERO and original_price_raw > unit_price_raw:
        adv_pct = quantize_money(((original_price_raw - unit_price_raw) / original_price_raw) * HUNDRED)

    real_pct = ZERO
    if prior_min_item is not None and prior_min_item > ZERO and net_item_unit_now < prior_min_item:
        real_pct = quantize_money(((prior_min_item - net_item_unit_now) / prior_min_item) * HUNDRED)

    span_int = int(max(ZERO, history_span_days))
    reference_label = (
        "30d observed minimum"
        if history_span_days >= Decimal("30")
        else f"observed minimum over {max(span_int, 0)}d of tracking"
    )

    if adv_pct >= Decimal("10") and prior_min_item is not None and real_pct < Decimal("2"):
        return {
            "status": "inflated_anchor",
            "advertised_discount_pct": format(adv_pct, "f"),
            "real_discount_pct": format(real_pct, "f"),
            "prior_min": format(prior_min_item, "f") if prior_min_item is not None else None,
            "reference_label": reference_label,
            "label": f"List-price trick: claimed -{adv_pct}% is not a drop vs observed low",
        }

    if real_pct >= Decimal("5") and prior_min_item is not None:
        return {
            "status": "verified_drop",
            "advertised_discount_pct": format(adv_pct, "f"),
            "real_discount_pct": format(real_pct, "f"),
            "prior_min": format(prior_min_item, "f"),
            "reference_label": reference_label,
            "label": f"Real drop: -{real_pct}% below {reference_label}",
        }

    if prior_min_item is not None and history_span_days < Decimal("30"):
        return {
            "status": "partial_history",
            "advertised_discount_pct": format(adv_pct, "f"),
            "real_discount_pct": format(real_pct, "f"),
            "prior_min": format(prior_min_item, "f"),
            "reference_label": reference_label,
            "label": reference_label,
        }

    return {
        "status": "unverified_or_flat",
        "advertised_discount_pct": format(adv_pct, "f"),
        "real_discount_pct": format(real_pct, "f"),
        "prior_min": format(prior_min_item, "f") if prior_min_item is not None else None,
        "reference_label": reference_label,
        "label": "No real discount vs prior observed low" if adv_pct > ZERO else "",
    }


def _hash_unit(seed: str) -> float:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    val = int.from_bytes(digest[:8], "big") / float(2**64 - 1)
    return max(0.0, min(1.0, val))


def compute_change_rate_per_day(
    change_times: Iterable[datetime],
    *,
    exposure_days: float,
    now: datetime,
) -> float:
    """Gamma-Poisson posterior mean of price-change events per day (14-day decay half-life)."""
    ref = ensure_utc(now)
    decay_lambda = math.log(2.0) / 14.0
    weighted_changes = 0.0
    for t in change_times:
        ts = ensure_utc(t)
        age_days = max(0.0, (ref - ts).total_seconds() / 86400.0)
        if age_days > 60.0:
            continue
        weighted_changes += math.exp(-decay_lambda * age_days)

    eff_days = max(0.5, min(exposure_days, 30.0))
    # Exponential decay on exposure approximated with effective decayed exposure factor.
    decayed_exposure = eff_days * 0.85
    # Prior: a0 = 0.9 changes over b0 = 5 exposure days (mean prior 0.18 changes/day).
    a0, b0 = 0.9, 5.0
    rate = (weighted_changes + a0) / (decayed_exposure + b0)
    return min(max(rate, 0.005), 8.0)


def hawkes_drop_excitation(
    drop_times: Iterable[datetime],
    *,
    now: datetime,
    tau_hours: float = 6.0,
    branching_ratio: float = 0.30,
) -> float:
    """Non-homogeneous Hawkes self-excitation intensity (events/hour) over a baseline prior."""
    ref = ensure_utc(now)
    alpha = branching_ratio / max(tau_hours, 0.1)  # alpha * tau = branching ratio < 1
    excitation = 0.0
    for t in drop_times:
        ts = ensure_utc(t)
        dt_h = (ref - ts).total_seconds() / 3600.0
        if dt_h < 0 or dt_h > 5 * tau_hours:
            continue
        excitation += alpha * math.exp(-dt_h / tau_hours)
    return excitation


def compute_adaptive_interval_minutes(
    *,
    base_interval_minutes: int,
    min_interval_minutes: int,
    max_interval_minutes: int,
    points: Iterable[tuple[datetime, Decimal]],
    target_price: Decimal | None = None,
    current_price: Decimal | None = None,
    user_fixed_interval: int | None = None,
    now: datetime | None = None,
    jitter_seed: str = "",
) -> tuple[int, str]:
    """Compute next per-product check interval using pure stdlib statistical signals.

    Money thresholds compare in pure Decimal; probabilities/rates/jitter are dimensionless floats.
    """
    ref = ensure_utc(now or utcnow())
    min_m = max(15, int(min_interval_minutes))
    max_m = max(min_m, int(max_interval_minutes))
    base_m = min(max_m, max(min_m, int(base_interval_minutes)))

    if user_fixed_interval is not None and int(user_fixed_interval) > 0:
        return min(10_080, max(15, int(user_fixed_interval))), "user_fixed"

    series = sorted(
        ((ensure_utc(ts), p) for ts, p in points if p is not None and p > ZERO and ensure_utc(ts) <= ref),
        key=lambda x: x[0],
    )
    cutoff_30 = ref - timedelta(days=30)
    recent_series = [(ts, p) for ts, p in series if ts >= cutoff_30]

    # Derive observed price-change events (>1% step on consecutive observations).
    change_times: list[datetime] = []
    drop_events: list[datetime] = []
    for idx in range(1, len(series)):
        prev_ts, prev_p = series[idx - 1]
        ts, cur_p = series[idx]
        if prev_p <= ZERO:
            continue
        ratio = abs(cur_p - prev_p) / prev_p
        if ratio >= Decimal("0.01"):
            change_times.append(ts)
            if cur_p < prev_p:
                drop_events.append(ts)

    exposure_days = 5.0
    if len(recent_series) >= 2:
        exposure_days = max(0.5, (recent_series[-1][0] - recent_series[0][0]).total_seconds() / 86400.0)

    lam_day = compute_change_rate_per_day(change_times, exposure_days=exposure_days, now=ref)
    # Interval solving P(at least one change before next check) = 0.10 -> -24*ln(0.9)/lambda hours.
    q_target = 0.10
    adapt_h = -24.0 * math.log(1.0 - q_target) / lam_day
    interval_m = min(float(max_m), max(float(min_m), adapt_h * 60.0 * 0.75))

    reason = "adaptive_rate"

    # Blend with configured base when history is very young (fewer than 4 points).
    if len(series) < 4:
        interval_m = float(base_m)
        reason = "baseline_young_history"

    # Volatility modulation (CV on observed price levels is a dimensionless statistic).
    if len(recent_series) >= 5:
        vals = [float(p) for _ts, p in recent_series]
        mean_v = statistics.mean(vals)
        if mean_v > 0:
            cv = statistics.pstdev(vals) / mean_v
            if cv < 0.01:
                interval_m *= 1.35
                reason = "stable_low_volatility"
            elif cv > 0.08:
                interval_m *= 0.70
                reason = "high_volatility"

    # Hawkes burst shortening during active repricing cascades (only shortens, never delays).
    exc = hawkes_drop_excitation(drop_events, now=ref)
    baseline_h = max(lam_day / 24.0, 1e-4)
    exc_ratio = (baseline_h + exc) / baseline_h
    if exc_ratio >= 2.0 and drop_events and (ref - max(drop_events)).total_seconds() <= 12 * 3600:
        interval_m *= 0.6
        reason = "burst_activity_hawkes"

    # Flash-deal lifetime cap: right after a >=8% drop, deals revert quickly -> verify more often.
    if drop_events:
        cutoff_recent = ref - timedelta(hours=6)
        for idx in range(1, len(series)):
            _pts, prev_p = series[idx - 1]
            ts, cur_p = series[idx]
            if ts >= cutoff_recent and prev_p > ZERO and (prev_p - cur_p) / prev_p >= Decimal("0.08"):
                interval_m = min(interval_m, 120.0)
                reason = "recent_drop_lifetime_cap"
                break

    hard_cap_m = 120 if reason == "recent_drop_lifetime_cap" else None

    # Target-price proximity in pure Decimal arithmetic.
    if target_price is not None and target_price > ZERO and current_price is not None and current_price > ZERO:
        distance_ratio = current_price / target_price
        if distance_ratio <= Decimal("1.05"):
            near_cap = min(base_m, max(min_m, 60))
            interval_m = min(interval_m, float(near_cap))
            hard_cap_m = min(hard_cap_m, near_cap) if hard_cap_m is not None else near_cap
            reason = "near_target_price"
        elif distance_ratio <= Decimal("1.15"):
            interval_m *= 0.75
            if reason == "adaptive_rate":
                reason = "close_to_target_price"
        elif distance_ratio > Decimal("1.60") and lam_day < 0.3:
            interval_m *= 1.4
            if reason == "adaptive_rate":
                reason = "far_above_target_stable"

    # Deterministic jitter (+/-10%) prevents synchronized multi-product thundering herds.
    jitter = 0.90 + 0.20 * _hash_unit(f"{jitter_seed}:{int(ref.timestamp()) // 900}")
    final_m = int(round(interval_m * jitter))
    final_m = min(max_m, max(min_m, final_m))
    if hard_cap_m is not None:
        final_m = min(final_m, max(min_m, int(hard_cap_m)))
    return final_m, reason


def extract_item_points(snapshots: Iterable[PriceSnapshot]) -> list[tuple[datetime, Decimal]]:
    return [(ensure_utc(s.recorded_at), s.effective_unit_cost) for s in snapshots if s.effective_unit_cost > ZERO]


def compute_buy_advice(
    current_price: Decimal | None,
    points: Iterable[tuple[datetime, Decimal]],
    *,
    target_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Honest buy/wait guidance from observed price distribution (no invented probabilities)."""
    ref = ensure_utc(now or utcnow())
    cutoff_90 = ref - timedelta(days=90)
    vals_90 = sorted(p for ts, p in points if ensure_utc(ts) >= cutoff_90 and p > ZERO)
    cutoff_30 = ref - timedelta(days=30)
    vals_30 = sorted(p for ts, p in points if ensure_utc(ts) >= cutoff_30 and p > ZERO)

    if current_price is None or current_price <= ZERO:
        return {
            "label": "No verified price",
            "tone": "muted",
            "code": "no_price",
            "detail": "Add or refresh an offer to see a price assessment.",
            "percentile": None,
        }

    lowest_30 = quantize_money(min(vals_30)) if vals_30 else None
    median_30 = None
    if vals_30:
        n = len(vals_30)
        mid = n // 2
        median_30 = quantize_money(vals_30[mid] if n % 2 else (vals_30[mid - 1] + vals_30[mid]) / Decimal("2"))

    if len(vals_90) < 4:
        if target_price is not None and current_price <= target_price:
            return {
                "label": "Below your target",
                "tone": "good",
                "code": "below_target_short_history",
                "detail": f"Matches your target of {target_price} (short price history so far).",
                "percentile": None,
                "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
            }
        return {
            "label": "Building price history",
            "tone": "muted",
            "code": "insufficient_history",
            "detail": f"{len(vals_90)} price observations recorded so far.",
            "percentile": None,
            "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
        }

    below_or_equal = sum(1 for v in vals_90 if v <= current_price)
    percentile = int((Decimal(below_or_equal) * HUNDRED) / Decimal(len(vals_90)))
    min_90 = min(vals_90)
    max_90 = max(vals_90)

    if target_price is not None and current_price <= target_price:
        return {
            "label": "At or below target",
            "tone": "good",
            "code": "below_target",
            "detail": f"Meets your target price. Currently at the {percentile}th percentile of 90d observations.",
            "percentile": percentile,
            "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
        }

    if percentile <= 15 or current_price <= min_90 * Decimal("1.02"):
        detail_txt = (
            "Lower than every previously recorded price in the last 90 days."
            if percentile == 0
            else f"Lower than about {100 - percentile}% of recorded prices in the last 90 days."
        )
        return {
            "label": "Near observed low",
            "tone": "good",
            "code": "near_low",
            "detail": detail_txt,
            "percentile": percentile,
            "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
        }

    if percentile <= 50:
        return {
            "label": "Below typical price",
            "tone": "good",
            "code": "below_typical",
            "detail": f"Sits at the {percentile}th percentile of observed 90d prices.",
            "percentile": percentile,
            "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
        }

    if percentile >= 80 and max_90 > ZERO and current_price >= max_90 * Decimal("0.98"):
        return {
            "label": "Near recent high",
            "tone": "warn",
            "code": "near_high",
            "detail": "Close to the highest prices observed in the last 90 days.",
            "percentile": percentile,
            "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
        }

    return {
        "label": "Typical price range",
        "tone": "neutral",
        "code": "typical_range",
        "detail": f"At the {percentile}th percentile of observed 90d prices.",
        "percentile": percentile,
        "lowest_30d": format(lowest_30, "f") if lowest_30 is not None else None,
    }
