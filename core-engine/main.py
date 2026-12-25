from __future__ import annotations

import asyncio
import csv
import hmac
import io
import logging
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator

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
from discovery.normalizer import deterministic_normalize_name, normalize_product_name, validate_gtin
from engine.alert_rules import (
    compute_price_stats,
    evaluate_alert,
    send_discovery_summary_telegram,
    send_telegram_alert,
)
from engine.currency import CurrencyService
from engine.optimizer import optimize_offers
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
    OptimizationCandidate,
    OptimizationResult,
    PreferencesUpdateRequest,
    PriceSnapshot,
    Product,
    ProductCreateRequest,
    ProductDossier,
    StoreKnowledge,
    StoreRuleImportItem,
    StoreRuleUpdateRequest,
    UserPreferences,
    ensure_utc,
    quantize_money,
    utcnow,
)
from scrapers.anti_ban import AntiBanRateLimiter, UnsafeURLError, extract_domain, validate_remote_url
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


def verify_api_key(
    services: AppServices = Depends(get_services),
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    expected = services.settings.api_key.strip()
    if not expected:
        return
    provided = (x_api_key or "").strip()
    if not provided and authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    if not provided or not hmac.compare_digest(provided, expected):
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


def _load_store_rules(session: Session) -> dict[str, StoreKnowledge]:
    return {row.domain: row for row in session.exec(select(StoreKnowledge)).all()}


def _build_fx_map(session: Session, target_currency: str, coupons: list[Coupon], services: AppServices) -> dict[str, Decimal]:
    fx_map: dict[str, Decimal] = {}
    tgt = target_currency.upper()
    for coupon in coupons:
        src = coupon.currency.upper()
        key = f"{src}->{tgt}"
        if src != tgt and key not in fx_map:
            try:
                fx_map[key] = services.currency_service.get_rate_sync(session, src, tgt)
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
    offers = session.exec(select(Offer).where(Offer.product_id == product.id)).all()
    coupons = session.exec(
        select(Coupon).where((Coupon.product_id == product.id) | (Coupon.product_id == None))  # noqa: E711
    ).all()
    store_rules = _load_store_rules(session)
    target_currency = (product.currency or prefs.target_currency or services.settings.default_currency).upper()
    fx_map = _build_fx_map(session, target_currency, list(coupons), services)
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
    multi_unit_tip = None
    if (
        best is not None
        and opt.best_unit_deal is not None
        and opt.best_unit_deal.quantity > product.target_qty
        and opt.best_unit_deal.effective_unit_cost < best.effective_unit_cost
    ):
        multi_unit_tip = opt.best_unit_deal.model_dump(mode="json")
    savings_vs_avg = None
    discount_pct = None
    is_historical_low = False
    if best and stats.avg_30d and stats.avg_30d > ZERO:
        diff = quantize_money(stats.avg_30d - best.effective_unit_cost)
        savings_vs_avg = format(diff, "f")
        discount_pct = format(quantize_money((diff / stats.avg_30d) * Decimal("100")), "f")
    if best and stats.historical_low is not None and best.effective_unit_cost <= stats.historical_low:
        is_historical_low = True

    return {
        "id": product.id,
        "name": product.name,
        "original_query": product.original_query,
        "identifier": product.identifier,
        "category": product.category,
        "target_qty": product.target_qty,
        "postal_code": product.postal_code_override or prefs.postal_code,
        "country_code": product.country_code_override or prefs.country_code,
        "currency": opt.currency,
        "offers_count": offers_count,
        "priced_count": priced_count,
        "failed_count": failed_count,
        "blocked_count": blocked_count,
        "is_pending": is_pending,
        "is_refreshing": is_refreshing,
        "is_historical_low": is_historical_low,
        "sparkline": sparkline,
        "best_offer": best.model_dump(mode="json") if best else None,
        "best_unit_deal": opt.best_unit_deal.model_dump(mode="json") if opt.best_unit_deal else None,
        "multi_unit_tip": multi_unit_tip,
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


async def refresh_product_pipeline(
    services: AppServices,
    product_id: int,
    *,
    run_discovery: bool = False,
) -> dict[str, Any]:
    lock = services.refresh_locks.setdefault(product_id, asyncio.Lock())
    if lock.locked():
        return {"status": "already_running", "product_id": product_id}

    async with lock:
        services.active_refreshes.add(product_id)
        try:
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
                    await services.finder.discover_offers(session, product, prefs)

                product_name = product.name
                offers = session.exec(select(Offer).where(Offer.product_id == product_id)).all()
                offer_ids = [
                    o.id for o in offers if o.id is not None and o.extraction_method != "manual_entry"
                ]
                total_offers = len(offers)

            # Run network/browser scrapes concurrently with bounded tasks and per-task sessions.
            task_sem = asyncio.Semaphore(max(2, services.settings.max_concurrent_scrapes * 2))

            async def _scrape_one(oid: int) -> None:
                async with task_sem:
                    with Session(services.engine) as task_session:
                        row = task_session.get(Offer, oid)
                        if row is not None:
                            await services.scraper.scrape_offer(
                                row,
                                session=task_session,
                                postal_code=postal_code,
                                country_code=country_code,
                                target_currency=target_currency,
                                product_name=product_name,
                            )

            if offer_ids:
                await asyncio.gather(*(_scrape_one(oid) for oid in offer_ids))

            with Session(services.engine) as session:
                product = session.get(Product, product_id)
                if product is None or not product.active:
                    return {"status": "missing", "product_id": product_id}
                prefs = get_or_create_preferences(session, services.settings)

                # Enrich GTIN and canonical product name from verified matched offers.
                refreshed_offers = session.exec(select(Offer).where(Offer.product_id == product_id)).all()
                valid_offers = [
                    o
                    for o in refreshed_offers
                    if not o.variant_flag
                    and (o.condition or "new").lower() != "deposit"
                    and (o.converted_unit_price > ZERO or o.unit_price > ZERO)
                ]
                if not product.identifier:
                    gtin_counts = Counter(
                        g for o in valid_offers if (g := validate_gtin(o.gtin)) is not None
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
                )
                sample_titles = list(
                    dict.fromkeys(o.title.strip() for o in valid_offers if o.title and o.title.strip())
                )[:8]
                if should_refine and sample_titles:
                    norm_name, norm_id, norm_cat = await normalize_product_name(
                        session,
                        services.llm_client,
                        base_query,
                        identifier=product.identifier,
                        sample_titles=sample_titles,
                    )
                    product.name = norm_name
                    if not product.identifier and norm_id:
                        product.identifier = norm_id
                    if not product.category and norm_cat:
                        product.category = norm_cat

                product.last_scraped_at = utcnow()
                product.updated_at = utcnow()
                session.add(product)
                session.commit()

                opt = _compute_product_optimization(session, product, prefs, services)
                alert_eval = None
                notified = False
                discovery_notified = False
                if opt.best_for_target_qty is not None:
                    best = opt.best_for_target_qty
                    prior_snapshots = session.exec(
                        select(PriceSnapshot).where(PriceSnapshot.product_id == product_id)
                    ).all()
                    last_alert = session.exec(
                        select(AlertLog)
                        .where(AlertLog.product_id == product_id, AlertLog.domain == best.domain)
                        .order_by(AlertLog.created_at.desc())
                    ).first()

                    alert_eval = evaluate_alert(
                        best,
                        prior_snapshots,
                        services.settings,
                        last_alert=last_alert,
                    )

                    _record_snapshot_if_changed(session, product_id, best)

                    if alert_eval.should_alert:
                        notified = await send_telegram_alert(
                            alert_eval,
                            product.name,
                            services.settings,
                            applied_coupons=best.applied_coupons,
                        )
                        session.add(
                            AlertLog(
                                product_id=product_id,
                                domain=best.domain,
                                offer_url=best.url,
                                triggered_price=alert_eval.triggered_price,
                                baseline_avg_30d=alert_eval.baseline_avg_30d,
                                historical_low=alert_eval.historical_low,
                                discount_percent=alert_eval.discount_percent,
                                savings_amount=alert_eval.savings_amount,
                                reason=alert_eval.reason,
                                notified_telegram=notified,
                            )
                        )
                    session.commit()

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
                        total_offers=total_offers,
                        best_offer=opt.best_for_target_qty,
                        blocked_urls=blocked_urls,
                        settings=services.settings,
                    )

                return {
                    "status": "completed",
                    "product_id": product_id,
                    "offers_checked": total_offers,
                    "best_offer": opt.best_for_target_qty.model_dump(mode="json") if opt.best_for_target_qty else None,
                    "alert": alert_eval.model_dump(mode="json") if alert_eval else None,
                    "notified_telegram": notified,
                    "discovery_notified_telegram": discovery_notified,
                }
        finally:
            services.active_refreshes.discard(product_id)


async def _scheduled_scrape_all(services: AppServices) -> None:
    with Session(services.engine) as session:
        ids = list(session.exec(select(Product.id).where(Product.active == True)).all())  # noqa: E712
    for pid in ids:
        if pid is None:
            continue
        try:
            await refresh_product_pipeline(services, pid, run_discovery=False)
        except Exception as exc:
            logger.warning("Scheduled scrape failed for product %d: %s", pid, exc)


async def _scheduled_discovery_all(services: AppServices) -> None:
    with Session(services.engine) as session:
        ids = list(session.exec(select(Product.id).where(Product.active == True)).all())  # noqa: E712
    for pid in ids:
        if pid is None:
            continue
        try:
            with Session(services.engine) as inner:
                product = inner.get(Product, pid)
                if product is None:
                    continue
                prefs = get_or_create_preferences(inner, services.settings)
                await services.finder.discover_offers(inner, product, prefs)
        except Exception as exc:
            logger.warning("Scheduled discovery failed for product %d: %s", pid, exc)


def create_app(
    settings: Settings | None = None,
    services: AppServices | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO))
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
                _scheduled_scrape_all,
                "interval",
                minutes=max(5, app.state.services.settings.scrape_interval_minutes),
                args=[app.state.services],
                id="scrape_all_products",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            scheduler.add_job(
                _scheduled_discovery_all,
                "interval",
                hours=max(1, app.state.services.settings.discovery_refresh_hours),
                args=[app.state.services],
                id="discover_all_products",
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

    app = FastAPI(title="Price Arbiter", version="1.0.0", lifespan=lifespan)
    if services is not None:
        app.state.services = services

    # ------------------------------------------------------------------
    # Health & Web UI
    # ------------------------------------------------------------------

    @app.get("/health")
    async def health(svc: AppServices = Depends(get_services)) -> dict[str, Any]:
        return {
            "status": "ok",
            "model": svc.settings.llm_model,
            "llm_configured": svc.llm_client.enabled,
            "telegram_configured": svc.settings.telegram_enabled,
            "search_providers": svc.settings.active_search_providers,
        }

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> HTMLResponse:
        prefs = get_or_create_preferences(session, svc.settings)
        products = session.exec(select(Product).where(Product.active == True).order_by(Product.created_at.desc())).all()  # noqa: E712
        summaries = [_product_summary_item(session, p, prefs, svc) for p in products]
        stores = session.exec(select(StoreKnowledge).order_by(StoreKnowledge.domain.asc())).all()
        usage = get_or_create_daily_usage(session)
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "products": summaries,
                "preferences": prefs,
                "stores": stores,
                "usage": usage,
                "token_budget": svc.settings.daily_token_budget,
                "model_name": svc.settings.llm_model,
                "telegram_enabled": svc.settings.telegram_enabled,
            },
        )

    @app.get("/partials/products", response_class=HTMLResponse)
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

    @app.get("/partials/products/{product_id}/detail", response_class=HTMLResponse)
    async def partial_product_detail(
        request: Request,
        product_id: int,
        days: int = Query(default=30, ge=1, le=365),
        tab: str = Query(default="charts"),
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
        ):
            multi_unit_tip = best_unit.model_dump(mode="json")

        savings_vs_avg = None
        discount_pct = None
        if best_target and stats.avg_30d and stats.avg_30d > ZERO:
            diff = quantize_money(stats.avg_30d - best_target.effective_unit_cost)
            savings_vs_avg = format(diff, "f")
            discount_pct = format(quantize_money((diff / stats.avg_30d) * Decimal("100")), "f")

        history_labels = [s.recorded_at.strftime("%Y-%m-%d %H:%M") for s in snapshots]
        history_values = [float(s.effective_unit_cost) for s in snapshots]
        history_domains = [s.domain for s in snapshots]

        return templates.TemplateResponse(
            request=request,
            name="partials/product_detail.html",
            context={
                "product": product,
                "optimization": opt_dict,
                "target_candidates": target_candidates,
                "multi_unit_tip": multi_unit_tip,
                "coupons": coupons,
                "promo_hints": promo_hints,
                "history_labels": history_labels,
                "history_values": history_values,
                "history_domains": history_domains,
                "days": days,
                "active_tab": active_tab,
                "avg_line_value": float(stats.avg_30d) if stats.avg_30d is not None else None,
                "stats": {
                    "avg_30d": format(stats.avg_30d, "f") if stats.avg_30d is not None else None,
                    "historical_low": format(stats.historical_low, "f") if stats.historical_low is not None else None,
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
        norm_name, norm_id, norm_cat = await normalize_product_name(
            session,
            svc.llm_client,
            raw_name,
            identifier=payload.identifier.strip() if payload.identifier else None,
        )
        product = Product(
            name=norm_name,
            original_query=raw_name,
            identifier=norm_id,
            category=payload.category.strip() if payload.category else norm_cat,
            target_qty=payload.target_qty,
            postal_code_override=payload.postal_code_override,
            country_code_override=payload.country_code_override,
            currency=prefs.target_currency or svc.settings.default_currency,
        )
        session.add(product)
        session.commit()
        session.refresh(product)
        assert product.id is not None

        if payload.auto_discover:
            background_tasks.add_task(refresh_product_pipeline, svc, product.id, run_discovery=True)

        return {
            "id": product.id,
            "name": product.name,
            "original_query": product.original_query,
            "identifier": product.identifier,
            "target_qty": product.target_qty,
            "postal_code": product.postal_code_override or prefs.postal_code,
            "country_code": product.country_code_override or prefs.country_code,
            "discovery_queued": payload.auto_discover,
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
        session: Session = Depends(get_session),
        svc: AppServices = Depends(get_services),
    ) -> dict[str, Any]:
        product = session.get(Product, product_id)
        if product is None or not product.active:
            raise HTTPException(status_code=404, detail="Product not found")
        if background:
            lock = svc.refresh_locks.setdefault(product_id, asyncio.Lock())
            if lock.locked() or product_id in svc.active_refreshes:
                return {"status": "already_running", "product_id": product_id}
            svc.active_refreshes.add(product_id)
            background_tasks.add_task(refresh_product_pipeline, svc, product_id, run_discovery=discover)
            return {"status": "queued", "product_id": product_id}
        return await refresh_product_pipeline(svc, product_id, run_discovery=discover)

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
        data["destination"] = {
            "postal_code": product.postal_code_override or prefs.postal_code,
            "country_code": product.country_code_override or prefs.country_code,
        }
        data["promo_hints"] = _collect_promo_hints(list(product_offers), list(coupons))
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
        await svc.scraper.scrape_offer(
            existing,
            session=session,
            postal_code=product.postal_code_override or prefs.postal_code,
            country_code=product.country_code_override or prefs.country_code,
            target_currency=(product.currency or prefs.target_currency or svc.settings.default_currency).upper(),
            product_name=product.name,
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
        offer.ships_from_country = localized["origin_country"]
        offer.in_stock = raw.in_stock
        offer.on_sale = raw.on_sale
        offer.extraction_method = "manual_entry"
        offer.last_error = None
        offer.last_checked_at = now
        offer.updated_at = now

        session.add(offer)
        session.commit()
        session.refresh(offer)

        opt = _compute_product_optimization(session, product, prefs, svc)
        if opt.best_for_target_qty is not None:
            if _record_snapshot_if_changed(session, product_id, opt.best_for_target_qty) is not None:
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

    return app


app = create_app()
