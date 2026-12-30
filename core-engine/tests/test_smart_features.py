from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlmodel import Session, select

from config import Settings
from database import create_sqlite_engine, init_db
from discovery.normalizer import validate_numeric_gtin
from discovery.shop_catalog import ShopCatalogClient
from engine.alert_rules import evaluate_alert
from engine.currency import estimate_import_charges
from engine.monitoring import (
    compute_adaptive_interval_minutes,
    compute_buy_advice,
    compute_discount_honesty,
)
from engine.optimizer import optimize_offers
from engine.url_utils import canonicalize_url, unwrap_redirect_url
from main import _evaluate_and_notify_alerts, _record_offer_snapshots, build_services, create_app
from models import (
    AlertLog,
    Coupon,
    Offer,
    OfferPriceSnapshot,
    OptimizationCandidate,
    Product,
    StoreKnowledge,
    UserPreferences,
    utcnow,
)
from scrapers.anti_ban import RobotsPolicy, _RobotsEntry
from scrapers.store_templates import detect_variant_mismatch, extract_json_ld_offer
import urllib.robotparser


def _prefs(**kw) -> UserPreferences:
    d = {
        "id": 1, "postal_code": "16121", "country_code": "IT", "target_currency": "EUR",
        "require_paypal": False, "blocked_couriers": [], "blocked_domains": [],
        "max_delivery_days": None, "allow_refurbished": False,
    }
    d.update(kw)
    return UserPreferences(**d)


# ---------------------------------------------------------------------------
# 1. EU 2026 customs & coupon/tax math
# ---------------------------------------------------------------------------


def test_eu_2026_fixed_duty_never_scales_with_coupon():
    # Regulation (EU) 2026/382 + EC Guidance v5 (5 Oct 2026): EUR 3 duty + EUR 2 UHF per declaration line.
    offer = Offer(
        id=1, product_id=1, url="https://cn-shop.example/p", domain="cn-shop.example",
        unit_price=Decimal("100.00"), converted_unit_price=Decimal("100.00"),
        shipping_cost=Decimal("10.00"), converted_shipping_cost=Decimal("10.00"),
        shipping_known=True, ships_from_country="CN", vat_included=False, in_stock=True,
    )
    c50 = Coupon(
        id=1, product_id=1, domain="cn-shop.example", code="HALF50",
        discount_type="percent", discount_value=Decimal("50"), verified=True,
    )
    res = optimize_offers([offer], [c50], {}, _prefs(), max_extra_qty=0, dest_country="IT")
    best = res.best_for_target_qty
    assert best is not None
    assert best.estimated_duty == Decimal("3.00")  # fixed per line, NOT scaled by 50% coupon
    assert best.estimated_handling_fee == Decimal("2.00")
    assert best.estimated_vat == Decimal("14.30")  # 22% on (50 goods + 10 ship + 3 duty + 2 UHF)
    assert best.total_cost == Decimal("79.30")


def test_100pct_goods_coupon_still_pays_shipping_and_vat_on_shipping():
    offer = Offer(
        id=1, product_id=1, url="https://cn2.example/p", domain="cn2.example",
        unit_price=Decimal("80.00"), converted_unit_price=Decimal("80.00"),
        shipping_cost=Decimal("10.00"), converted_shipping_cost=Decimal("10.00"),
        shipping_known=True, ships_from_country="CN", vat_included=False, in_stock=True,
    )
    c100 = Coupon(
        id=1, product_id=1, domain="cn2.example", code="FREE100",
        discount_type="percent", discount_value=Decimal("100"), verified=True,
    )
    res = optimize_offers([offer], [c100], {}, _prefs(), max_extra_qty=0, dest_country="IT")
    best = res.best_for_target_qty
    assert best is not None
    assert best.goods_subtotal == Decimal("80.00")
    assert best.estimated_vat == Decimal("3.30")  # VAT on 0 goods + 10 ship + 3 duty + 2 UHF
    assert best.total_cost == Decimal("18.30")  # 0 goods + 10 ship + 3 duty + 2 UHF + 3.30 VAT


def test_eu_duty_per_tariff_line_not_per_physical_piece():
    # 3 identical units = 1 tariff/description/origin line (nUCC Art. 5(78)) -> one EUR 3 + EUR 2 fee.
    offer = Offer(
        id=1, product_id=1, url="https://cn3.example/p", domain="cn3.example",
        unit_price=Decimal("20.00"), converted_unit_price=Decimal("20.00"),
        shipping_cost=Decimal("0.00"), converted_shipping_cost=Decimal("0.00"),
        shipping_known=True, ships_from_country="CN", vat_included=False, in_stock=True,
    )
    res = optimize_offers([offer], [], {}, _prefs(), target_qty=3, max_extra_qty=0, dest_country="IT")
    c = res.best_for_target_qty
    assert c.quantity == 3
    assert c.estimated_duty == Decimal("3.00")
    assert c.estimated_handling_fee == Decimal("2.00")


def test_ioss_vat_included_still_charges_uhf_and_uhf_vat():
    ch = estimate_import_charges(Decimal("50"), Decimal("5"), "CN", "IT", vat_included=True, as_of=date(2026, 12, 30))
    assert ch.estimated_duty == Decimal("3.00")
    assert ch.handling_fee == Decimal("2.00")
    assert ch.estimated_vat == Decimal("0.44")  # 22% VAT due on the EUR 2 UHF
    # Pre-July 2026 date is not charged the temporary duty, verifying effective dating works.
    old = estimate_import_charges(Decimal("50"), Decimal("5"), "CN", "IT", vat_included=True, as_of=date(2026, 5, 1))
    assert old.estimated_duty == Decimal("0.00")


def test_us_destination_never_shows_fake_zero_duty_non_us_winner():
    us_domestic = Offer(
        id=1, product_id=1, url="https://us-store.example/p", domain="us-store.example",
        unit_price=Decimal("120.00"), converted_unit_price=Decimal("120.00"),
        shipping_cost=Decimal("10.00"), converted_shipping_cost=Decimal("10.00"),
        shipping_known=True, ships_from_country="US", vat_included=True, in_stock=True,
    )
    cn_offer = Offer(
        id=2, product_id=1, url="https://cn-store.example/p", domain="cn-store.example",
        unit_price=Decimal("90.00"), converted_unit_price=Decimal("90.00"),
        shipping_cost=Decimal("10.00"), converted_shipping_cost=Decimal("10.00"),
        shipping_known=True, ships_from_country="CN", vat_included=True, in_stock=True,
    )
    res = optimize_offers([us_domestic, cn_offer], [], {}, _prefs(country_code="US"), target_currency="EUR", max_extra_qty=0, dest_country="US")
    assert res.best_for_target_qty.domain == "us-store.example"
    cn_cand = next(c for c in res.candidates if c.domain == "cn-store.example")
    assert cn_cand.total_cost_complete is False
    assert "us_duty_and_sales_tax_tbd_de_minimis_ended" in cn_cand.notes


# ---------------------------------------------------------------------------
# 2. Identity matching & JSON-LD extraction accuracy
# ---------------------------------------------------------------------------


def test_gtin_edition_capacity_and_accessory_mismatch_guards():
    gtin = "4012927176450"
    assert validate_numeric_gtin(gtin) == gtin
    # Different EAN on offer -> mismatch.
    assert detect_variant_mismatch("Some Product", "Some Product", "https://s.example/p", product_identifier=gtin, offer_gtin="4548736132610") == "variant_mismatch:gtin_mismatch"
    # Explicit edition conflict All-Foil vs Standard.
    assert detect_variant_mismatch("Hero Force All-Foil Edition", "Hero Force Standard Edition", "https://s.example/p") == "variant_mismatch:edition_mismatch"
    # Storage capacity conflict.
    assert detect_variant_mismatch("Phone 15 128GB", "Phone 15 256GB", "https://s.example/p") == "variant_mismatch:capacity_mismatch"
    # Accessory 'for' main product is not the main product.
    assert detect_variant_mismatch("Sony WH-1000XM5 Headphones", "Hard Case for Sony WH-1000XM5", "https://s.example/case") == "variant_mismatch:accessory_for_product"
    # CDU / 8x decks bulk packs rejected.
    assert detect_variant_mismatch("HERO Force All-Foil Edition", "HERO Force - CDU (8x Decks)", "https://s.example/cdu") == "variant_mismatch:display_or_bundle"
    # GTIN exact match rescues a short retailer title from token-overlap false rejection.
    assert detect_variant_mismatch("Sony WH-1000XM5 Headphones", "Sony XM5", "https://s.example/p", product_identifier="4548736132610", offer_gtin="4548736132610") is None


def test_optimizer_excludes_wrong_gtin_and_prefers_complete_landed():
    offers = [
        Offer(
            id=1, product_id=1, url="https://a.example/1", domain="a.example", title="Item A",
            unit_price=Decimal("20"), converted_unit_price=Decimal("20"),
            shipping_cost=Decimal("0"), converted_shipping_cost=Decimal("0"),
            shipping_known=False, gtin="4012927176450", in_stock=True, extraction_method="json_ld",
        ),
        Offer(
            id=2, product_id=1, url="https://b.example/1", domain="b.example", title="Item B",
            unit_price=Decimal("22"), converted_unit_price=Decimal("22"),
            shipping_cost=Decimal("3"), converted_shipping_cost=Decimal("3"),
            shipping_known=True, gtin="4012927176450", in_stock=True, extraction_method="json_ld",
        ),
        Offer(
            id=3, product_id=1, url="https://c.example/1", domain="c.example", title="Wrong barcode",
            unit_price=Decimal("15"), converted_unit_price=Decimal("15"),
            shipping_cost=Decimal("0"), converted_shipping_cost=Decimal("0"),
            shipping_known=True, gtin="4548736132610", in_stock=True, extraction_method="json_ld",
        ),
    ]
    res = optimize_offers(offers, [], {}, _prefs(), target_qty=1, max_extra_qty=0, product_identifier="4012927176450", product_name="Item")
    assert "https://c.example/1" in res.excluded_offers
    assert "variant_mismatch:gtin_mismatch" in res.excluded_offers["https://c.example/1"]
    assert res.best_for_target_qty.domain == "b.example"  # complete EUR 25 beats ship-TBD EUR 20
    assert res.best_for_target_qty.gtin_verified is True


def test_free_shipping_threshold_currency_converted():
    offer = Offer(
        id=1, product_id=1, url="https://uk.example/p", domain="uk.example", title="Item",
        unit_price=Decimal("55.00"), converted_unit_price=Decimal("55.00"), currency="EUR",
        shipping_cost=Decimal("10.00"), converted_shipping_cost=Decimal("10.00"), shipping_known=True,
        free_shipping_threshold=Decimal("50.00"), free_shipping_threshold_currency="GBP", in_stock=True,
    )
    # GBP threshold 50 at 1.15 EUR/GBP = EUR 57.50 -> 55 EUR subtotal does NOT reach free shipping.
    fx = {"GBP->EUR": Decimal("1.15")}
    res = optimize_offers([offer], [], {}, _prefs(), max_extra_qty=0, fx_rates=fx)
    assert res.best_for_target_qty.shipping_cost == Decimal("10.00")
    assert res.best_for_target_qty.total_cost == Decimal("65.00")


def test_json_ld_picks_canonical_main_product_not_first_recommendation():
    html = """
    <html><head>
      <link rel="canonical" href="https://shop.example/products/sony-xm5">
      <script type="application/ld+json">
      [
        {"@type":"Product","name":"Random Accessory Case","gtin13":"4012927176450","offers":{"@type":"Offer","price":"9.99","priceCurrency":"EUR"}},
        {"@type":"Product","name":"Sony WH-1000XM5 Headphones","url":"https://shop.example/products/sony-xm5",
         "mpn":"WH1000XM5","gtin13":"4548736132610",
         "offers":{"@type":"AggregateOffer","lowPrice":"1.00","offers":[
           {"@type":"Offer","price":"329.00","priceCurrency":"EUR","availability":"https://schema.org/PreOrder","seller":{"@type":"Organization","name":"Main Store"}}
         ]}}
      ]
      </script>
    </head><body><h1>Product</h1></body></html>
    """
    raw = extract_json_ld_offer(html, "https://shop.example/products/sony-xm5", "shop.example")
    assert raw is not None
    assert raw.title == "Sony WH-1000XM5 Headphones"
    assert raw.unit_price == Decimal("329.00")  # child Offer price, never AggregateOffer lowPrice 1.00
    assert raw.in_stock is True  # PreOrder is purchasable
    assert raw.gtin == "4548736132610"
    assert raw.mpn == "WH1000XM5"  # MPN never conflated with GTIN
    assert raw.seller == "Main Store"
    assert raw.is_aggregate_offer is True


# ---------------------------------------------------------------------------
# 3. Smart monitoring algorithms & per-offer alerts
# ---------------------------------------------------------------------------


def test_adaptive_interval_reacts_to_target_volatility_and_bounds():
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    young = compute_adaptive_interval_minutes(
        base_interval_minutes=60, min_interval_minutes=30, max_interval_minutes=360,
        points=[], now=now,
    )
    assert 30 <= young[0] <= 360

    stable_pts = [(now - timedelta(days=i), Decimal("100.00")) for i in range(25, 0, -1)]
    near_target, reason = compute_adaptive_interval_minutes(
        base_interval_minutes=60, min_interval_minutes=30, max_interval_minutes=360,
        points=stable_pts, target_price=Decimal("98.00"), current_price=Decimal("100.00"), now=now,
    )
    assert reason == "near_target_price"
    assert near_target <= 60

    fixed, fixed_reason = compute_adaptive_interval_minutes(
        base_interval_minutes=60, min_interval_minutes=30, max_interval_minutes=360,
        points=[], user_fixed_interval=120, now=now,
    )
    assert fixed == 120 and fixed_reason == "user_fixed"

    flash_pts = [(now - timedelta(hours=10), Decimal("100")), (now - timedelta(hours=1), Decimal("80"))]
    flash_iv, flash_reason = compute_adaptive_interval_minutes(
        base_interval_minutes=60, min_interval_minutes=30, max_interval_minutes=360,
        points=flash_pts, now=now,
    )
    assert flash_reason == "recent_drop_lifetime_cap"
    assert flash_iv <= 120


def test_buy_advice_and_omnibus_truth():
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    pts = [(now - timedelta(days=i), Decimal("100")) for i in range(20, 1, -1)] + [(now - timedelta(days=1), Decimal("80"))]
    adv = compute_buy_advice(Decimal("80"), pts, now=now)
    assert adv["code"] == "near_low" and adv["tone"] == "good"

    fake = compute_discount_honesty(Decimal("80"), Decimal("200"), Decimal("80"), Decimal("80"), Decimal("45"))
    assert fake["status"] == "inflated_anchor"  # merchant shouts -60% off list but observed low is also 80
    real = compute_discount_honesty(Decimal("80"), Decimal("100"), Decimal("80"), Decimal("100"), Decimal("35"))
    assert real["status"] == "verified_drop" and real["real_discount_pct"] == "20.00"
    partial = compute_discount_honesty(Decimal("90"), None, Decimal("90"), Decimal("100"), Decimal("12"))
    assert "observed minimum over 12d" in partial["reference_label"]


def _cand(offer: Offer, unit_cost: str, shipping_known: bool = True) -> OptimizationCandidate:
    v = Decimal(unit_cost)
    return OptimizationCandidate(
        offer_id=offer.id, domain=offer.domain, url=offer.url, title=offer.title or "Item",
        quantity=1, unit_price=v, goods_subtotal=v, discount_total=Decimal("0"),
        shipping_cost=Decimal("0"), shipping_known=shipping_known,
        estimated_vat=Decimal("0"), estimated_duty=Decimal("0"),
        total_cost=v, effective_unit_cost=v, net_item_unit_cost=v, currency="EUR",
    )


async def test_per_offer_alerts_never_compare_different_stores(session: Session, test_settings: Settings):
    from engine.optimizer import OptimizationResult

    now = utcnow()
    product = Product(name="Test Item")
    session.add(product)
    session.commit()
    session.refresh(product)

    o1 = Offer(product_id=product.id, url="https://a.example/item-1", domain="a.example", title="Item")
    o2 = Offer(product_id=product.id, url="https://b.example/item-2", domain="b.example", title="Item")
    o3 = Offer(product_id=product.id, url="https://new.example/item-3", domain="new.example", title="Item")
    session.add(o1)
    session.add(o2)
    session.add(o3)
    session.commit()
    session.refresh(o1)
    session.refresh(o2)
    session.refresh(o3)

    # Store A history at 100 on offer 1; Store B has no own history and offers 80 (20% cheaper than A).
    for d in (12, 8, 4, 2):
        session.add(OfferPriceSnapshot(
            product_id=product.id, offer_id=o1.id, domain="a.example",
            item_unit_price=Decimal("100"), landed_unit_cost=Decimal("100"),
            shipping_known=True, total_cost=Decimal("100"), recorded_at=now - timedelta(days=d),
        ))
    session.commit()

    opt = OptimizationResult(
        product_id=product.id, target_qty=1, currency="EUR",
        candidates=[_cand(o2, "80.00"), _cand(o1, "100.00")],
    )
    ev, _notified, count = await _evaluate_and_notify_alerts(session, product, opt, test_settings)
    assert count == 0 and ev is None  # B is NOT a price drop just because A used to cost 100!

    # Now give B its own observed history at 100 -> real drop on B triggers.
    session.add(OfferPriceSnapshot(
        product_id=product.id, offer_id=o2.id, domain="b.example",
        item_unit_price=Decimal("100"), landed_unit_cost=Decimal("100"),
        shipping_known=True, total_cost=Decimal("100"), recorded_at=now - timedelta(days=3),
    ))
    session.commit()
    ev2, _n2, count2 = await _evaluate_and_notify_alerts(session, product, opt, test_settings)
    assert count2 == 1 and ev2 is not None and ev2.domain == "b.example"
    assert ev2.reason == "historical_low_drop"

    # Target price fires immediately even on a brand-new offer without baseline history.
    product.target_price = Decimal("85.00")
    session.add(product)
    session.commit()
    opt_t = OptimizationResult(product_id=product.id, target_qty=1, currency="EUR", candidates=[_cand(o3, "80.00")])
    ev3, _n3, count3 = await _evaluate_and_notify_alerts(session, product, opt_t, test_settings)
    assert count3 == 1 and ev3.reason == "target_price_reached"


# ---------------------------------------------------------------------------
# 4. URL track, PATCH target price, partial auth & robots
# ---------------------------------------------------------------------------


async def test_url_track_seed_dedup_patch_target_and_clear(app_instance, db_engine, monkeypatch):
    async def _fake_seed(offer, *, session, **kwargs):
        offer.title = "Sony WH-1000XM5 Wireless Headphones - Best Shop"
        offer.unit_price = Decimal("279.00")
        offer.converted_unit_price = Decimal("279.00")
        offer.currency = "EUR"
        offer.shipping_cost = Decimal("5.00")
        offer.converted_shipping_cost = Decimal("5.00")
        offer.shipping_known = True
        offer.gtin = "4548736132610"
        offer.extraction_method = "json_ld"
        offer.last_error = None
        offer.last_checked_at = utcnow()
        offer.price_last_verified_at = utcnow()
        session.add(offer)
        session.commit()
        session.refresh(offer)
        return offer

    app = app_instance
    services = app.state.services
    monkeypatch.setattr(services.scraper, "scrape_offer", _fake_seed)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post(
            "/api/products/track",
            json={"name": "https://shop.example/products/sony-xm5?utm_source=abc", "target_price": "250.00", "auto_discover": False},
        )
        assert r1.status_code == 201, r1.text
        d1 = r1.json()
        assert d1["seed_offer"]["unit_price"] == "279.00"
        assert d1["identifier"] == "4548736132610"
        assert d1["target_price"] == "250.00"
        assert "utm_source" not in d1["original_query"]

        # Re-tracking same link does not duplicate card.
        r2 = await client.post(
            "/api/products/track",
            json={"name": "https://shop.example/products/sony-xm5", "auto_discover": False},
        )
        assert r2.status_code == 201
        assert r2.json()["already_tracked"] is True
        assert r2.json()["id"] == d1["id"]

        pid = d1["id"]
        p1 = await client.patch(f"/api/products/{pid}", json={"target_price": "270.00"})
        assert p1.status_code == 200 and p1.json()["target_price"] == "270.00"
        p2 = await client.patch(f"/api/products/{pid}", json={"target_price": None, "monitoring_paused": True})
        assert p2.status_code == 200 and p2.json()["target_price"] is None and p2.json()["monitoring_paused"] is True

        # Deleting an offer with OfferPriceSnapshot detaches FKs cleanly without FK constraint failure.
        off_id = None
        with Session(db_engine) as s:
            off = s.exec(select(Offer).where(Offer.product_id == pid)).first()
            off_id = off.id
        # Add snapshot first via refresh-free path
        pr = await client.get(f"/api/products/{pid}/offers")
        assert pr.status_code == 200
        d = await client.delete(f"/api/products/{pid}/offers/{off_id}")
        assert d.status_code == 200


async def test_auth_guards_partials_and_html_shell_leaks_nothing():
    cfg = Settings(api_key="private-secret-key", database_path=":memory:", enable_scheduler=False)
    services = build_services(cfg)
    app = create_app(settings=cfg, services=services)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        tp = await client.post(
            "/api/products/track",
            json={"name": "Secret Vacuum Cleaner ZX900", "auto_discover": False},
            headers={"X-API-Key": "private-secret-key"},
        )
        assert tp.status_code == 201

        # Unauthenticated HTML shell must not embed product names, URLs or postal codes.
        anon_html = await client.get("/")
        assert anon_html.status_code == 200
        assert "Secret Vacuum Cleaner ZX900" not in anon_html.text
        assert "auth-banner" in anon_html.text

        assert (await client.get("/partials/products")).status_code == 401
        assert (await client.get("/partials/products", headers={"X-API-Key": "private-secret-key"})).status_code == 200
        pid = tp.json()["id"]
        assert (await client.get(f"/partials/products/{pid}/detail")).status_code == 401

        # Basic auth works for RSS readers.
        import base64

        tok = base64.b64encode(b"user:private-secret-key").decode()
        rss = await client.get("/feeds/drops.xml", headers={"Authorization": f"Basic {tok}"})
        assert rss.status_code == 200
        assert "application/rss+xml" in rss.headers["content-type"]

        health = await client.get("/health")
        assert health.status_code == 200 and "model" not in health.json()


async def test_robots_policy_respects_disallow_and_caches(monkeypatch):
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(["User-agent: *", "Disallow: /private", "Allow: /public", "Crawl-delay: 12"])
    policy = RobotsPolicy()
    calls = {"n": 0}

    async def fake_fetch(origin):
        calls["n"] += 1
        return _RobotsEntry(rp, 0.0, 86400.0, 12.0)

    monkeypatch.setattr(policy, "_fetch", fake_fetch)
    ok_pub, delay = await policy.check("https://robots-test.example/public/item")
    ok_priv, _ = await policy.check("https://robots-test.example/private/item")
    assert ok_pub is True and delay == 12.0
    assert ok_priv is False
    assert calls["n"] == 1  # cached per origin




def test_url_canonicalization_preserves_sku_and_strips_tracking():
    amz = canonicalize_url("https://www.amazon.it/dp/B09XS7JWHH?tag=foo-21&ref_=ab&pd_rd_w=xyz&linkCode=ogi")
    assert amz == "https://amazon.it/dp/B09XS7JWHH"
    sku = canonicalize_url("https://shop.example/item?ref=SKU99&utm_source=news&gclid=123")
    assert "ref=SKU99" in sku and "utm_source" not in sku and "gclid" not in sku
    unwrapped = unwrap_redirect_url("https://www.google.com/url?q=https%3A%2F%2Fshop.example%2Fproducts%2Fabc")
    assert unwrapped == "https://shop.example/products/abc"


def test_shop_catalog_filters_fuzzy_nonmatches_and_canonicalizes():
    products = [
        {
            "title": "Women's Disco Party Socks",
            "variants": [{
                "title": "Default Title", "url": "https://socks.example/products/socks?variant=111&_gsid=abc&utm_source=shopify",
                "price": {"amount": 7100, "currency": "EUR"}, "availability": {"available": True},
            }],
        },
        {
            "title": "Sony WH-1000XM5 Wireless Noise Cancelling Headphones",
            "variants": [
                {"title": "Blue", "url": "https://audio-shop.example/products/sony-xm5?variant=222&utm_medium=catalog", "price": {"amount": 24900, "currency": "EUR"}, "availability": {"available": True}},
                {"title": "Blue", "url": "https://audio-shop.example/products/sony-xm5?variant=223&utm_medium=catalog", "price": {"amount": 25900, "currency": "EUR"}, "availability": {"available": True}},
            ],
        },
    ]
    # Pure variant picker returns per-product items after variant mismatch filtering; URL canonicalized.
    items = ShopCatalogClient._extract_offers_from_products(
        products, query="Sony WH-1000XM5", product_name="Sony WH-1000XM5 Headphones", product_identifier="4548736132610", limit=25
    )
    assert len(items) == 1  # socks rejected by mismatch/title filter, 1 best variant per merchant product
    it = items[0]
    assert "_gsid" not in it["url"] and "utm_" not in it["url"]
    assert "variant=222" in it["url"]
    assert it["price_hint"] == "249.00 EUR"


async def test_llm_fallback_skipped_without_price_and_buy_signals(session):
    from scrapers.anti_ban import AntiBanRateLimiter
    from scrapers.base_scraper import OfferScraper, _looks_like_priced_product_html
    from engine.currency import CurrencyService

    class SpyLLM:
        enabled = True
        called = 0

        async def extract_offer_from_html(self, *args, **kwargs):
            self.called += 1
            return {"unit_price": "999.00"}

    spy = SpyLLM()
    scraper = OfferScraper(Settings(llm_api_key="x", llm_model="y"), AntiBanRateLimiter(), CurrencyService("https://invalid.example"), llm_client=spy)
    article_html = "<html><body><article><h2>How headphones work</h2><p>Long guide with 20 tips and speaker drivers.</p></article></body></html>"
    out = await scraper.parse_html_snapshot(article_html, "https://shop.example/blog-post", session=session, postal_code="16121", country_code="IT", target_currency="EUR")
    assert out is None and spy.called == 0

    prod_html = "<html><body><h1>Sony WH-1000XM5</h1><div class='buybox'><span>Price: EUR 299.00</span><button>Add to cart</button></div></body></html>"
    assert _looks_like_priced_product_html(prod_html) is True
    out2 = await scraper.parse_html_snapshot(prod_html, "https://shop.example/sony", session=session, postal_code="16121", country_code="IT", target_currency="EUR")
    assert spy.called == 1 and out2 is not None and out2.unit_price == Decimal("999.00")


def test_dossier_pii_stripping_and_tdm_meta_optout():
    from discovery.dossier_builder import html_allows_text_mining, strip_personal_data

    text = "Great battery life. Reviewer John wrote john.doe@mail.example or ping @techguru99 for specs: 100W USB-C."
    clean = strip_personal_data(text)
    assert "john.doe@mail.example" not in clean and "@techguru99" not in clean and "100W USB-C" in clean
    assert html_allows_text_mining(b'<html><head><meta name="robots" content="index, noai"></head></html>') is False
    assert html_allows_text_mining(b"<html><head><title>Spec review</title></head><body>Fine</body></html>") is True


def test_legacy_vat_flag_repair_only_eu_or_unknown_origin_rows():
    from database import repair_legacy_vat_flags
    engine = create_sqlite_engine(":memory:")
    init_db(engine)
    with Session(engine) as sess:
        prod = Product(name="VAT Legacy")
        sess.add(prod)
        sess.commit()
        sess.refresh(prod)
        sess.add_all([
            Offer(product_id=prod.id, url="https://eu.example/p", domain="eu.example", vat_included=False, estimated_vat=Decimal("0.00"), ships_from_country="EU"),
            Offer(product_id=prod.id, url="https://unknown.example/p", domain="unknown.example", vat_included=False, estimated_vat=Decimal("0.00"), ships_from_country=None),
            Offer(product_id=prod.id, url="https://us.example/p", domain="us.example", vat_included=False, estimated_vat=Decimal("0.00"), ships_from_country="US"),
        ])
        sess.commit()
    with engine.begin() as conn:
        repaired = repair_legacy_vat_flags(conn)
        assert repaired == 2
    with Session(engine) as sess:
        rows = {o.domain: o.vat_included for o in sess.exec(select(Offer)).all()}
        assert rows["eu.example"] is True
        assert rows["unknown.example"] is True
        assert rows["us.example"] is False


async def test_shopify_shipping_countries_detect_unsupported_destination():
    from scrapers.anti_ban import AntiBanRateLimiter
    from scrapers.base_scraper import OfferScraper
    from engine.currency import CurrencyService

    assert OfferScraper._extract_ships_to_countries({"ships_to_countries": ["nl", "DE", "bad", "IT"]}) == ["DE", "IT", "NL"]
    assert OfferScraper._extract_ships_to_countries({"ships_to_countries": []}) is None
    assert OfferScraper._extract_ships_to_countries({}) is None

    scraper = OfferScraper(Settings(llm_api_key="", llm_model=""), AntiBanRateLimiter(), CurrencyService("https://invalid.example/fx"))

    async def _fake_countries(domain: str):
        return ["AT", "BE", "DE", "NL"] if domain == "dragoncard.nl" else None

    scraper._fetch_shopify_shipping_countries = _fake_countries  # type: ignore[method-assign]
    assert await scraper._destination_shipping_supported("dragoncard.nl", "IT") is False
    assert await scraper._destination_shipping_supported("dragoncard.nl", "NL") is True
    assert await scraper._destination_shipping_supported("other.example", "IT") is None

    excluded = Offer(
        id=1, product_id=1, url="https://dragoncard.nl/p", domain="dragoncard.nl", title="Item",
        unit_price=Decimal("17.95"), converted_unit_price=Decimal("17.95"), currency="EUR",
        shipping_known=True, shipping_cost=Decimal("0.00"), shipping_destination_supported=False, in_stock=True,
    )
    ok = Offer(
        id=2, product_id=1, url="https://eu-shop.example/p", domain="eu-shop.example", title="Item",
        unit_price=Decimal("18.00"), converted_unit_price=Decimal("18.00"), currency="EUR",
        shipping_known=True, shipping_cost=Decimal("0.00"), shipping_destination_supported=True, in_stock=True,
    )
    res = optimize_offers([excluded, ok], [], {}, _prefs(), max_extra_qty=0, dest_country="IT")
    assert "https://dragoncard.nl/p" in res.excluded_offers
    assert "shipping_destination_not_supported" in res.excluded_offers["https://dragoncard.nl/p"]
    assert res.best_for_target_qty.domain == "eu-shop.example"
    assert excluded.shipping_destination_supported is False


async def test_manual_offer_accepts_destination_support_flag(app_instance):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_instance), base_url="http://testserver") as client:
        tp = await client.post("/api/products/track", json={"name": "Destination Check Item", "auto_discover": False})
        assert tp.status_code == 201
        pid = tp.json()["id"]
        resp = await client.post(
            f"/api/products/{pid}/offers/manual",
            json={
                "url": "https://blocked-shop.example/item",
                "unit_price": "19.90",
                "shipping_cost": "0.00",
                "shipping_known": True,
                "currency": "EUR",
                "shipping_destination_supported": False,
            },
        )
        assert resp.status_code == 201
        offered = await client.get(f"/api/products/{pid}/offers")
        assert offered.status_code == 200
        data = offered.json()
        assert "https://blocked-shop.example/item" in data["excluded_offers"]
        assert "shipping_destination_not_supported" in data["excluded_offers"]["https://blocked-shop.example/item"]
