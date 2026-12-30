from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from itertools import permutations
from statistics import median
from typing import Iterable

from discovery.normalizer import validate_numeric_gtin
from engine.currency import (
    FALLBACK_RATES_FROM_EUR,
    convert_amount,
    estimate_import_charges,
    is_eu_area,
    normalize_country,
)
from engine.url_utils import is_non_product_url
from models import (
    ZERO,
    Coupon,
    Offer,
    OptimizationCandidate,
    OptimizationResult,
    StoreKnowledge,
    UserPreferences,
    ensure_utc,
    quantize_money,
    utcnow,
)
from scrapers.store_templates import detect_offer_language, detect_variant_mismatch

MAX_COMBO_SIZE = 3
MAX_STACKABLE_POOL = 6
HUNDRED = Decimal("100")
STALE_OFFER_HOURS = 24


def _compute_confidence(offer: Offer) -> tuple[str, str]:
    method = (offer.extraction_method or "").strip().lower()
    if method == "manual_entry":
        return (
            ("verified_manual", "Manual (verified)")
            if offer.shipping_known
            else ("manual_ship_tbd", "Manual (ship TBD)")
        )
    if method == "json_ld":
        return (
            ("high", "JSON-LD + ship known")
            if offer.shipping_known
            else ("medium", "JSON-LD (ship TBD)")
        )
    if method == "meta_template":
        return (
            ("medium", "Meta + ship known")
            if offer.shipping_known
            else ("medium", "Meta (ship TBD)")
        )
    if method == "llm_fallback":
        return ("low", "LLM fallback (verify)")
    return ("unverified", "Unverified")


def _normalize_domain(domain: str) -> str:
    d = domain.strip().lower()
    if d.startswith("www."):
        d = d[4:]
    return d


def _domain_matches(offer_domain: str, target_domain: str) -> bool:
    o = _normalize_domain(offer_domain)
    t = _normalize_domain(target_domain)
    return bool(t) and (o == t or o.endswith(f".{t}"))


def _check_preferences(
    offer: Offer,
    store_rule: StoreKnowledge,
    prefs: UserPreferences,
    *,
    product_identifier: str | None = None,
    product_name: str = "",
) -> list[str]:
    reasons: list[str] = []

    if not offer.in_stock:
        reasons.append("out_of_stock")

    effective_unit = offer.converted_unit_price if offer.converted_unit_price > ZERO else offer.unit_price
    if effective_unit <= ZERO:
        reasons.append(offer.last_error or "price_unavailable")

    if offer.last_error in {"http_404", "http_410"}:
        reasons.append(offer.last_error)

    if offer.shipping_destination_supported is False:
        reasons.append("shipping_destination_not_supported")

    if offer.variant_flag:
        reasons.append(offer.variant_flag)

    id_gtin = validate_numeric_gtin(product_identifier)
    offer_gtin = validate_numeric_gtin(offer.gtin)
    if id_gtin and offer_gtin and id_gtin != offer_gtin and "variant_mismatch:gtin_mismatch" not in reasons:
        reasons.append("variant_mismatch:gtin_mismatch")

    # Re-evaluate non-manual offers live so improved rules clean legacy rows without DB rewrites.
    is_manual = (offer.extraction_method or "") == "manual_entry"
    if not is_manual:
        computed_flag = detect_variant_mismatch(
            product_name or "",
            offer.title or "",
            offer.url or "",
            product_identifier=product_identifier,
            offer_gtin=offer.gtin,
            offer_mpn=offer.mpn,
        )
        if computed_flag and computed_flag not in reasons:
            reasons.append(computed_flag)
        if is_non_product_url(offer.url or "") and "non_product_page" not in reasons:
            reasons.append("non_product_page")

    if prefs.preferred_languages:
        allowed = {l.strip().upper() for l in prefs.preferred_languages if str(l).strip()}
        detected = detect_offer_language(offer.title or "", offer.url or "")
        if allowed and detected:
            parts = set(detected.split("/"))
            if not (parts & allowed):
                reasons.append(f"language_disallowed:{detected}")

    for blocked in prefs.blocked_domains or []:
        if _domain_matches(offer.domain, blocked):
            reasons.append(f"blocked_domain:{_normalize_domain(blocked)}")
            break

    courier = (offer.courier or store_rule.default_courier or "").strip().lower()
    if courier:
        for blocked_courier in prefs.blocked_couriers or []:
            needle = blocked_courier.strip().lower()
            if needle and needle in courier:
                reasons.append(f"blocked_courier:{blocked_courier}")
                break

    delivery_days = offer.delivery_days if offer.delivery_days is not None else store_rule.typical_delivery_days
    if prefs.max_delivery_days is not None and delivery_days is not None and delivery_days > prefs.max_delivery_days:
        reasons.append(f"delivery_too_slow:{delivery_days}d>{prefs.max_delivery_days}d")

    condition = (offer.condition or "new").strip().lower()
    if condition == "deposit":
        reasons.append("partial_deposit_listing")
    if not prefs.allow_refurbished and condition in {"refurbished", "used", "open_box", "warehouse"}:
        reasons.append(f"condition_disallowed:{condition}")

    if prefs.require_paypal:
        methods = {m.strip().lower() for m in (offer.payment_methods or [])}
        methods.update(m.strip().lower() for m in (store_rule.payment_methods or []))
        if "paypal" not in methods:
            reasons.append("paypal_not_supported")

    return reasons


def _coupon_amount_in_target_currency(
    coupon: Coupon,
    target_currency: str,
    fx_rates: dict[str, Decimal] | None,
) -> Decimal:
    cur = coupon.currency.strip().upper()
    tgt = target_currency.strip().upper()
    if cur == tgt:
        return coupon.discount_value
    if fx_rates and f"{cur}->{tgt}" in fx_rates:
        return quantize_money(coupon.discount_value * fx_rates[f"{cur}->{tgt}"])
    return coupon.discount_value


def _coupon_min_order_in_target_currency(
    coupon: Coupon,
    target_currency: str,
    fx_rates: dict[str, Decimal] | None,
) -> Decimal:
    cur = coupon.currency.strip().upper()
    tgt = target_currency.strip().upper()
    if cur == tgt:
        return coupon.min_order_amount
    if fx_rates and f"{cur}->{tgt}" in fx_rates:
        return quantize_money(coupon.min_order_amount * fx_rates[f"{cur}->{tgt}"])
    return coupon.min_order_amount


def _coupon_cap_in_target_currency(
    coupon: Coupon,
    target_currency: str,
    fx_rates: dict[str, Decimal] | None,
) -> Decimal | None:
    if coupon.max_discount_amount is None:
        return None
    cur = coupon.currency.strip().upper()
    tgt = target_currency.strip().upper()
    if cur == tgt:
        return coupon.max_discount_amount
    if fx_rates and f"{cur}->{tgt}" in fx_rates:
        return quantize_money(coupon.max_discount_amount * fx_rates[f"{cur}->{tgt}"])
    return coupon.max_discount_amount


def _is_coupon_eligible(
    coupon: Coupon,
    offer: Offer,
    store_rule: StoreKnowledge,
    qty: int,
    goods_subtotal: Decimal,
    now: datetime,
    target_currency: str,
    fx_rates: dict[str, Decimal] | None,
) -> bool:
    if not _domain_matches(offer.domain, coupon.domain):
        return False
    if coupon.product_id is not None and coupon.product_id != offer.product_id:
        return False
    if coupon.expires_at is not None and ensure_utc(coupon.expires_at) < ensure_utc(now):
        return False
    # Never apply coupons before explicit user verification.
    if not coupon.verified:
        return False
    if qty < coupon.min_qty:
        return False

    min_order = _coupon_min_order_in_target_currency(coupon, target_currency, fx_rates)
    if goods_subtotal < min_order:
        return False

    if offer.on_sale:
        if coupon.stackable_with_sales is False:
            return False
        if coupon.stackable_with_sales is None and not store_rule.coupons_stackable_with_sales:
            return False

    return True


def _threshold_in_target(
    offer: Offer,
    target_currency: str,
    fx_rates: dict[str, Decimal] | None,
) -> Decimal | None:
    threshold = offer.free_shipping_threshold
    if threshold is None:
        return None
    t_cur = (offer.free_shipping_threshold_currency or offer.currency or target_currency).strip().upper()
    tgt = target_currency.strip().upper()
    if t_cur != tgt:
        rate = (fx_rates or {}).get(f"{t_cur}->{tgt}")
        if rate is not None and rate > ZERO:
            return quantize_money(threshold * rate)
    return quantize_money(threshold)


def _apply_coupon_sequence(
    combo: tuple[Coupon, ...],
    goods_subtotal: Decimal,
    base_shipping: Decimal,
    offer: Offer,
    store_rule: StoreKnowledge,
    target_currency: str,
    fx_rates: dict[str, Decimal] | None,
) -> tuple[Decimal, Decimal, bool, list[str]]:
    """Apply an ordered tuple of coupons deterministically using Decimal math."""
    goods_remaining = goods_subtotal
    shipping_remaining = base_shipping
    goods_discount = ZERO
    shipping_discount = ZERO
    free_shipping_coupon = False
    applied_codes: list[str] = []

    for coupon in combo:
        ctype = coupon.discount_type.strip().lower()
        if ctype == "free_shipping":
            if shipping_remaining > ZERO:
                shipping_discount += shipping_remaining
                shipping_remaining = ZERO
                free_shipping_coupon = True
                applied_codes.append(coupon.code)
            continue

        cap = _coupon_cap_in_target_currency(coupon, target_currency, fx_rates)

        if ctype == "fixed":
            raw_disc = _coupon_amount_in_target_currency(coupon, target_currency, fx_rates)
            if cap is not None:
                raw_disc = min(raw_disc, cap)
            disc_goods = min(raw_disc, goods_remaining)
            goods_remaining -= disc_goods
            goods_discount += disc_goods
            remainder = raw_disc - disc_goods
            if coupon.applies_to_shipping and remainder > ZERO and shipping_remaining > ZERO:
                disc_ship = min(remainder, shipping_remaining)
                shipping_remaining -= disc_ship
                shipping_discount += disc_ship
            if disc_goods > ZERO or (coupon.applies_to_shipping and remainder > ZERO):
                applied_codes.append(coupon.code)
        elif ctype == "percent":
            pct = max(ZERO, min(coupon.discount_value, HUNDRED))
            base = goods_remaining + shipping_remaining if coupon.applies_to_shipping else goods_remaining
            raw_disc = quantize_money(base * pct / HUNDRED)
            if cap is not None:
                raw_disc = min(raw_disc, cap)
            disc_goods = min(raw_disc, goods_remaining)
            goods_remaining -= disc_goods
            goods_discount += disc_goods
            remainder = raw_disc - disc_goods
            if coupon.applies_to_shipping and remainder > ZERO and shipping_remaining > ZERO:
                disc_ship = min(remainder, shipping_remaining)
                shipping_remaining -= disc_ship
                shipping_discount += disc_ship
            if raw_disc > ZERO:
                applied_codes.append(coupon.code)

    threshold = _threshold_in_target(offer, target_currency, fx_rates)
    free_shipping_applied = free_shipping_coupon
    if threshold is not None and not free_shipping_coupon:
        qualifying_amount = (
            goods_subtotal if store_rule.free_shipping_applies_pre_discount else goods_remaining
        )
        if qualifying_amount >= threshold:
            shipping_remaining = ZERO
            shipping_discount = base_shipping
            free_shipping_applied = True

    return quantize_money(goods_remaining), quantize_money(shipping_remaining), free_shipping_applied, applied_codes


def _to_eur(amount: Decimal, currency: str, fx_rates: dict[str, Decimal] | None) -> Decimal:
    cur = currency.strip().upper()
    if cur == "EUR":
        return quantize_money(amount)
    rate = (fx_rates or {}).get(f"{cur}->EUR")
    if rate is not None and rate > ZERO:
        return quantize_money(amount * rate)
    fallback = FALLBACK_RATES_FROM_EUR.get(cur, Decimal("1"))
    return quantize_money(amount / fallback) if fallback > ZERO else quantize_money(amount)


def _from_eur(amount: Decimal, currency: str, fx_rates: dict[str, Decimal] | None) -> Decimal:
    cur = currency.strip().upper()
    if cur == "EUR":
        return quantize_money(amount)
    rate = (fx_rates or {}).get(f"EUR->{cur}")
    if rate is not None and rate > ZERO:
        return quantize_money(amount * rate)
    return quantize_money(amount * FALLBACK_RATES_FROM_EUR.get(cur, Decimal("1")))


def _compute_combo_import(
    offer: Offer,
    store_rule: StoreKnowledge,
    goods_after: Decimal,
    ship_after: Decimal,
    target_currency: str,
    dest_country: str,
    fx_rates: dict[str, Decimal] | None,
) -> tuple[Decimal, Decimal, Decimal, str, bool]:
    """Recompute VAT/duty/UHF from actual discounted goods+shipping for this combo and qty.

    Fixed EUR 3 duty and EUR 2 UHF apply once per declaration line and never scale with coupons.
    """
    origin_cc = offer.ships_from_country or store_rule.ships_from_country
    vat_included = offer.vat_included if offer.vat_included is not None else (offer.estimated_vat <= ZERO)
    goods_eur = _to_eur(goods_after, target_currency, fx_rates)
    ship_eur = _to_eur(ship_after, target_currency, fx_rates)
    charges = estimate_import_charges(
        goods_value_eur=goods_eur,
        shipping_value_eur=ship_eur,
        origin_country=origin_cc,
        dest_country=dest_country,
        vat_included=vat_included,
        hs_lines=1,
    )
    est_vat = _from_eur(charges.estimated_vat, target_currency, fx_rates)
    est_duty = _from_eur(charges.estimated_duty, target_currency, fx_rates)
    est_uhf = _from_eur(charges.handling_fee, target_currency, fx_rates)
    return est_vat, est_duty, est_uhf, charges.customs_note, charges.customs_incomplete


def _generate_coupon_combos(eligible: list[Coupon], target_currency: str, fx_rates: dict[str, Decimal] | None) -> list[tuple[Coupon, ...]]:
    combos: list[tuple[Coupon, ...]] = [()]

    # Deduplicate by uppercase code keeping first occurrence
    seen_codes: set[str] = set()
    unique: list[Coupon] = []
    for c in eligible:
        code_key = c.code.strip().upper()
        if code_key not in seen_codes:
            seen_codes.add(code_key)
            unique.append(c)

    for c in unique:
        combos.append((c,))

    stackable = [c for c in unique if c.stackable]
    if len(stackable) >= 2:
        stackable.sort(
            key=lambda c: _coupon_amount_in_target_currency(c, target_currency, fx_rates)
            if c.discount_type != "free_shipping"
            else Decimal("999999"),
            reverse=True,
        )
        pool = stackable[:MAX_STACKABLE_POOL]
        max_r = min(MAX_COMBO_SIZE, len(pool))
        for r in range(2, max_r + 1):
            for perm in permutations(pool, r):
                combos.append(perm)

    return combos


def evaluate_offer_best_combo(
    offer: Offer,
    coupons: Iterable[Coupon],
    store_rule: StoreKnowledge,
    qty: int,
    target_currency: str,
    now: datetime,
    fx_rates: dict[str, Decimal] | None = None,
    dest_country: str = "",
    product_identifier: str | None = None,
) -> OptimizationCandidate:
    unit_price = quantize_money(
        offer.converted_unit_price if offer.converted_unit_price > ZERO else offer.unit_price
    )
    base_shipping = quantize_money(
        offer.converted_shipping_cost if offer.converted_shipping_cost > ZERO else offer.shipping_cost
    )
    goods_subtotal = quantize_money(unit_price * qty)

    eligible = [
        c
        for c in coupons
        if _is_coupon_eligible(c, offer, store_rule, qty, goods_subtotal, now, target_currency, fx_rates)
    ]
    combos = _generate_coupon_combos(eligible, target_currency, fx_rates)

    best_candidate: OptimizationCandidate | None = None

    for combo in combos:
        goods_after, ship_after, free_ship, applied_codes = _apply_coupon_sequence(
            combo, goods_subtotal, base_shipping, offer, store_rule, target_currency, fx_rates
        )
        est_vat, est_duty, est_uhf, customs_note, customs_incomplete = _compute_combo_import(
            offer, store_rule, goods_after, ship_after, target_currency, dest_country, fx_rates
        )
        total_cost = quantize_money(goods_after + ship_after + est_vat + est_duty + est_uhf)
        goods_discount = quantize_money(goods_subtotal - goods_after)
        ship_discount = quantize_money(base_shipping - ship_after)
        discount_total = quantize_money(goods_discount + ship_discount)
        effective_unit = quantize_money(total_cost / Decimal(qty))

        notes: list[str] = []
        if free_ship and base_shipping > ZERO:
            if any(c.discount_type.lower() == "free_shipping" for c in combo):
                notes.append("free_shipping_via_coupon")
            else:
                mode = "pre_discount" if store_rule.free_shipping_applies_pre_discount else "post_discount"
                notes.append(f"free_shipping_threshold_{mode}")
        if est_vat > ZERO or est_duty > ZERO or est_uhf > ZERO:
            notes.append("includes_estimated_import_taxes")
        if est_uhf > ZERO:
            notes.append("eu_handling_fee_included")
        if customs_incomplete:
            notes.append(customs_note)
        if offer.on_sale and not store_rule.coupons_stackable_with_sales:
            notes.append("coupons_blocked_on_sale_items")
        if not offer.shipping_known:
            notes.append("shipping_unknown")
        if offer.last_error:
            notes.append("last_refresh_failed_cached_price")
        if offer.is_aggregate_offer:
            notes.append("marketplace_aggregate_price_verify_seller")

        origin_cc = normalize_country(offer.ships_from_country or store_rule.ships_from_country)
        dest_cc = normalize_country(dest_country)
        is_cross_customs_ship_unknown = bool(
            not offer.shipping_known
            and origin_cc
            and dest_cc
            and origin_cc != dest_cc
            and not (is_eu_area(origin_cc) and is_eu_area(dest_cc))
        )
        if is_cross_customs_ship_unknown:
            notes.append("cross_border_shipping_and_carrier_fee_tbd")

        verified_dt = offer.price_last_verified_at or offer.last_checked_at
        is_stale = bool(
            verified_dt is not None
            and (
                offer.last_error is not None
                or (ensure_utc(now) - ensure_utc(verified_dt)) > timedelta(hours=STALE_OFFER_HOURS)
            )
        )
        if is_stale:
            notes.append("stale_offer_gt_24h")

        conf_tier, conf_label = _compute_confidence(offer)
        detected_lang = detect_offer_language(offer.title or "", offer.url or "")
        id_gtin = validate_numeric_gtin(product_identifier)
        gtin_verified = bool(id_gtin and validate_numeric_gtin(offer.gtin) == id_gtin)

        payment_methods = sorted(
            {m.strip() for m in (offer.payment_methods or [])} | {m.strip() for m in (store_rule.payment_methods or [])}
        )

        candidate = OptimizationCandidate(
            offer_id=offer.id,
            domain=_normalize_domain(offer.domain),
            url=offer.url,
            title=offer.title or offer.domain,
            seller=offer.seller,
            quantity=qty,
            unit_price=unit_price,
            raw_unit_price=quantize_money(offer.unit_price),
            raw_currency=offer.currency,
            ships_from_country=offer.ships_from_country or store_rule.ships_from_country,
            goods_subtotal=goods_subtotal,
            discount_total=discount_total,
            shipping_cost=ship_after,
            shipping_known=offer.shipping_known,
            estimated_vat=est_vat,
            estimated_duty=est_duty,
            estimated_handling_fee=est_uhf,
            customs_note=customs_note,
            total_cost_complete=bool(offer.shipping_known and not customs_incomplete),
            total_cost=total_cost,
            effective_unit_cost=effective_unit,
            net_item_unit_cost=quantize_money(goods_after / Decimal(qty)),
            goods_discount=goods_discount,
            gtin_verified=gtin_verified,
            cost_basis="landed" if offer.shipping_known else "excl_shipping",
            discovery_source=offer.discovery_source or "discovery",
            free_shipping_threshold=_threshold_in_target(offer, target_currency, fx_rates),
            currency=target_currency,
            applied_coupons=applied_codes,
            free_shipping_applied=free_ship,
            on_sale=offer.on_sale,
            courier=offer.courier or store_rule.default_courier,
            delivery_days=offer.delivery_days if offer.delivery_days is not None else store_rule.typical_delivery_days,
            payment_methods=payment_methods,
            condition=offer.condition,
            variant_flag=offer.variant_flag,
            detected_language=detected_lang,
            confidence_tier=conf_tier,
            confidence_label=conf_label,
            is_stale=is_stale,
            is_cross_customs_ship_unknown=is_cross_customs_ship_unknown,
            notes=notes,
        )

        if best_candidate is None:
            best_candidate = candidate
        else:
            key = (candidate.total_cost, len(candidate.applied_coupons), candidate.delivery_days or 999)
            best_key = (best_candidate.total_cost, len(best_candidate.applied_coupons), best_candidate.delivery_days or 999)
            if key < best_key:
                best_candidate = candidate

    assert best_candidate is not None
    return best_candidate


def optimize_offers(
    offers: Iterable[Offer],
    coupons: Iterable[Coupon],
    store_rules: dict[str, StoreKnowledge],
    preferences: UserPreferences,
    *,
    target_qty: int = 1,
    max_extra_qty: int = 1,
    target_currency: str | None = None,
    product_id: int | None = None,
    now: datetime | None = None,
    fx_rates: dict[str, Decimal] | None = None,
    dest_country: str | None = None,
    product_identifier: str | None = None,
    product_name: str = "",
) -> OptimizationResult:
    """Deterministic combinatorial optimizer (pure Python + Decimal, zero AI)."""
    eval_time = now or utcnow()
    currency = (target_currency or preferences.target_currency or "EUR").strip().upper()
    resolved_dest = dest_country or preferences.country_code or ""
    qty_base = max(1, target_qty)
    quantities = [qty_base + offset for offset in range(max(0, max_extra_qty) + 1)]
    coupon_list = list(coupons)

    normalized_rules = {_normalize_domain(k): v for k, v in store_rules.items()}
    excluded: dict[str, list[str]] = {}
    candidates: list[OptimizationCandidate] = []

    for offer in offers:
        domain = _normalize_domain(offer.domain)
        rule = normalized_rules.get(domain) or StoreKnowledge(domain=domain)
        reasons = _check_preferences(
            offer,
            rule,
            preferences,
            product_identifier=product_identifier,
            product_name=product_name,
        )
        if reasons:
            excluded[offer.url or domain] = reasons
            continue

        for qty in quantities:
            candidates.append(
                evaluate_offer_best_combo(
                    offer=offer,
                    coupons=coupon_list,
                    store_rule=rule,
                    qty=qty,
                    target_currency=currency,
                    now=eval_time,
                    fx_rates=fx_rates,
                    dest_country=resolved_dest,
                    product_identifier=product_identifier,
                )
            )

    target_candidates = [c for c in candidates if c.quantity == qty_base]
    # Complete landed prices (shipping known) outrank Ship TBD offers; freshness stays a visible badge.
    target_candidates.sort(
        key=lambda c: (
            not c.shipping_known,
            not c.total_cost_complete,
            c.total_cost,
            c.delivery_days or 999,
            c.domain,
        )
    )
    if len(target_candidates) >= 3:
        med = median(c.total_cost for c in target_candidates)
        if med > ZERO:
            low_bound = med * Decimal("0.40")
            high_bound = med * Decimal("2.80")
            for cand in target_candidates:
                if cand.total_cost < low_bound or cand.total_cost > high_bound:
                    if "price_outlier_check_variant" not in cand.notes:
                        cand.notes.append("price_outlier_check_variant")
    all_by_unit = sorted(
        candidates,
        key=lambda c: (not c.shipping_known, not c.total_cost_complete, c.effective_unit_cost, c.quantity, c.total_cost),
    )

    return OptimizationResult(
        product_id=product_id,
        target_qty=qty_base,
        currency=currency,
        best_for_target_qty=target_candidates[0] if target_candidates else None,
        best_unit_deal=all_by_unit[0] if all_by_unit else None,
        candidates=target_candidates + [c for c in candidates if c.quantity != qty_base],
        excluded_offers=excluded,
    )
