from __future__ import annotations

import asyncio
import base64
import csv
import email.utils
import hmac
import inspect
import io
import logging
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator
from xml.sax.saxutils import escape as xml_escape

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from sqlmodel import Session, select

from config import Settings, get_settings
from database import create_sqlite_engine, init_db
from discovery.dossier_builder import DossierBuilder
from discovery.global_finder import GlobalFinder
from discovery.normalizer import (
    clean_store_title,
    deterministic_normalize_name,
    looks_like_gtin_text,
    normalize_product_name,
    title_from_url_slug,
    validate_gtin,
    validate_numeric_gtin,
)
from engine.alert_rules import (
    compute_price_stats,
    evaluate_alert,
    send_consolidated_alert_telegram,
    send_discovery_summary_telegram,
)
from engine.currency import CurrencyService
from engine.monitoring import (
    compute_adaptive_interval_minutes,
    compute_buy_advice,
    compute_discount_honesty,
)
from engine.optimizer import optimize_offers
from engine.url_utils import (
    build_comparison_shortcuts,
    canonicalize_url,
    is_non_product_url,
)
from models import (
    ZERO,
    AlertLog,
    AskResponse,
    Coupon,
    CouponCreateRequest,
    CouponUpdateRequest,
    ManualOfferPriceRequest,
    ManualOfferRequest,
    Offer,
    OfferPriceSnapshot,
    OptimizationCandidate,
    OptimizationResult,
    PreferencesUpdateRequest,
    PriceSnapshot,
    Product,
    ProductCreateRequest,
    ProductDossier,
    ProductUpdateRequest,
    StoreKnowledge,
    StoreRuleImportItem,
    StoreRuleUpdateRequest,
    UserPreferences,
    ensure_utc,
    quantize_money,
    utcnow,
)
from scrapers.anti_ban import AntiBanRateLimiter, UnsafeURLError, extract_domain, validate_remote_url
from scrapers.store_templates import detect_variant_mismatch
from scrapers.base_scraper import OfferScraper
from scrapers.fallback_llm import LLMClient, get_or_create_daily_usage
from scrapers.store_templates import RawOfferData, apply_localization_and_taxes

logger = logging.getLogger(__name__)
TEMPLATES_DIR = Path(__file__).resolve().parent / "web" / "templates"


def _csv_safe_text(value: Any) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "@", "\t", "\r"):
        return f"'{text}"
    return text


@dataclass
class AppServices:
    settings: Settings
    engine: Engine
    rate_limiter: AntiBanRateLimiter
    currency_service: CurrencyService
    llm_client: LLMClient
    finder: GlobalFinder
    dossier_builder: DossierBuilder
    scraper: OfferScraper
    refresh_locks: dict[int, asyncio.Lock] = field(default_factory=dict)
    active_refreshes: set[int] = field(default_factory=set)


def build_services(settings: Settings, engine: Engine | None = None) -> AppServices:
    db_engine = engine or create_sqlite_engine(settings.database_path)
    init_db(db_engine)
    rate_limiter = AntiBanRateLimiter(
        max_concurrent=settings.max_concurrent_scrapes,
        min_domain_delay_sec=settings.min_domain_delay_sec,
        max_domain_delay_sec=settings.max_domain_delay_sec,
    )
    currency_service = CurrencyService(settings.fx_api_url)
    llm_client = LLMClient(settings)
    finder = GlobalFinder(settings, llm_client=llm_client)
    dossier_builder = DossierBuilder(settings, finder=finder, llm_client=llm_client)
    scraper = OfferScraper(
        settings=settings,
        rate_limiter=rate_limiter,
        currency_service=currency_service,
        llm_client=llm_client,
    )
    return AppServices(
        settings=settings,
        engine=db_engine,
        rate_limiter=rate_limiter,
        currency_service=currency_service,
        llm_client=llm_client,
        finder=finder,
        dossier_builder=dossier_builder,
        scraper=scraper,
    )


def get_services(request: Request) -> AppServices:
    return request.app.state.services


def get_session(services: AppServices = Depends(get_services)) -> AsyncIterator[Session]:
    with Session(services.engine) as session:
        yield session


def _extract_credentials(
    x_api_key: str | None,
    authorization: str | None,
) -> tuple[str | None, str | None]:
    """Return (api_key_candidate, basic_password_candidate)."""
    provided = (x_api_key or "").strip() or None
    basic_pw: str | None = None
    if authorization:
        auth = authorization.strip()
        low = auth.lower()
        if low.startswith("bearer ") and not provided:
            provided = auth[7:].strip() or None
        elif low.startswith("basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
                _user, _, pw = decoded.partition(":")
                basic_pw = pw
            except Exception:
                basic_pw = None
    return provided, basic_pw


def is_request_authorized(
    services: AppServices,
    x_api_key: str | None,
    authorization: str | None,
) -> bool:
    expected = services.settings.api_key.strip()
    if not expected:
        return True
    provided, basic_pw = _extract_credentials(x_api_key, authorization)
    if provided and hmac.compare_digest(provided, expected):
        return True
    if basic_pw is not None and hmac.compare_digest(basic_pw, expected):
        return True
    return False


def verify_api_key(
    services: AppServices = Depends(get_services),
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    if not is_request_authorized(services, x_api_key, authorization):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key")


def get_or_create_preferences(session: Session, settings: Settings) -> UserPreferences:
    prefs = session.get(UserPreferences, 1)
    if prefs is None:
        prefs = UserPreferences(
            id=1,
            postal_code=settings.default_postal_code,
            country_code=settings.default_country_code,
            target_currency=settings.default_currency,
        )
        session.add(prefs)
        session.commit()
        session.refresh(prefs)
    return prefs


_REASON_HUMAN_MAP: dict[str, str] = {
    "out_of_stock": "Out of stock",
    "price_unavailable": "No price found yet",
    "partial_deposit_listing": "Deposit only, full price not due yet",
    "paypal_not_supported": "PayPal filter enabled",
    "non_product_page": "Category or guide page, not a product",
    "product_mismatch": "Different product",
    "bot_challenge_blocked": "Store requires browser check",
    "robots_disallowed": "Store asks bots not to fetch automatically",
    "http_404": "Page no longer exists (404)",
    "http_410": "Page removed (410)",
    "comparison_site_not_merchant": "Comparison site, not a store",
    "shipping_destination_not_supported": "Store does not ship to your destination",
    "variant_mismatch:display_or_bundle": "Bulk pack or display box",
    "variant_mismatch:gtin_mismatch": "Different barcode (EAN/UPC)",
    "variant_mismatch:asin_mismatch": "Different Amazon ASIN",
    "variant_mismatch:mpn_mismatch": "Different manufacturer code (MPN)",
    "variant_mismatch:edition_mismatch": "Different edition",
    "variant_mismatch:capacity_mismatch": "Different storage capacity",
    "variant_mismatch:language_mismatch": "Different language edition",
    "variant_mismatch:accessory_for_product": "Accessory for product, not the item itself",
}


def _humanize_reason(reason: str) -> str:
    if reason in _REASON_HUMAN_MAP:
        return _REASON_HUMAN_MAP[reason]
    if reason.startswith("language_disallowed:"):
        return f"Language {reason.split(':', 1)[1]} filtered out"
    if reason.startswith("condition_disallowed:"):
        return f"Condition {reason.split(':', 1)[1].replace('_', ' ')} not allowed"
    if reason.startswith("blocked_domain:"):
        return "Domain blocked in preferences"
    if reason.startswith("blocked_courier:"):
        return f"Courier blocked ({reason.split(':', 1)[1]})"
    if reason.startswith("delivery_too_slow:"):
        return "Delivery slower than your limit"
    clean = reason.replace("variant_mismatch:", "").replace("_", " ").strip()
    return clean[:1].upper() + clean[1:] if clean else "Filtered out"


def _load_store_rules(session: Session) -> dict[str, StoreKnowledge]:
    return {row.domain: row for row in session.exec(select(StoreKnowledge)).all()}


def _build_fx_map(
    session: Session,
    target_currency: str,
    coupons: list[Coupon],
    services: AppServices,
    offers: list[Offer] | None = None,
) -> dict[str, Decimal]:
    fx_map: dict[str, Decimal] = {}
    tgt = (target_currency or "EUR").strip().upper()
    pairs: set[tuple[str, str]] = set()
    for coupon in coupons:
        pairs.add((coupon.currency.upper(), tgt))
    for o in offers or []:
        if o.currency:
            pairs.add((o.currency.upper(), tgt))
        if o.free_shipping_threshold is not None:
            tc = (o.free_shipping_threshold_currency or o.currency or tgt).upper()
            pairs.add((tc, tgt))
    if tgt != "EUR":
        pairs.add(("EUR", tgt))
        pairs.add((tgt, "EUR"))

    for src, dst in pairs:
        if src == dst:
            continue
        key = f"{src}->{dst}"
        if key not in fx_map:
            try:
                fx_map[key] = services.currency_service.get_rate_sync(session, src, dst)
            except ValueError:
                continue
    return fx_map



def _collect_promo_hints(offers: list[Offer], coupons: list[Coupon]) -> list[dict[str, Any]]:
    existing_coupon_keys = {(extract_domain(c.domain), c.code.strip().upper()) for c in coupons}
    seen_hint_keys: set[tuple[str, str]] = set()
    promo_hints: list[dict[str, Any]] = []
    for o in offers:
        if o.variant_flag or (o.converted_unit_price <= ZERO and o.unit_price <= ZERO):
            continue
        for hint in o.promo_hints or []:
            code = str(hint.get("code") or "").strip().upper()
            dom = extract_domain(str(hint.get("domain") or o.domain))
            key = (dom, code)
            if not code or not dom or key in existing_coupon_keys or key in seen_hint_keys:
                continue
            seen_hint_keys.add(key)
            promo_hints.append(
                {
                    "code": code,
                    "domain": dom,
                    "context": str(hint.get("context") or "")[:120],
                    "source": str(hint.get("source") or "store_page"),
                    "verified": False,
                }
            )
    return promo_hints


def _compute_product_optimization(
    session: Session,
    product: Product,
    prefs: UserPreferences,
    services: AppServices,
) -> OptimizationResult:
    assert product.id is not None
    offers = list(session.exec(select(Offer).where(Offer.product_id == product.id)).all())
    coupons = list(session.exec(
        select(Coupon).where((Coupon.product_id == product.id) | (Coupon.product_id == None))  # noqa: E711
    ).all())
    store_rules = _load_store_rules(session)
    target_currency = (product.currency or prefs.target_currency or services.settings.default_currency).upper()
    fx_map = _build_fx_map(session, target_currency, list(coupons), services, offers)
    return optimize_offers(
        offers=offers,
        coupons=coupons,
        store_rules=store_rules,
        preferences=prefs,
        target_qty=product.target_qty,
        max_extra_qty=1,
        target_currency=target_currency,
        product_id=product.id,
        fx_rates=fx_map,
        dest_country=product.country_code_override or prefs.country_code,
        product_identifier=product.identifier,
        product_name=product.name,
    )


def _product_summary_item(
    session: Session,
    product: Product,
    prefs: UserPreferences,
    services: AppServices,
) -> dict[str, Any]:
    assert product.id is not None
    opt = _compute_product_optimization(session, product, prefs, services)
    snapshots = session.exec(
        select(PriceSnapshot)
        .where(PriceSnapshot.product_id == product.id)
        .order_by(PriceSnapshot.recorded_at.asc())
    ).all()
    stats = compute_price_stats(snapshots, window_days=30)
    dossier = session.exec(select(ProductDossier).where(ProductDossier.product_id == product.id)).first()
    product_offers = session.exec(select(Offer).where(Offer.product_id == product.id)).all()
    offers_count = len(product_offers)
    failed_count = sum(1 for o in product_offers if o.last_error)
    blocked_count = sum(1 for o in product_offers if o.last_error == "bot_challenge_blocked")
    priced_count = sum(
        1 for o in product_offers if (o.converted_unit_price > ZERO or o.unit_price > ZERO)
    )
    is_pending = product.last_scraped_at is None
    is_refreshing = product.id in services.active_refreshes
    sparkline = [float(s.effective_unit_cost) for s in snapshots[-14:]]

    best = opt.best_for_target_qty
    best_unit = opt.best_unit_deal
    multi_unit_tip = None
    if (
        best is not None
        and best_unit is not None
        and best_unit.quantity > product.target_qty
        and best_unit.effective_unit_cost < best.effective_unit_cost
        and best_unit.shipping_known == best.shipping_known
        and best_unit.total_cost_complete == best.total_cost_complete
    ):
        multi_unit_tip = best_unit.model_dump(mode="json")
    
    best_dict = best.model_dump(mode="json") if best else None
    unit_dict = best_unit.model_dump(mode="json") if best_unit else None

    # Only compare like-for-like complete landed prices against landed historical baselines.
    savings_vs_avg = None
    discount_pct = None
    is_historical_low = False
    if best and best.shipping_known and stats.avg_30d and stats.avg_30d > ZERO:
        diff = quantize_money(stats.avg_30d - best.effective_unit_cost)
        savings_vs_avg = format(diff, "f")
        discount_pct = format(quantize_money((diff / stats.avg_30d) * Decimal("100")), "f")
    if best and best.shipping_known and stats.historical_low is not None and best.effective_unit_cost <= stats.historical_low:
        is_historical_low = True

    advice = compute_buy_advice(
        best.effective_unit_cost if best else None,
        [(s.recorded_at, s.effective_unit_cost) for s in snapshots],
        target_price=product.target_price,
    )
    target_cands = [c for c in opt.candidates if c.quantity == product.target_qty]
    complete_count = sum(1 for c in target_cands if c.total_cost_complete)

    return {
        "id": product.id,
        "name": product.name,
        "original_query": product.original_query,
        "identifier": product.identifier,
        "category": product.category,
        "target_price": format(product.target_price, "f") if product.target_price is not None else None,
        "monitoring_paused": bool(product.monitoring_paused),
        "next_scrape_at": product.next_scrape_at.isoformat() if product.next_scrape_at else None,
        "target_qty": product.target_qty,
        "postal_code": product.postal_code_override or prefs.postal_code,
        "country_code": product.country_code_override or prefs.country_code,
        "currency": opt.currency,
        "offers_count": offers_count,
        "priced_count": priced_count,
        "complete_landed_count": complete_count,
        "eligible_offer_count": len(target_cands),
        "failed_count": failed_count,
        "blocked_count": blocked_count,
        "is_pending": is_pending,
        "is_refreshing": is_refreshing,
        "is_historical_low": is_historical_low,
        "sparkline": sparkline,
        "best_offer": best_dict,
        "best_unit_deal": unit_dict,
        "multi_unit_tip": multi_unit_tip,
        "buy_advice": advice,
        "lowest_30d": format(stats.lowest_30d, "f") if stats.lowest_30d is not None else None,
        "median_30d": format(stats.median_30d, "f") if stats.median_30d is not None else None,
        "omnibus_30d_verified": stats.omnibus_30d_verified,
        "excluded_count": len(opt.excluded_offers),
        "avg_30d": format(stats.avg_30d, "f") if stats.avg_30d is not None else None,
        "historical_low": format(stats.historical_low, "f") if stats.historical_low is not None else None,
        "savings_vs_avg_30d": savings_vs_avg,
        "discount_vs_avg_30d_pct": discount_pct,
        "has_dossier": dossier is not None,
        "last_scraped_at": product.last_scraped_at.isoformat() if product.last_scraped_at else None,
        "last_discovery_at": product.last_discovery_at.isoformat() if product.last_discovery_at else None,
    }


def _record_snapshot_if_changed(
    session: Session,
    product_id: int,
    best: OptimizationCandidate,
) -> PriceSnapshot | None:
    latest = session.exec(
        select(PriceSnapshot)
        .where(PriceSnapshot.product_id == product_id)
        .order_by(PriceSnapshot.recorded_at.desc())
    ).first()
    now = utcnow()
    if (
        latest is not None
        and latest.domain == best.domain
        and latest.total_cost == best.total_cost
        and (now - ensure_utc(latest.recorded_at)) < timedelta(minutes=10)
    ):
        return None

    snap = PriceSnapshot(
        product_id=product_id,
        offer_id=best.offer_id,
        domain=best.domain,
        unit_price=best.unit_price,
        shipping_cost=best.shipping_cost,
        estimated_taxes=quantize_money(best.estimated_vat + best.estimated_duty),
        discount_total=best.discount_total,
        total_cost=best.total_cost,
        effective_unit_cost=best.effective_unit_cost,
        quantity=best.quantity,
        applied_coupons=best.applied_coupons,
        currency=best.currency,
        recorded_at=now,
    )
    session.add(snap)
    return snap


def _record_offer_snapshots(
    session: Session,
    product_id: int,
    opt: OptimizationResult,
) -> int:
    """Append per-offer observations only when an offer's evaluated price/basis changed."""
    existing = session.exec(
        select(OfferPriceSnapshot)
        .where(OfferPriceSnapshot.product_id == product_id)
        .order_by(OfferPriceSnapshot.recorded_at.desc())
    ).all()
    latest_by_offer: dict[int, OfferPriceSnapshot] = {}
    for row in existing:
        if row.offer_id is not None and row.offer_id not in latest_by_offer:
            latest_by_offer[row.offer_id] = row

    now = utcnow()
    added = 0
    seen_in_batch: set[int] = set()
    for c in opt.candidates:
        if c.offer_id is None or c.quantity != opt.target_qty or c.offer_id in seen_in_batch:
            continue
        seen_in_batch.add(c.offer_id)
        prev = latest_by_offer.get(c.offer_id)
        if (
            prev is not None
            and prev.item_unit_price == c.net_item_unit_cost
            and prev.landed_unit_cost == c.effective_unit_cost
            and prev.total_cost == c.total_cost
            and prev.shipping_known == c.shipping_known
        ):
            continue
        session.add(
            OfferPriceSnapshot(
                product_id=product_id,
                offer_id=c.offer_id,
                domain=c.domain,
                item_unit_price=c.net_item_unit_cost,
                landed_unit_cost=c.effective_unit_cost,
                shipping_cost=c.shipping_cost,
                shipping_known=c.shipping_known,
                total_cost=c.total_cost,
                currency=c.currency,
                recorded_at=now,
            )
        )
        added += 1
    return added


async def _evaluate_and_notify_alerts(
    session: Session,
    product: Product,
    opt: OptimizationResult,
    settings: Settings,
) -> tuple[AlertEvaluation | None, bool, int]:
    """Evaluate alerts strictly per offer URL and basis (never cross-store stitched baselines)."""
    assert product.id is not None
    target_cands = [c for c in opt.candidates if c.quantity == product.target_qty][:15]
    now = utcnow()
    offer_snaps = session.exec(
        select(OfferPriceSnapshot)
        .where(OfferPriceSnapshot.product_id == product.id)
        .order_by(OfferPriceSnapshot.recorded_at.asc())
    ).all()
    by_offer: dict[int, list[OfferPriceSnapshot]] = defaultdict(list)
    for s in offer_snaps:
        if s.offer_id is not None:
            by_offer[s.offer_id].append(s)

    last_alerts = session.exec(
        select(AlertLog)
        .where(AlertLog.product_id == product.id)
        .order_by(AlertLog.created_at.desc())
    ).all()
    last_by_url: dict[str, AlertLog] = {}
    for la in last_alerts:
        if la.offer_url and la.offer_url not in last_by_url:
            last_by_url[la.offer_url] = la

    triggered: list[tuple[Any, OptimizationCandidate]] = []
    for c in target_cands:
        if c.shipping_known:
            rows = [s for s in by_offer.get(c.offer_id, []) if s.shipping_known and s.landed_unit_cost > ZERO]
            views = [
                PriceSnapshot(
                    product_id=product.id,
                    domain=s.domain,
                    unit_price=s.landed_unit_cost,
                    total_cost=s.landed_unit_cost,
                    effective_unit_cost=s.landed_unit_cost,
                    recorded_at=s.recorded_at,
                )
                for s in rows
            ]
            cand_for_eval = c
        else:
            # Ship TBD offers compare only item price after verified coupons against prior item price.
            rows = [s for s in by_offer.get(c.offer_id, []) if not s.shipping_known and s.item_unit_price > ZERO]
            views = [
                PriceSnapshot(
                    product_id=product.id,
                    domain=s.domain,
                    unit_price=s.item_unit_price,
                    total_cost=s.item_unit_price,
                    effective_unit_cost=s.item_unit_price,
                    recorded_at=s.recorded_at,
                )
                for s in rows
            ]
            cand_for_eval = c.model_copy(update={"effective_unit_cost": c.net_item_unit_cost})

        ev = evaluate_alert(
            cand_for_eval,
            views,
            settings,
            last_alert=last_by_url.get(c.url),
            now=now,
            target_price=product.target_price,
        )
        if ev.should_alert:
            triggered.append((ev, c))

    triggered.sort(key=lambda pair: pair[0].triggered_price)
    notified = False
    if triggered:
        notified = await send_consolidated_alert_telegram(
            [(ev, c.applied_coupons) for ev, _c in triggered[:5]],
            product.name,
            settings,
        )
        for ev, _c in triggered[:8]:
            session.add(
                AlertLog(
                    product_id=product.id,
                    domain=ev.domain,
                    offer_url=ev.offer_url,
                    triggered_price=ev.triggered_price,
                    baseline_avg_30d=ev.baseline_avg_30d,
                    historical_low=ev.historical_low,
                    discount_percent=ev.discount_percent,
                    savings_amount=ev.savings_amount,
                    reason=ev.reason,
                    notified_telegram=notified,
                )
            )

    return (triggered[0][0] if triggered else None, notified, len(triggered))


def _compute_next_scrape_at(
    session: Session,
    product: Product,
    settings: Settings,
    opt: OptimizationResult,
) -> datetime:
    now = utcnow()
    if product.monitoring_paused:
        return now + timedelta(days=30)
    if not settings.smart_monitoring_enabled:
        return now + timedelta(minutes=max(15, settings.scrape_interval_minutes))

    best = opt.best_for_target_qty
    points_rows = session.exec(
        select(OfferPriceSnapshot)
        .where(OfferPriceSnapshot.product_id == product.id)
        .order_by(OfferPriceSnapshot.recorded_at.asc())
    ).all()
    # Use comparable landed points when shipping known, else item points.
    pts: list[tuple[datetime, Decimal]] = []
    if best is not None:
        for r in points_rows:
            if r.shipping_known and r.landed_unit_cost > ZERO:
                pts.append((r.recorded_at, r.landed_unit_cost))
        if len(pts) < 3:
            pts = [(r.recorded_at, r.item_unit_price) for r in points_rows if r.item_unit_price > ZERO]
    if not pts:
        legacy = session.exec(select(PriceSnapshot).where(PriceSnapshot.product_id == product.id)).all()
        pts = [(s.recorded_at, s.effective_unit_cost) for s in legacy if s.effective_unit_cost > ZERO]

    minutes, _reason = compute_adaptive_interval_minutes(
        base_interval_minutes=settings.scrape_interval_minutes,
        min_interval_minutes=settings.min_scrape_interval_minutes,
        max_interval_minutes=settings.max_scrape_interval_minutes,
        points=pts,
        target_price=product.target_price,
        current_price=best.effective_unit_cost if best else None,
        user_fixed_interval=product.check_interval_minutes,
        now=now,
        jitter_seed=f"product:{product.id}",
    )
    return now + timedelta(minutes=minutes)


async def refresh_product_pipeline(
    services: AppServices,
    product_id: int,
    *,
    run_discovery: bool = False,
    force: bool = True,
    scheduled: bool = False,
) -> dict[str, Any]:
    lock = services.refresh_locks.setdefault(product_id, asyncio.Lock())
    if lock.locked():
        return {"status": "already_running", "product_id": product_id}

    async with lock:
        services.active_refreshes.add(product_id)
        try:
            now = utcnow()
            with Session(services.engine) as session:
                product = session.get(Product, product_id)
                if product is None or not product.active:
                    return {"status": "missing", "product_id": product_id}
                was_pending = product.last_scraped_at is None
                prefs = get_or_create_preferences(session, services.settings)
                postal_code = product.postal_code_override or prefs.postal_code
                country_code = product.country_code_override or prefs.country_code
                target_currency = (
                    product.currency or prefs.target_currency or services.settings.default_currency
                ).upper()

                if run_discovery:
                    existing_priced_domains = {
                        o.domain
                        for o in session.exec(select(Offer).where(Offer.product_id == product_id)).all()
                        if (o.converted_unit_price > ZERO or o.unit_price > ZERO) and not o.last_error
                    }
                    run_drilldowns = bool(not scheduled) or len(existing_priced_domains) < 10 or force
                    await services.finder.discover_offers(
                        session,
                        product,
                        prefs,
                        run_drilldowns=run_drilldowns,
                        deep=bool(force and not scheduled),
                    )
                    product = session.get(Product, product_id)
                    assert product is not None

                product_name = product.name
                product_identifier = product.identifier
                offers = session.exec(select(Offer).where(Offer.product_id == product_id)).all()
                total_offers = len(offers)

                bot_cooldown = timedelta(hours=max(1, services.settings.bot_blocked_cooldown_hours))
                robots_cooldown = timedelta(hours=24)
                scrape_candidates: list[Offer] = []
                for o in offers:
                    if o.id is None or o.extraction_method == "manual_entry":
                        continue
                    if o.last_error in {"http_404", "http_410", "comparison_site_not_merchant", "non_product_page"}:
                        continue
                    if is_non_product_url(o.url) and o.extraction_method != "manual_entry":
                        continue
                    checked_at = ensure_utc(o.last_checked_at) if o.last_checked_at else None
                    if not force and o.last_error in {"bot_challenge_blocked", "robots_disallowed", "http_429"} and checked_at is not None:
                        cd = robots_cooldown if o.last_error == "robots_disallowed" else bot_cooldown
                        if (now - checked_at) < cd:
                            continue
                    if not force and checked_at is not None and (now - checked_at) < timedelta(minutes=2):
                        continue
                    scrape_candidates.append(o)

                min_dt = datetime.min.replace(tzinfo=timezone.utc)
                # Round-robin: never-checked first, then least recently checked offers.
                scrape_candidates.sort(
                    key=lambda o: (
                        o.last_checked_at is not None,
                        ensure_utc(o.last_checked_at) if o.last_checked_at else min_dt,
                        o.id or 0,
                    )
                )
                cap = max(1, services.settings.max_offers_per_scrape_cycle)
                selected_offers = scrape_candidates[:cap]
                offer_ids = [o.id for o in selected_offers if o.id is not None]

            # Run network/browser scrapes concurrently with isolated sessions.
            task_sem = asyncio.Semaphore(max(2, services.settings.max_concurrent_scrapes * 2))
            scrape_fn = services.scraper.scrape_offer
            accepts_pident = False
            try:
                sig_params = inspect.signature(scrape_fn).parameters
                accepts_pident = "product_identifier" in sig_params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                )
            except (TypeError, ValueError):
                accepts_pident = False

            async def _scrape_one(oid: int) -> None:
                async with task_sem:
                    with Session(services.engine) as task_session:
                        row = task_session.get(Offer, oid)
                        if row is not None:
                            kwargs: dict[str, Any] = dict(
                                session=task_session,
                                postal_code=postal_code,
                                country_code=country_code,
                                target_currency=target_currency,
                                product_name=product_name,
                            )
                            if accepts_pident:
                                kwargs["product_identifier"] = product_identifier
                            await scrape_fn(row, **kwargs)

            if offer_ids:
                await asyncio.gather(*(_scrape_one(oid) for oid in offer_ids))

            with Session(services.engine) as session:
                product = session.get(Product, product_id)
                if product is None or not product.active:
                    return {"status": "missing", "product_id": product_id}
                prefs = get_or_create_preferences(session, services.settings)

                # Enrich GTIN and canonical name from fresh, non-flagged offers.
                refreshed_offers = list(session.exec(select(Offer).where(Offer.product_id == product_id)).all())
                valid_offers = [
                    o
                    for o in refreshed_offers
                    if not o.variant_flag
                    and not o.last_error
                    and (o.condition or "new").lower() != "deposit"
                    and (o.converted_unit_price > ZERO or o.unit_price > ZERO)
                    and not is_non_product_url(o.url)
                ]
                if not product.identifier:
                    gtin_counts = Counter(
                        g for o in valid_offers if (g := validate_numeric_gtin(o.gtin)) is not None
                    )
                    if gtin_counts:
                        product.identifier = gtin_counts.most_common(1)[0][0]

                base_query = product.original_query or product.name
                if not product.original_query:
                    product.original_query = product.name
                should_refine = (
                    run_discovery
                    or product.name == base_query
                    or product.name == deterministic_normalize_name(base_query)
                    or (product.name or "").startswith("EAN ")
                )
                ordered_titles = sorted(
                    (o for o in valid_offers if o.title and o.title.strip()),
                    key=lambda o: (0 if (product.identifier and o.gtin == product.identifier) else 1, len(o.title)),
                )
                sample_titles = list(dict.fromkeys(o.title.strip() for o in ordered_titles))[:8]
                if should_refine and sample_titles:
                    norm_name, norm_id, norm_cat = await normalize_product_name(
                        session,
                        services.llm_client,
                        base_query,
                        identifier=product.identifier,
                        sample_titles=sample_titles,
                    )
                    if norm_name and not looks_like_gtin_text(norm_name):
                        product.name = norm_name
                    elif looks_like_gtin_text(base_query):
                        from discovery.normalizer import canonical_title_from_samples

                        consensus = canonical_title_from_samples(sample_titles)
                        if consensus:
                            product.name = consensus
                    if not product.identifier and norm_id:
                        product.identifier = norm_id
                    if not product.category and norm_cat:
                        product.category = norm_cat

                product.last_scraped_at = utcnow()
                product.updated_at = utcnow()
                session.add(product)
                session.commit()

                opt = _compute_product_optimization(session, product, prefs, services)
                # Evaluate against prior observations BEFORE appending this cycle's snapshots.
                alert_eval, notified, alerts_count = await _evaluate_and_notify_alerts(
                    session, product, opt, services.settings
                )
                _record_offer_snapshots(session, product_id, opt)
                if opt.best_for_target_qty is not None:
                    _record_snapshot_if_changed(session, product_id, opt.best_for_target_qty)

                product.next_scrape_at = _compute_next_scrape_at(session, product, services.settings, opt)
                session.add(product)
                session.commit()

                discovery_notified = False
                if run_discovery and was_pending:
                    priced_count = sum(
                        1
                        for o in refreshed_offers
                        if (o.converted_unit_price > ZERO or o.unit_price > ZERO)
                    )
                    blocked_urls = [
                        o.url for o in refreshed_offers if o.last_error == "bot_challenge_blocked"
                    ]
                    discovery_notified = await send_discovery_summary_telegram(
                        product_id=product_id,
                        product_name=product.name,
                        identifier=product.identifier,
                        postal_code=postal_code,
                        country_code=country_code,
                        target_qty=product.target_qty,
                        priced_count=priced_count,
                        total_offers=len(refreshed_offers),
                        best_offer=opt.best_for_target_qty,
                        blocked_urls=blocked_urls,
                        settings=services.settings,
                    )

                return {
                    "status": "completed",
                    "product_id": product_id,
                    "offers_checked": len(offer_ids),
                    "offers_total": len(refreshed_offers),
                    "offers_deferred": max(0, len(scrape_candidates) - len(offer_ids)),
                    "alerts_triggered": alerts_count,
                    "best_offer": opt.best_for_target_qty.model_dump(mode="json") if opt.best_for_target_qty else None,
                    "alert": alert_eval.model_dump(mode="json") if alert_eval else None,
                    "notified_telegram": notified,
                    "discovery_notified_telegram": discovery_notified,
                }
        finally:
            services.active_refreshes.discard(product_id)


async def _scheduled_monitoring_tick(services: AppServices) -> None:
    """Due-time priority scheduler replacing fixed-interval global sweeps."""
    settings = services.settings
    now = utcnow()
    with Session(services.engine) as session:
        products = list(
            session.exec(
                select(Product).where(
                    Product.active == True,  # noqa: E712
                    Product.monitoring_paused == False,  # noqa: E712
                )
            ).all()
        )
        due: list[tuple[datetime, int, bool]] = []
        far_future = now + timedelta(days=3650)
        for p in products:
            if p.id is None:
                continue
            if p.next_scrape_at is not None:
                next_due = ensure_utc(p.next_scrape_at)
            elif p.last_scraped_at is not None and not settings.smart_monitoring_enabled:
                next_due = ensure_utc(p.last_scraped_at) + timedelta(minutes=max(15, settings.scrape_interval_minutes))
            else:
                next_due = now - timedelta(minutes=1)

            price_due = next_due <= now
            disc_due = (
                p.last_discovery_at is None
                or (now - ensure_utc(p.last_discovery_at)) >= timedelta(hours=max(1, settings.discovery_refresh_hours))
            )
            if price_due or disc_due:
                sort_ts = next_due if next_due <= now else (now - timedelta(days=30) if disc_due else far_future)
                due.append((sort_ts, p.id, disc_due))

    due.sort(key=lambda item: item[0])
    for _ts, pid, disc_due in due:
        try:
            await refresh_product_pipeline(
                services,
                pid,
                run_discovery=disc_due,
                force=False,
                scheduled=True,
            )
        except Exception as exc:
            logger.warning("Scheduled monitoring failed for product %d (%s)", pid, type(exc).__name__)


async def _scheduled_scrape_all(services: AppServices) -> None:
    await _scheduled_monitoring_tick(services)


async def _scheduled_discovery_all(services: AppServices) -> None:
    settings = services.settings
    now = utcnow()
    with Session(services.engine) as session:
        ids = [
            p.id
            for p in session.exec(
                select(Product).where(
                    Product.active == True,  # noqa: E712
                    Product.monitoring_paused == False,  # noqa: E712
                )
            ).all()
            if p.id is not None
            and (p.last_discovery_at is None or (now - ensure_utc(p.last_discovery_at)) >= timedelta(hours=max(1, settings.discovery_refresh_hours)))
        ]
    for pid in ids:
        try:
            await refresh_product_pipeline(services, pid, run_discovery=True, force=False, scheduled=True)
        except Exception as exc:
            logger.warning("Scheduled discovery failed for product %d (%s)", pid, type(exc).__name__)


async def _run_single_offer_scrape(
    services: AppServices,
    row: Offer,
    session: Session,
    *,
    postal_code: str,
    country_code: str,
    target_currency: str,
    product_name: str,
    product_identifier: str | None,
) -> Offer:
    scrape_fn = services.scraper.scrape_offer
    kwargs: dict[str, Any] = dict(
        session=session,
        postal_code=postal_code,
        country_code=country_code,
        target_currency=target_currency,
        product_name=product_name,
    )
    try:
        params = inspect.signature(scrape_fn).parameters
        if "product_identifier" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["product_identifier"] = product_identifier
    except (TypeError, ValueError):
        pass
    return await scrape_fn(row, **kwargs)


def _track_response(
    prod: Product,
    prefs: UserPreferences,
    *,
    discovery_queued: bool,
    already_tracked: bool,
    seed_offer: Offer | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": prod.id,
        "name": prod.name,
        "original_query": prod.original_query,
        "identifier": prod.identifier,
        "target_qty": prod.target_qty,
        "target_price": format(prod.target_price, "f") if prod.target_price is not None else None,
        "postal_code": prod.postal_code_override or prefs.postal_code,
        "country_code": prod.country_code_override or prefs.country_code,
        "discovery_queued": discovery_queued,
        "already_tracked": already_tracked,
    }
    if seed_offer is not None:
        data["seed_offer"] = {
            "domain": seed_offer.domain,
            "unit_price": format(seed_offer.unit_price, "f"),
            "currency": seed_offer.currency,
            "last_error": seed_offer.last_error,
            "gtin": seed_offer.gtin,
        }
    return data


def create_app(
    settings: Settings | None = None,
    services: AppServices | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO))
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.services = services or build_services(cfg)
        with Session(app.state.services.engine) as session:
            get_or_create_preferences(session, app.state.services.settings)

        scheduler: AsyncIOScheduler | None = None
        if app.state.services.settings.enable_scheduler:
            scheduler = AsyncIOScheduler(timezone="UTC")
            scheduler.add_job(
                _scheduled_monitoring_tick,
                "interval",
                minutes=max(5, app.state.services.settings.scheduler_tick_minutes),
                args=[app.state.services],
                id="smart_monitoring_tick",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            scheduler.start()
            app.state.scheduler = scheduler

        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            try:
                await app.state.services.scraper.aclose()
            except Exception:
                pass

    app = FastAPI(title="Price Arbiter", version="1.1.0", lifespan=lifespan)
    if services is not None:
        app.state.services = services

    # ------------------------------------------------------------------
    # Health & Web UI
    # ------------------------------------------------------------------

    @app.get("/health")
    async def health(svc: AppServices = Depends(get_services)) -> dict[str, Any]:
        return {
            "status": "ok",
            "version": "1.1.0",
            "llm_configured": svc.llm_client.enabled,
            "telegram_configured": svc.settings.telegram_enabled,
            "search_providers": svc.settings.active_search_providers,
        }

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        x_api_key: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> HTMLResponse:
        authorized = is_request_authorized(svc, x_api_key, authorization)
        if authorized:
            prefs = get_or_create_preferences(session, svc.settings)
            products = session.exec(select(Product).where(Product.active == True).order_by(Product.created_at.desc())).all()  # noqa: E712
            summaries = [_product_summary_item(session, p, prefs, svc) for p in products]
            stores = session.exec(select(StoreKnowledge).order_by(StoreKnowledge.domain.asc())).all()
            usage = get_or_create_daily_usage(session)
            token_budget = svc.settings.daily_token_budget
        else:
            # Never leak product titles, URLs, postal codes, or store rules into unauthenticated HTML.
            prefs = UserPreferences(
                postal_code="",
                country_code="",
                target_currency=svc.settings.default_currency,
            )
            summaries = []
            stores = []
            usage = SimpleNamespace(total_tokens=0)
            token_budget = 0
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "products": summaries,
                "preferences": prefs,
                "stores": stores,
                "usage": usage,
                "token_budget": token_budget,
                "telegram_enabled": bool(svc.settings.telegram_enabled and authorized),
                "auth_required": not authorized,
            },
        )

    @app.get("/partials/products", dependencies=[Depends(verify_api_key)], response_class=HTMLResponse)
    async def partial_products(
        request: Request,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> HTMLResponse:
        prefs = get_or_create_preferences(session, svc.settings)
        products = session.exec(select(Product).where(Product.active == True).order_by(Product.created_at.desc())).all()  # noqa: E712
        summaries = [_product_summary_item(session, p, prefs, svc) for p in products]
        return templates.TemplateResponse(
            request=request,
            name="partials/products_grid.html",
            context={"products": summaries},
        )

    @app.get("/partials/products/{product_id}/detail", dependencies=[Depends(verify_api_key)], response_class=HTMLResponse)
    async def partial_product_detail(
        request: Request,
        product_id: int,
        days: int = Query(default=30, ge=1, le=365),
        tab: str = Query(default="offers"),
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> HTMLResponse:
        active_tab = tab if tab in {"charts", "offers", "dossier"} else "charts"
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        prefs = get_or_create_preferences(session, svc.settings)
        opt = _compute_product_optimization(session, product, prefs, svc)
        all_snapshots = session.exec(
            select(PriceSnapshot)
            .where(PriceSnapshot.product_id == product_id)
            .order_by(PriceSnapshot.recorded_at.asc())
        ).all()
        stats = compute_price_stats(all_snapshots, window_days=30)
        cutoff = utcnow() - timedelta(days=days)
        snapshots = [s for s in all_snapshots if ensure_utc(s.recorded_at) >= cutoff]
        dossier = session.exec(select(ProductDossier).where(ProductDossier.product_id == product_id)).first()
        coupons = session.exec(
            select(Coupon)
            .where((Coupon.product_id == product_id) | (Coupon.product_id == None))  # noqa: E711
            .order_by(Coupon.created_at.desc())
        ).all()
        product_offers = session.exec(select(Offer).where(Offer.product_id == product_id)).all()
        priced_count = sum(
            1 for o in product_offers if (o.converted_unit_price > ZERO or o.unit_price > ZERO)
        )
        blocked_count = sum(1 for o in product_offers if o.last_error == "bot_challenge_blocked")
        promo_hints = _collect_promo_hints(list(product_offers), list(coupons))

        opt_dict = opt.model_dump(mode="json")
        target_candidates = [c for c in opt_dict["candidates"] if c["quantity"] == product.target_qty]
        best_target = opt.best_for_target_qty
        best_unit = opt.best_unit_deal
        multi_unit_tip = None
        if (
            best_target is not None
            and best_unit is not None
            and best_unit.quantity > product.target_qty
            and best_unit.effective_unit_cost < best_target.effective_unit_cost
            and best_unit.shipping_known == best_target.shipping_known
            and best_unit.total_cost_complete == best_target.total_cost_complete
        ):
            multi_unit_tip = best_unit.model_dump(mode="json")

        savings_vs_avg = None
        discount_pct = None
        if best_target and best_target.shipping_known and stats.avg_30d and stats.avg_30d > ZERO:
            diff = quantize_money(stats.avg_30d - best_target.effective_unit_cost)
            savings_vs_avg = format(diff, "f")
            discount_pct = format(quantize_money((diff / stats.avg_30d) * Decimal("100")), "f")

        # Per-offer item snapshots power Omnibus honesty checks and buy/wait guidance.
        offer_snaps_all = list(
            session.exec(
                select(OfferPriceSnapshot)
                .where(OfferPriceSnapshot.product_id == product_id)
                .order_by(OfferPriceSnapshot.recorded_at.asc())
            ).all()
        )
        snaps_by_offer: dict[int, list[OfferPriceSnapshot]] = defaultdict(list)
        for row in offer_snaps_all:
            if row.offer_id is not None:
                snaps_by_offer[row.offer_id].append(row)

        for c_dict in target_candidates:
            oid = c_dict.get("offer_id")
            rows = snaps_by_offer.get(oid, []) if oid is not None else []
            item_vals = [r.item_unit_price for r in rows if r.item_unit_price > ZERO]
            current_net = Decimal(str(c_dict["net_item_unit_cost"]))
            prior_candidates = [v for v in item_vals if v != current_net]
            prior_min = min(prior_candidates) if prior_candidates else (min(item_vals) if item_vals else None)
            span_days = Decimal("0")
            if rows:
                first_ts = ensure_utc(rows[0].recorded_at)
                span_days = Decimal(str(max(0.0, (utcnow() - first_ts).total_seconds()))) / Decimal("86400")
            offer_row = next((o for o in product_offers if o.id == oid), None)
            raw_unit = offer_row.unit_price if offer_row is not None else Decimal(str(c_dict["unit_price"]))
            raw_orig = offer_row.original_price if offer_row is not None else None
            c_dict["omnibus"] = compute_discount_honesty(
                raw_unit,
                raw_orig,
                current_net,
                prior_min,
                span_days,
            )

        advice_points = [(s.recorded_at, s.effective_unit_cost) for s in all_snapshots]
        if best_target is not None and best_target.offer_id is not None:
            per_offer_landed = [
                (r.recorded_at, r.landed_unit_cost)
                for r in snaps_by_offer.get(best_target.offer_id, [])
                if r.landed_unit_cost > ZERO
            ]
            if len(per_offer_landed) >= 4:
                advice_points = per_offer_landed
        buy_advice = compute_buy_advice(
            best_target.effective_unit_cost if best_target else None,
            advice_points,
            target_price=product.target_price,
        )
        disc_summary = product.last_discovery_summary if isinstance(product.last_discovery_summary, dict) else {}
        disc_summary = dict(disc_summary)
        if not disc_summary.get("comparison_links"):
            disc_summary["comparison_links"] = build_comparison_shortcuts(
                product.name, product.identifier, product.country_code_override or prefs.country_code
            )

        history_labels = [s.recorded_at.strftime("%Y-%m-%d %H:%M") for s in snapshots]
        history_values = [float(s.effective_unit_cost) for s in snapshots]
        history_domains = [s.domain for s in snapshots]

        excluded_display = [
            {"url": url, "reasons": [_humanize_reason(r) for r in reasons[:3]]}
            for url, reasons in sorted(opt.excluded_offers.items())
        ]

        check_now = utcnow()

        def _needs_manual_check(o: Offer) -> bool:
            if o.last_error in {"bot_challenge_blocked", "robots_disallowed", "http_429"}:
                return True
            if (o.extraction_method or "") == "manual_entry":
                verified_at = o.price_last_verified_at
                return verified_at is None or (check_now - ensure_utc(verified_at)) > timedelta(hours=24)
            return False

        manual_check_offers = sorted(
            (o for o in product_offers if _needs_manual_check(o)),
            key=lambda r: (0 if (r.extraction_method == "manual_entry" and not r.last_error) else 1, r.domain),
        )[:12]

        return templates.TemplateResponse(
            request=request,
            name="partials/product_detail.html",
            context={
                "product": product,
                "destination_text": f"{product.postal_code_override or prefs.postal_code} / {product.country_code_override or prefs.country_code}",
                "optimization": opt_dict,
                "target_candidates": target_candidates,
                "excluded_display": excluded_display,
                "manual_check_offers": manual_check_offers,
                "multi_unit_tip": multi_unit_tip,
                "buy_advice": buy_advice,
                "target_price": format(product.target_price, "f") if product.target_price is not None else None,
                "discovery_summary": disc_summary,
                "monitoring_paused": bool(product.monitoring_paused),
                "is_refreshing": bool(product.id in svc.active_refreshes),
                "is_pending": product.last_scraped_at is None,
                "coupons": coupons,
                "promo_hints": promo_hints,
                "history_labels": history_labels,
                "history_values": history_values,
                "history_domains": history_domains,
                "days": days,
                "active_tab": active_tab,
                "avg_line_value": float(stats.avg_30d) if stats.avg_30d is not None else None,
                "target_line_value": float(product.target_price) if product.target_price is not None else None,
                "stats": {
                    "avg_30d": format(stats.avg_30d, "f") if stats.avg_30d is not None else None,
                    "historical_low": format(stats.historical_low, "f") if stats.historical_low is not None else None,
                    "lowest_30d": format(stats.lowest_30d, "f") if stats.lowest_30d is not None else None,
                    "median_30d": format(stats.median_30d, "f") if stats.median_30d is not None else None,
                    "omnibus_30d_verified": stats.omnibus_30d_verified,
                    "history_span_days": int(stats.history_span_days),
                    "savings_vs_avg_30d": savings_vs_avg,
                    "discount_vs_avg_30d_pct": discount_pct,
                    "priced_count": priced_count,
                    "total_offers": len(product_offers),
                    "blocked_count": blocked_count,
                },
                "dossier": dossier,
            },
        )

    # ------------------------------------------------------------------
    # REST API (optionally guarded by API_KEY)
    # ------------------------------------------------------------------

    @app.get("/api/products/summary", dependencies=[Depends(verify_api_key)])
    async def api_products_summary(
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        prefs = get_or_create_preferences(session, svc.settings)
        products = session.exec(select(Product).where(Product.active == True).order_by(Product.created_at.desc())).all()  # noqa: E712
        items = [_product_summary_item(session, p, prefs, svc) for p in products]
        return {
            "count": len(items),
            "destination": {"postal_code": prefs.postal_code, "country_code": prefs.country_code},
            "currency": prefs.target_currency,
            "products": items,
        }

    @app.post("/api/products/track", status_code=status.HTTP_201_CREATED, dependencies=[Depends(verify_api_key)])
    async def api_track_product(
        payload: ProductCreateRequest,
        background_tasks: BackgroundTasks,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        prefs = get_or_create_preferences(session, svc.settings)
        raw_name = payload.name.strip()
        raw_url = (payload.url or "").strip()
        seed_url_candidate = raw_url or (raw_name if raw_name.lower().startswith(("http://", "https://")) else "")

        seed_url: str | None = None
        if seed_url_candidate:
            try:
                seed_url = canonicalize_url(validate_remote_url(seed_url_candidate, resolve_dns=False))
            except UnsafeURLError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        explicit_gtin = validate_numeric_gtin(payload.identifier) or looks_like_gtin_text(raw_name)

        # Avoid duplicate watch cards for the same product.
        if seed_url:
            for off in session.exec(select(Offer).where(Offer.url == seed_url)).all():
                cand_p = session.get(Product, off.product_id)
                if cand_p is not None and cand_p.active:
                    return _track_response(cand_p, prefs, discovery_queued=False, already_tracked=True)
        if explicit_gtin:
            existing_gtin = session.exec(
                select(Product).where(Product.identifier == explicit_gtin, Product.active == True)  # noqa: E712
            ).first()
            if existing_gtin is not None:
                return _track_response(existing_gtin, prefs, discovery_queued=False, already_tracked=True)

        postal_code = payload.postal_code_override or prefs.postal_code
        country_code = payload.country_code_override or prefs.country_code
        target_currency = (prefs.target_currency or svc.settings.default_currency).upper()

        if seed_url:
            slug_title = title_from_url_slug(seed_url) or extract_domain(seed_url)
            product = Product(
                name=slug_title,
                original_query=slug_title,
                identifier=explicit_gtin or (payload.identifier.strip() if payload.identifier else None),
                category=payload.category.strip() if payload.category else None,
                target_qty=payload.target_qty,
                target_price=payload.target_price,
                postal_code_override=payload.postal_code_override,
                country_code_override=payload.country_code_override,
                currency=target_currency,
            )
            session.add(product)
            session.commit()
            session.refresh(product)
            assert product.id is not None

            seed_offer = Offer(
                product_id=product.id,
                url=seed_url,
                domain=extract_domain(seed_url),
                title=slug_title,
                currency=product.currency,
                extraction_method="seed_url",
                discovery_source="seed_url",
            )
            session.add(seed_offer)
            session.commit()
            session.refresh(seed_offer)

            # Synchronous seed scrape gives immediate real title/GTIN/price on pasted link.
            try:
                seed_offer = await _run_single_offer_scrape(
                    svc,
                    seed_offer,
                    session,
                    postal_code=postal_code,
                    country_code=country_code,
                    target_currency=target_currency,
                    product_name=product.name,
                    product_identifier=product.identifier,
                )
            except Exception as exc:
                seed_offer.last_error = f"seed_scrape_failed:{type(exc).__name__}"[:120]
                session.add(seed_offer)
                session.commit()
                session.refresh(seed_offer)

            seed_priced = (seed_offer.unit_price or ZERO) > ZERO and not seed_offer.last_error
            clean_title = clean_store_title(seed_offer.title) if seed_offer.title else ""
            if seed_priced and clean_title and clean_title != seed_offer.domain:
                norm_name, norm_id, norm_cat = await normalize_product_name(
                    session,
                    svc.llm_client,
                    clean_title,
                    identifier=seed_offer.gtin or product.identifier,
                    sample_titles=[clean_title],
                )
                product.name = norm_name or clean_title
                product.original_query = clean_title[:300]
                if not product.identifier:
                    product.identifier = validate_numeric_gtin(seed_offer.gtin) or norm_id
                if not product.category and norm_cat:
                    product.category = norm_cat
            session.add(product)
            session.commit()

            if payload.target_price is not None:
                opt_seed = _compute_product_optimization(session, product, prefs, svc)
                await _evaluate_and_notify_alerts(session, product, opt_seed, svc.settings)
                _record_offer_snapshots(session, product.id, opt_seed)
                if opt_seed.best_for_target_qty is not None:
                    _record_snapshot_if_changed(session, product.id, opt_seed.best_for_target_qty)
            product.next_scrape_at = utcnow() + timedelta(minutes=max(15, svc.settings.min_scrape_interval_minutes))
            session.add(product)
            session.commit()
            session.refresh(product)
            session.refresh(seed_offer)

            if payload.auto_discover:
                background_tasks.add_task(
                    refresh_product_pipeline,
                    svc,
                    product.id,
                    run_discovery=True,
                    force=False,
                    scheduled=False,
                )
            return _track_response(
                product,
                prefs,
                discovery_queued=payload.auto_discover,
                already_tracked=False,
                seed_offer=seed_offer,
            )

        norm_name, norm_id, norm_cat = await normalize_product_name(
            session,
            svc.llm_client,
            raw_name,
            identifier=payload.identifier.strip() if payload.identifier else None,
        )
        if not norm_id and explicit_gtin:
            norm_id = explicit_gtin
        for existing in session.exec(select(Product).where(Product.active == True)).all():  # noqa: E712
            if (existing.name == norm_name and norm_name) or (norm_id and existing.identifier == norm_id):
                return _track_response(existing, prefs, discovery_queued=False, already_tracked=True)

        product = Product(
            name=norm_name,
            original_query=raw_name,
            identifier=norm_id,
            category=payload.category.strip() if payload.category else norm_cat,
            target_qty=payload.target_qty,
            target_price=payload.target_price,
            postal_code_override=payload.postal_code_override,
            country_code_override=payload.country_code_override,
            currency=prefs.target_currency or svc.settings.default_currency,
        )
        session.add(product)
        session.commit()
        session.refresh(product)
        assert product.id is not None

        if payload.auto_discover:
            background_tasks.add_task(
                refresh_product_pipeline,
                svc,
                product.id,
                run_discovery=True,
                force=False,
                scheduled=False,
            )

        return _track_response(product, prefs, discovery_queued=payload.auto_discover, already_tracked=False)

    @app.patch("/api/products/{product_id}", dependencies=[Depends(verify_api_key)])
    async def api_update_product(
        product_id: int,
        payload: ProductUpdateRequest,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        updates = payload.model_dump(exclude_unset=True)
        for key, value in updates.items():
            if key == "postal_code_override" and isinstance(value, str):
                value = value.strip() or None
            setattr(product, key, value)
        product.updated_at = utcnow()
        # Apply changes promptly on next monitoring tick.
        if "target_price" in updates or updates.get("monitoring_paused") is False or "target_qty" in updates:
            product.next_scrape_at = utcnow()
        elif "check_interval_minutes" in updates and updates["check_interval_minutes"] is None:
            product.next_scrape_at = None
        session.add(product)
        session.commit()
        session.refresh(product)
        return {
            "id": product.id,
            "target_price": format(product.target_price, "f") if product.target_price is not None else None,
            "target_qty": product.target_qty,
            "postal_code_override": product.postal_code_override,
            "country_code_override": product.country_code_override,
            "check_interval_minutes": product.check_interval_minutes,
            "monitoring_paused": bool(product.monitoring_paused),
            "next_scrape_at": product.next_scrape_at.isoformat() if product.next_scrape_at else None,
        }

    @app.post("/api/products/{product_id}/normalize", dependencies=[Depends(verify_api_key)])
    async def api_normalize_product(
        product_id: int,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")

        base_query = (product.original_query or product.name).strip()
        if not product.original_query:
            product.original_query = product.name

        product_offers = session.exec(select(Offer).where(Offer.product_id == product_id)).all()
        valid_offers = [
            o
            for o in product_offers
            if not o.variant_flag
            and (o.condition or "new").lower() != "deposit"
            and (o.converted_unit_price > ZERO or o.unit_price > ZERO)
        ]
        sample_titles = list(
            dict.fromkeys(o.title.strip() for o in valid_offers if o.title and o.title.strip())
        )[:8]
        if not product.identifier:
            gtin_counts = Counter(
                g for o in valid_offers if (g := validate_gtin(o.gtin)) is not None
            )
            if gtin_counts:
                product.identifier = gtin_counts.most_common(1)[0][0]

        norm_name, norm_id, norm_cat = await normalize_product_name(
            session,
            svc.llm_client,
            base_query,
            identifier=product.identifier,
            sample_titles=sample_titles,
        )
        product.name = norm_name
        if not product.identifier and norm_id:
            product.identifier = norm_id
        if not product.category and norm_cat:
            product.category = norm_cat
        product.updated_at = utcnow()
        session.add(product)
        session.commit()
        session.refresh(product)
        return {
            "id": product.id,
            "name": product.name,
            "original_query": product.original_query,
            "identifier": product.identifier,
            "category": product.category,
        }

    @app.delete("/api/products/{product_id}", dependencies=[Depends(verify_api_key)])
    async def api_delete_product(
        product_id: int,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="Product not found")
        product.active = False
        product.updated_at = utcnow()
        session.add(product)
        session.commit()
        return {"deleted": True, "product_id": product_id}

    @app.post("/api/products/{product_id}/refresh", dependencies=[Depends(verify_api_key)])
    async def api_refresh_product(
        product_id: int,
        background_tasks: BackgroundTasks,
        discover: bool = Query(default=False),
        background: bool = Query(default=False),
        force: bool = Query(default=True),
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        if background:
            lock = svc.refresh_locks.setdefault(product_id, asyncio.Lock())
            if lock.locked():
                return {"status": "already_running", "product_id": product_id}
            background_tasks.add_task(
                refresh_product_pipeline,
                svc,
                product_id,
                run_discovery=discover,
                force=force,
                scheduled=False,
            )
            return {"status": "queued", "product_id": product_id}
        return await refresh_product_pipeline(svc, product_id, run_discovery=discover, force=force, scheduled=False)

    @app.get("/api/products/{product_id}/offers", dependencies=[Depends(verify_api_key)])
    async def api_product_offers(
        product_id: int,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        prefs = get_or_create_preferences(session, svc.settings)
        opt = _compute_product_optimization(session, product, prefs, svc)
        product_offers = session.exec(select(Offer).where(Offer.product_id == product_id)).all()
        coupons = session.exec(
            select(Coupon).where((Coupon.product_id == product_id) | (Coupon.product_id == None))  # noqa: E711
        ).all()
        data = opt.model_dump(mode="json")
        data["product_name"] = product.name
        data["identifier"] = product.identifier
        data["target_price"] = format(product.target_price, "f") if product.target_price is not None else None
        data["destination"] = {
            "postal_code": product.postal_code_override or prefs.postal_code,
            "country_code": product.country_code_override or prefs.country_code,
        }
        data["promo_hints"] = _collect_promo_hints(list(product_offers), list(coupons))
        data["discovery_summary"] = product.last_discovery_summary or {}
        return data

    @app.post("/api/products/{product_id}/offers", status_code=status.HTTP_201_CREATED, dependencies=[Depends(verify_api_key)])
    async def api_add_manual_offer(
        product_id: int,
        payload: ManualOfferRequest,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        try:
            safe_url = validate_remote_url(payload.url, resolve_dns=False)
        except UnsafeURLError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        existing = session.exec(
            select(Offer).where(Offer.product_id == product_id, Offer.url == safe_url)
        ).first()
        if existing is None:
            existing = Offer(
                product_id=product_id,
                url=safe_url,
                domain=extract_domain(safe_url),
                title=extract_domain(safe_url),
                currency=product.currency,
                extraction_method="manual",
            )
            session.add(existing)
            session.commit()
            session.refresh(existing)

        prefs = get_or_create_preferences(session, svc.settings)
        existing = await _run_single_offer_scrape(
            svc,
            existing,
            session,
            postal_code=product.postal_code_override or prefs.postal_code,
            country_code=product.country_code_override or prefs.country_code,
            target_currency=(product.currency or prefs.target_currency or svc.settings.default_currency).upper(),
            product_name=product.name,
            product_identifier=product.identifier,
        )
        return {
            "id": existing.id,
            "domain": existing.domain,
            "url": existing.url,
            "unit_price": format(existing.unit_price, "f"),
            "converted_unit_price": format(existing.converted_unit_price, "f"),
            "shipping_cost": format(existing.shipping_cost, "f"),
            "shipping_known": existing.shipping_known,
            "currency": existing.currency,
            "estimated_vat": format(existing.estimated_vat, "f"),
            "gtin": existing.gtin,
            "variant_flag": existing.variant_flag,
            "promo_hints": existing.promo_hints,
            "last_error": existing.last_error,
        }

    @app.post(
        "/api/products/{product_id}/offers/manual",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(verify_api_key)],
    )
    async def api_upsert_manual_offer_price(
        product_id: int,
        payload: ManualOfferPriceRequest,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        try:
            safe_url = validate_remote_url(payload.url, resolve_dns=False)
        except UnsafeURLError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        prefs = get_or_create_preferences(session, svc.settings)
        domain = extract_domain(safe_url)
        country_code = product.country_code_override or prefs.country_code
        target_currency = (product.currency or prefs.target_currency or svc.settings.default_currency).upper()
        store_rule = session.get(StoreKnowledge, domain)

        raw = RawOfferData(
            url=safe_url,
            domain=domain,
            title=(payload.title or domain).strip()[:400],
            unit_price=quantize_money(payload.unit_price),
            currency=payload.currency,
            shipping_cost=quantize_money(payload.shipping_cost),
            shipping_known=payload.shipping_known,
            in_stock=payload.in_stock,
            on_sale=payload.on_sale,
            condition=payload.condition.strip().lower() or "new",
            ships_from_country=payload.ships_from_country,
            extraction_method="manual_entry",
        )
        try:
            localized = await apply_localization_and_taxes(
                raw,
                session=session,
                currency_service=svc.currency_service,
                target_currency=target_currency,
                dest_country=country_code,
                store_rule=store_rule,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        now = utcnow()
        offer = session.exec(
            select(Offer).where(Offer.product_id == product_id, Offer.url == safe_url)
        ).first()
        if offer is None:
            offer = Offer(product_id=product_id, url=safe_url, domain=domain)

        offer.domain = domain
        offer.title = (payload.title or offer.title or domain).strip()[:400]
        offer.condition = raw.condition
        offer.unit_price = localized["unit_price"]
        offer.currency = raw.currency
        offer.converted_unit_price = localized["converted_unit_price"]
        offer.shipping_cost = localized["shipping_cost"]
        offer.converted_shipping_cost = localized["converted_shipping_cost"]
        offer.shipping_known = raw.shipping_known
        offer.variant_flag = None
        offer.estimated_vat = localized["estimated_vat"]
        offer.estimated_duty = localized["estimated_duty"]
        offer.estimated_handling_fee = localized.get("estimated_handling_fee", ZERO)
        offer.vat_included = localized.get("vat_included", True)
        offer.gtin = validate_numeric_gtin(payload.gtin) or offer.gtin
        if payload.mpn and payload.mpn.strip():
            offer.mpn = payload.mpn.strip()[:64]
        if payload.seller and payload.seller.strip():
            offer.seller = payload.seller.strip()[:200]
        offer.shipping_destination_supported = payload.shipping_destination_supported
        offer.ships_from_country = localized["origin_country"]
        offer.in_stock = raw.in_stock
        offer.on_sale = raw.on_sale
        offer.extraction_method = "manual_entry"
        offer.discovery_source = "manual_entry"
        offer.last_error = None
        offer.last_checked_at = now
        offer.price_last_verified_at = now
        offer.updated_at = now

        session.add(offer)
        session.commit()
        session.refresh(offer)

        opt = _compute_product_optimization(session, product, prefs, svc)
        if product.target_price is not None:
            await _evaluate_and_notify_alerts(session, product, opt, svc.settings)
        _record_offer_snapshots(session, product_id, opt)
        if opt.best_for_target_qty is not None:
            if _record_snapshot_if_changed(session, product_id, opt.best_for_target_qty) is not None:
                session.commit()
        else:
            session.commit()
        return {
            "id": offer.id,
            "domain": offer.domain,
            "url": offer.url,
            "unit_price": format(offer.unit_price, "f"),
            "currency": offer.currency,
            "converted_unit_price": format(offer.converted_unit_price, "f"),
            "converted_shipping_cost": format(offer.converted_shipping_cost, "f"),
            "shipping_known": offer.shipping_known,
            "estimated_vat": format(offer.estimated_vat, "f"),
            "estimated_duty": format(offer.estimated_duty, "f"),
            "ships_from_country": offer.ships_from_country,
            "extraction_method": offer.extraction_method,
            "best_offer": opt.best_for_target_qty.model_dump(mode="json") if opt.best_for_target_qty else None,
        }

    @app.get("/api/products/{product_id}/history", dependencies=[Depends(verify_api_key)])
    async def api_product_history(
        product_id: int,
        days: int = Query(default=30, ge=1, le=365),
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="Product not found")
        cutoff = utcnow() - timedelta(days=days)
        rows = session.exec(
            select(PriceSnapshot)
            .where(PriceSnapshot.product_id == product_id, PriceSnapshot.recorded_at >= cutoff)
            .order_by(PriceSnapshot.recorded_at.asc())
        ).all()
        stats = compute_price_stats(rows, window_days=days)
        return {
            "product_id": product_id,
            "days": days,
            "avg": format(stats.avg_30d, "f") if stats.avg_30d is not None else None,
            "low": format(stats.historical_low, "f") if stats.historical_low is not None else None,
            "lowest_30d": format(stats.lowest_30d, "f") if stats.lowest_30d is not None else None,
            "median_30d": format(stats.median_30d, "f") if stats.median_30d is not None else None,
            "omnibus_30d_verified": stats.omnibus_30d_verified,
            "points": [
                {
                    "recorded_at": r.recorded_at.isoformat(),
                    "domain": r.domain,
                    "unit_price": format(r.unit_price, "f"),
                    "shipping_cost": format(r.shipping_cost, "f"),
                    "estimated_taxes": format(r.estimated_taxes, "f"),
                    "discount_total": format(r.discount_total, "f"),
                    "total_cost": format(r.total_cost, "f"),
                    "effective_unit_cost": format(r.effective_unit_cost, "f"),
                    "quantity": r.quantity,
                    "applied_coupons": r.applied_coupons,
                    "currency": r.currency,
                }
                for r in rows
            ],
        }

    @app.get("/api/products/{product_id}/history.csv", dependencies=[Depends(verify_api_key)])
    async def api_product_history_csv(
        product_id: int,
        days: int = Query(default=30, ge=1, le=365),
        session: Session = Depends(get_session),
    ) -> Response:
        product = session.get(Product, product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="Product not found")
        cutoff = utcnow() - timedelta(days=days)
        rows = session.exec(
            select(PriceSnapshot)
            .where(PriceSnapshot.product_id == product_id, PriceSnapshot.recorded_at >= cutoff)
            .order_by(PriceSnapshot.recorded_at.asc())
        ).all()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "recorded_at",
                "domain",
                "quantity",
                "unit_price",
                "shipping_cost",
                "estimated_taxes",
                "discount_total",
                "total_cost",
                "effective_unit_cost",
                "currency",
                "applied_coupons",
            ]
        )
        for r in rows:
            writer.writerow(
                [
                    _csv_safe_text(r.recorded_at.isoformat()),
                    _csv_safe_text(r.domain),
                    r.quantity,
                    format(r.unit_price, "f"),
                    format(r.shipping_cost, "f"),
                    format(r.estimated_taxes, "f"),
                    format(r.discount_total, "f"),
                    format(r.total_cost, "f"),
                    format(r.effective_unit_cost, "f"),
                    _csv_safe_text(r.currency),
                    _csv_safe_text(";".join(r.applied_coupons or [])),
                ]
            )
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="product-{product_id}-history.csv"'},
        )

    @app.get("/api/products/{product_id}/offers.csv", dependencies=[Depends(verify_api_key)])
    async def api_product_offers_csv(
        product_id: int,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> Response:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        prefs = get_or_create_preferences(session, svc.settings)
        opt = _compute_product_optimization(session, product, prefs, svc)
        target_rows = [c for c in opt.candidates if c.quantity == product.target_qty]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "domain",
                "origin",
                "detected_language",
                "confidence_label",
                "quantity",
                "goods_subtotal",
                "shipping_cost",
                "shipping_known",
                "estimated_vat",
                "estimated_duty",
                "discount_total",
                "total_cost",
                "effective_unit_cost",
                "currency",
                "is_stale",
                "url",
            ]
        )
        for c in target_rows:
            writer.writerow(
                [
                    _csv_safe_text(c.domain),
                    _csv_safe_text(c.ships_from_country or ""),
                    _csv_safe_text(c.detected_language or ""),
                    _csv_safe_text(c.confidence_label),
                    c.quantity,
                    format(c.goods_subtotal, "f"),
                    format(c.shipping_cost, "f"),
                    "true" if c.shipping_known else "false",
                    format(c.estimated_vat, "f"),
                    format(c.estimated_duty, "f"),
                    format(c.discount_total, "f"),
                    format(c.total_cost, "f"),
                    format(c.effective_unit_cost, "f"),
                    _csv_safe_text(c.currency),
                    "true" if c.is_stale else "false",
                    _csv_safe_text(c.url),
                ]
            )
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="product-{product_id}-offers.csv"'},
        )

    @app.get("/api/products/{product_id}/dossier", dependencies=[Depends(verify_api_key)])
    async def api_get_dossier(
        product_id: int,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        dossier = session.exec(select(ProductDossier).where(ProductDossier.product_id == product_id)).first()
        if dossier is None:
            return {"product_id": product_id, "exists": False, "dossier": None}
        return {
            "product_id": product_id,
            "exists": True,
            "dossier": {
                "summary": dossier.summary,
                "key_specs": dossier.key_specs,
                "pros": dossier.pros,
                "cons_and_known_issues": dossier.cons_and_known_issues,
                "buying_verdict": dossier.buying_verdict,
                "sources": dossier.sources,
                "chunks_indexed": dossier.chunks_indexed,
                "generated_by_model": dossier.generated_by_model,
                "token_count": dossier.token_count,
                "updated_at": dossier.updated_at.isoformat(),
            },
        }

    @app.post("/api/products/{product_id}/dossier/rebuild", dependencies=[Depends(verify_api_key)])
    async def api_rebuild_dossier(
        product_id: int,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        dossier = await svc.dossier_builder.build_dossier(session, product)
        return {
            "product_id": product_id,
            "chunks_indexed": dossier.chunks_indexed,
            "generated_by_model": dossier.generated_by_model,
            "summary": dossier.summary,
        }

    @app.get("/api/products/{product_id}/ask", response_model=AskResponse, dependencies=[Depends(verify_api_key)])
    async def api_ask_product(
        product_id: int,
        q: str = Query(min_length=2, max_length=400),
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> AskResponse:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        return await svc.dossier_builder.ask(session, product, q)

    @app.get("/api/coupons", dependencies=[Depends(verify_api_key)])
    async def api_list_coupons(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
        rows = session.exec(select(Coupon).order_by(Coupon.created_at.desc())).all()
        return [
            {
                "id": c.id,
                "product_id": c.product_id,
                "domain": c.domain,
                "code": c.code,
                "discount_type": c.discount_type,
                "discount_value": format(c.discount_value, "f"),
                "currency": c.currency,
                "min_order_amount": format(c.min_order_amount, "f"),
                "stackable": c.stackable,
                "min_qty": c.min_qty,
                "verified": c.verified,
                "source": c.source,
                "expires_at": c.expires_at.isoformat() if c.expires_at else None,
            }
            for c in rows
        ]

    @app.patch("/api/coupons/{coupon_id}", dependencies=[Depends(verify_api_key)])
    async def api_update_coupon(
        coupon_id: int,
        payload: CouponUpdateRequest,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        coupon = session.get(Coupon, coupon_id)
        if coupon is None:
            raise HTTPException(status_code=404, detail="Coupon not found")
        updates = payload.model_dump(exclude_unset=True)
        for key, value in updates.items():
            setattr(coupon, key, value)
        session.add(coupon)
        session.commit()
        session.refresh(coupon)
        return {
            "id": coupon.id,
            "domain": coupon.domain,
            "code": coupon.code,
            "discount_type": coupon.discount_type,
            "discount_value": format(coupon.discount_value, "f"),
            "stackable": coupon.stackable,
            "verified": coupon.verified,
            "source": coupon.source,
        }

    @app.post("/api/products/{product_id}/coupons", status_code=status.HTTP_201_CREATED, dependencies=[Depends(verify_api_key)])
    async def api_create_coupon(
        product_id: int,
        payload: CouponCreateRequest,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="Product not found")
        coupon = Coupon(
            product_id=product_id,
            domain=payload.domain,
            code=payload.code.strip(),
            discount_type=payload.discount_type,
            discount_value=payload.discount_value,
            currency=payload.currency,
            min_order_amount=payload.min_order_amount,
            max_discount_amount=payload.max_discount_amount,
            applies_to_shipping=payload.applies_to_shipping,
            stackable=payload.stackable,
            stackable_with_sales=payload.stackable_with_sales,
            min_qty=payload.min_qty,
            expires_at=payload.expires_at,
            verified=payload.verified,
            source=payload.source,
        )
        session.add(coupon)
        session.commit()
        session.refresh(coupon)
        return {
            "id": coupon.id,
            "domain": coupon.domain,
            "code": coupon.code,
            "verified": coupon.verified,
            "source": coupon.source,
        }

    @app.delete("/api/products/{product_id}/offers/{offer_id}", dependencies=[Depends(verify_api_key)])
    async def api_delete_offer(
        product_id: int,
        offer_id: int,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        offer = session.exec(
            select(Offer).where(Offer.id == offer_id, Offer.product_id == product_id)
        ).first()
        if offer is None:
            raise HTTPException(status_code=404, detail="Offer not found")
        # Preserve historical price snapshots by detaching the deleted offer FK.
        for snap in session.exec(select(PriceSnapshot).where(PriceSnapshot.offer_id == offer_id)).all():
            snap.offer_id = None
            session.add(snap)
        for osnap in session.exec(select(OfferPriceSnapshot).where(OfferPriceSnapshot.offer_id == offer_id)).all():
            osnap.offer_id = None
            session.add(osnap)
        session.delete(offer)
        session.commit()
        return {"deleted": True, "offer_id": offer_id}

    @app.delete("/api/coupons/{coupon_id}", dependencies=[Depends(verify_api_key)])
    async def api_delete_coupon(
        coupon_id: int,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        coupon = session.get(Coupon, coupon_id)
        if coupon is None:
            raise HTTPException(status_code=404, detail="Coupon not found")
        session.delete(coupon)
        session.commit()
        return {"deleted": True, "coupon_id": coupon_id}

    @app.get("/api/stores", dependencies=[Depends(verify_api_key)])
    async def api_list_stores(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
        rows = session.exec(select(StoreKnowledge).order_by(StoreKnowledge.domain.asc())).all()
        return [r.model_dump(mode="json") for r in rows]

    @app.post("/api/stores/import", dependencies=[Depends(verify_api_key)])
    async def api_import_store_rules(
        payload: list[StoreRuleImportItem],
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        if len(payload) > 200:
            raise HTTPException(status_code=400, detail="Maximum 200 store rules per import")
        imported_domains: list[str] = []
        now = utcnow()
        for item in payload:
            clean_domain = extract_domain(item.domain)
            if not clean_domain:
                raise HTTPException(status_code=400, detail=f"Invalid domain: {item.domain}")
            rule = session.get(StoreKnowledge, clean_domain)
            if rule is None:
                rule = StoreKnowledge(domain=clean_domain)
            updates = item.model_dump(exclude_unset=True, exclude={"domain"})
            for key, value in updates.items():
                if key == "payment_methods" and value is not None:
                    value = [str(m).strip().lower() for m in value if str(m).strip()]
                setattr(rule, key, value)
            rule.updated_at = now
            session.add(rule)
            imported_domains.append(clean_domain)
        session.commit()
        return {"imported": len(imported_domains), "domains": imported_domains}

    @app.post("/api/stores/{domain}/rules", dependencies=[Depends(verify_api_key)])
    async def api_upsert_store_rule(
        domain: str,
        payload: StoreRuleUpdateRequest,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        clean_domain = extract_domain(domain)
        if not clean_domain:
            raise HTTPException(status_code=400, detail="Invalid domain")
        rule = session.get(StoreKnowledge, clean_domain)
        if rule is None:
            rule = StoreKnowledge(domain=clean_domain)
        updates = payload.model_dump(exclude_unset=True)
        for key, value in updates.items():
            if key == "payment_methods" and value is not None:
                value = [str(m).strip().lower() for m in value if str(m).strip()]
            setattr(rule, key, value)
        rule.updated_at = utcnow()
        session.add(rule)
        session.commit()
        session.refresh(rule)
        return rule.model_dump(mode="json")

    @app.delete("/api/stores/{domain}/rules", dependencies=[Depends(verify_api_key)])
    async def api_delete_store_rule(
        domain: str,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        clean_domain = extract_domain(domain)
        rule = session.get(StoreKnowledge, clean_domain)
        if rule is None:
            raise HTTPException(status_code=404, detail="Store rule not found")
        session.delete(rule)
        session.commit()
        return {"deleted": True, "domain": clean_domain}

    @app.get("/api/preferences", dependencies=[Depends(verify_api_key)])
    async def api_get_preferences(
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        prefs = get_or_create_preferences(session, svc.settings)
        return prefs.model_dump(mode="json")

    @app.post("/api/preferences", dependencies=[Depends(verify_api_key)])
    async def api_update_preferences(
        payload: PreferencesUpdateRequest,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        prefs = get_or_create_preferences(session, svc.settings)
        updates = payload.model_dump(exclude_unset=True)
        for key, value in updates.items():
            if key == "blocked_domains" and value is not None:
                value = [extract_domain(str(d)) for d in value if str(d).strip()]
            elif key == "blocked_couriers" and value is not None:
                value = [str(c).strip() for c in value if str(c).strip()]
            elif key == "preferred_languages" and value is not None:
                value = list(dict.fromkeys(str(lang).strip().upper() for lang in value if str(lang).strip()))
            setattr(prefs, key, value)
        prefs.updated_at = utcnow()
        session.add(prefs)
        session.commit()
        session.refresh(prefs)
        return prefs.model_dump(mode="json")

    @app.get("/api/usage", dependencies=[Depends(verify_api_key)])
    async def api_token_usage(
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        usage = get_or_create_daily_usage(session)
        budget = svc.settings.daily_token_budget
        remaining = max(0, budget - usage.total_tokens) if budget > 0 else None
        return {
            "date": usage.usage_date,
            "budget": budget,
            "unlimited": budget <= 0,
            "total_tokens": usage.total_tokens,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "cached_tokens": usage.cached_tokens,
            "remaining_tokens": remaining,
            "request_count": usage.request_count,
            "blocked_count": usage.blocked_count,
        }

    @app.get("/feeds/drops.xml", dependencies=[Depends(verify_api_key)])
    async def rss_verified_drops(
        session: Session = Depends(get_session),
    ) -> Response:
        """RSS 2.0 feed of verified per-offer alerts (works with RSS Basic Auth when API_KEY set)."""
        cutoff = utcnow() - timedelta(days=7)
        alerts = list(
            session.exec(
                select(AlertLog)
                .where(AlertLog.created_at >= cutoff)
                .order_by(AlertLog.created_at.desc())
                .limit(50)
            ).all()
        )
        prod_ids = {a.product_id for a in alerts}
        names: dict[int, str] = {}
        for pid in prod_ids:
            p = session.get(Product, pid)
            if p is not None:
                names[pid] = p.name
        items_xml: list[str] = []
        for a in alerts:
            title_txt = f"{names.get(a.product_id, 'Tracked product')} - {a.triggered_price} {a.currency} on {a.domain}"
            reason_txt = "Target price reached" if a.reason == "target_price_reached" else "Verified price drop"
            desc = f"{reason_txt}: {a.triggered_price} {a.currency} at {a.domain}. Confirm shipping and checkout on store page."
            pub = email.utils.format_datetime(ensure_utc(a.created_at))
            items_xml.append(
                "<item>"
                f"<title>{xml_escape(title_txt)}</title>"
                f"<link>{xml_escape(a.offer_url or 'http://127.0.0.1:8000/')}</link>"
                f"<guid isPermaLink='false'>pa-alert-{a.id}</guid>"
                f"<pubDate>{xml_escape(pub)}</pubDate>"
                f"<description>{xml_escape(desc)}</description>"
                "</item>"
            )
        rss = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0"><channel>'
            "<title>Price Arbiter - Verified Price Drops</title>"
            "<link>http://127.0.0.1:8000/</link>"
            "<description>Verified deterministic price-drop alerts</description>"
            + "".join(items_xml)
            + "</channel></rss>"
        )
        return Response(content=rss, media_type="application/rss+xml; charset=utf-8")

    return app


app = create_app()
