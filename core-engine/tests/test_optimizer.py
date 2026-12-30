from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from engine.currency import compute_cross_rate, estimate_import_charges
from engine.optimizer import optimize_offers
from models import Coupon, Offer, StoreKnowledge, UserPreferences


def _prefs(**kwargs) -> UserPreferences:
    defaults = {
        "id": 1,
        "postal_code": "16121",
        "country_code": "IT",
        "target_currency": "EUR",
        "require_paypal": False,
        "blocked_couriers": [],
        "blocked_domains": [],
        "max_delivery_days": None,
        "allow_refurbished": False,
    }
    defaults.update(kwargs)
    return UserPreferences(**defaults)


def test_decimal_precision_exact():
    offer = Offer(
        id=1,
        product_id=1,
        url="https://shop-a.example/item",
        domain="shop-a.example",
        unit_price=Decimal("0.10"),
        converted_unit_price=Decimal("0.10"),
        shipping_cost=Decimal("0.20"),
        converted_shipping_cost=Decimal("0.20"),
        in_stock=True,
    )
    result = optimize_offers([offer], [], {}, _prefs(), target_qty=1, max_extra_qty=0)
    best = result.best_for_target_qty
    assert best is not None
    assert best.total_cost == Decimal("0.30")
    assert isinstance(best.total_cost, Decimal)


def test_sale_coupon_blocking_respects_store_knowledge():
    now = datetime(2026, 6, 1, 12, 0, 0)
    offer = Offer(
        id=1,
        product_id=1,
        url="https://alpha.example/p1",
        domain="alpha.example",
        unit_price=Decimal("100.00"),
        converted_unit_price=Decimal("100.00"),
        shipping_cost=Decimal("5.00"),
        converted_shipping_cost=Decimal("5.00"),
        on_sale=True,
        in_stock=True,
    )
    coupon = Coupon(
        id=1,
        product_id=1,
        domain="alpha.example",
        code="EXTRA10",
        discount_type="percent",
        discount_value=Decimal("10"),
        verified=True,
    )

    blocked_rule = {"alpha.example": StoreKnowledge(domain="alpha.example", coupons_stackable_with_sales=False)}
    res_blocked = optimize_offers([offer], [coupon], blocked_rule, _prefs(), max_extra_qty=0, now=now)
    assert res_blocked.best_for_target_qty is not None
    assert res_blocked.best_for_target_qty.applied_coupons == []
    assert res_blocked.best_for_target_qty.total_cost == Decimal("105.00")

    allowed_rule = {"alpha.example": StoreKnowledge(domain="alpha.example", coupons_stackable_with_sales=True)}
    res_allowed = optimize_offers([offer], [coupon], allowed_rule, _prefs(), max_extra_qty=0, now=now)
    assert res_allowed.best_for_target_qty is not None
    assert res_allowed.best_for_target_qty.applied_coupons == ["EXTRA10"]
    assert res_allowed.best_for_target_qty.total_cost == Decimal("95.00")


def test_unverified_coupon_is_never_applied():
    offer = Offer(
        id=1, product_id=1, url="https://unv.example/p", domain="unv.example",
        unit_price=Decimal("100.00"), converted_unit_price=Decimal("100.00"),
        shipping_cost=Decimal("0.00"), converted_shipping_cost=Decimal("0.00"), in_stock=True,
    )
    coupon = Coupon(
        id=1, product_id=1, domain="unv.example", code="UNVER10",
        discount_type="percent", discount_value=Decimal("10"), verified=False,
    )
    res = optimize_offers([offer], [coupon], {}, _prefs(), max_extra_qty=0)
    assert res.best_for_target_qty is not None
    assert res.best_for_target_qty.total_cost == Decimal("100.00")
    assert res.best_for_target_qty.applied_coupons == []


def test_free_shipping_threshold_pre_vs_post_discount():
    offer = Offer(
        id=1,
        product_id=1,
        url="https://beta.example/item",
        domain="beta.example",
        unit_price=Decimal("60.00"),
        converted_unit_price=Decimal("60.00"),
        shipping_cost=Decimal("8.00"),
        converted_shipping_cost=Decimal("8.00"),
        free_shipping_threshold=Decimal("50.00"),
        in_stock=True,
    )
    coupon = Coupon(
        id=1,
        product_id=1,
        domain="beta.example",
        code="SAVE15",
        discount_type="fixed",
        discount_value=Decimal("15.00"),
        verified=True,
    )

    # Pre-discount: 60 >= 50 => free shipping kept (45 + 0 = 45)
    pre_rules = {"beta.example": StoreKnowledge(domain="beta.example", free_shipping_applies_pre_discount=True)}
    res_pre = optimize_offers([offer], [coupon], pre_rules, _prefs(), max_extra_qty=0)
    assert res_pre.best_for_target_qty is not None
    assert res_pre.best_for_target_qty.free_shipping_applied is True
    assert res_pre.best_for_target_qty.shipping_cost == Decimal("0.00")
    assert res_pre.best_for_target_qty.total_cost == Decimal("45.00")

    # Post-discount: 45 < 50 => shipping applies (45 + 8 = 53)
    post_rules = {"beta.example": StoreKnowledge(domain="beta.example", free_shipping_applies_pre_discount=False)}
    res_post = optimize_offers([offer], [coupon], post_rules, _prefs(), max_extra_qty=0)
    assert res_post.best_for_target_qty is not None
    assert res_post.best_for_target_qty.free_shipping_applied is False
    assert res_post.best_for_target_qty.shipping_cost == Decimal("8.00")
    assert res_post.best_for_target_qty.total_cost == Decimal("53.00")


def test_user_preferences_filtering():
    offers = [
        Offer(
            id=1, product_id=1, url="https://blocked.example/1", domain="blocked.example",
            unit_price=Decimal("10.00"), converted_unit_price=Decimal("10.00"), payment_methods=["paypal"],
        ),
        Offer(
            id=2, product_id=1, url="https://slow.example/1", domain="slow.example",
            unit_price=Decimal("20.00"), converted_unit_price=Decimal("20.00"), delivery_days=14, payment_methods=["paypal"],
        ),
        Offer(
            id=3, product_id=1, url="https://badcourier.example/1", domain="badcourier.example",
            unit_price=Decimal("25.00"), converted_unit_price=Decimal("25.00"), courier="BadPost", payment_methods=["paypal"],
        ),
        Offer(
            id=4, product_id=1, url="https://refurb.example/1", domain="refurb.example",
            unit_price=Decimal("30.00"), converted_unit_price=Decimal("30.00"), condition="refurbished", payment_methods=["paypal"],
        ),
        Offer(
            id=5, product_id=1, url="https://nopaypal.example/1", domain="nopaypal.example",
            unit_price=Decimal("35.00"), converted_unit_price=Decimal("35.00"), payment_methods=["card"],
        ),
        Offer(
            id=6, product_id=1, url="https://good.example/1", domain="good.example",
            unit_price=Decimal("50.00"), converted_unit_price=Decimal("50.00"), courier="DHL", delivery_days=3, payment_methods=["paypal", "card"],
        ),
    ]
    prefs = _prefs(
        require_paypal=True,
        blocked_domains=["blocked.example"],
        blocked_couriers=["badpost"],
        max_delivery_days=7,
        allow_refurbished=False,
    )
    res = optimize_offers(offers, [], {}, prefs, max_extra_qty=0)
    assert res.best_for_target_qty is not None
    assert res.best_for_target_qty.domain == "good.example"
    assert len(res.excluded_offers) == 5


def test_stackable_coupon_permutation_picks_best_total():
    now = datetime(2026, 6, 1, 12, 0, 0)
    offer = Offer(
        id=1,
        product_id=1,
        url="https://combo.example/item",
        domain="combo.example",
        unit_price=Decimal("200.00"),
        converted_unit_price=Decimal("200.00"),
        shipping_cost=Decimal("10.00"),
        converted_shipping_cost=Decimal("10.00"),
        in_stock=True,
    )
    coupons = [
        Coupon(
            id=1, product_id=1, domain="combo.example", code="PCT10",
            discount_type="percent", discount_value=Decimal("10"), stackable=True, verified=True,
        ),
        Coupon(
            id=2, product_id=1, domain="combo.example", code="FIX20",
            discount_type="fixed", discount_value=Decimal("20.00"), stackable=True, verified=True,
        ),
        Coupon(
            id=3, product_id=1, domain="combo.example", code="EXPIRED",
            discount_type="fixed", discount_value=Decimal("100.00"), expires_at=now - timedelta(days=1), verified=True,
        ),
    ]
    # Best order: PCT10 first (200 - 20 = 180), then FIX20 (180 - 20 = 160) + 10 ship = 170.
    res = optimize_offers([offer], coupons, {}, _prefs(), max_extra_qty=0, now=now)
    best = res.best_for_target_qty
    assert best is not None
    assert best.applied_coupons == ["PCT10", "FIX20"]
    assert best.total_cost == Decimal("170.00")


def test_multi_unit_scenario_lowers_effective_unit_cost():
    offer = Offer(
        id=1,
        product_id=1,
        url="https://bulk.example/item",
        domain="bulk.example",
        unit_price=Decimal("30.00"),
        converted_unit_price=Decimal("30.00"),
        shipping_cost=Decimal("10.00"),
        converted_shipping_cost=Decimal("10.00"),
        free_shipping_threshold=Decimal("50.00"),
        in_stock=True,
    )
    res = optimize_offers([offer], [], {}, _prefs(), target_qty=1, max_extra_qty=1)
    assert res.best_for_target_qty is not None
    assert res.best_for_target_qty.quantity == 1
    assert res.best_for_target_qty.effective_unit_cost == Decimal("40.00")
    assert res.best_unit_deal is not None
    assert res.best_unit_deal.quantity == 2
    assert res.best_unit_deal.effective_unit_cost == Decimal("30.00")


def test_currency_cross_rate_and_customs_estimates():
    rates = {"EUR": Decimal("1"), "USD": Decimal("1.10"), "GBP": Decimal("0.85")}
    usd_to_eur = compute_cross_rate("USD", "EUR", rates)
    assert usd_to_eur == Decimal("0.909091")

    eu_to_eu = estimate_import_charges(Decimal("200"), Decimal("10"), "DE", "IT", vat_included=True)
    assert eu_to_eu.estimated_vat == Decimal("0.00")
    assert eu_to_eu.estimated_duty == Decimal("0.00")

    cn_to_it = estimate_import_charges(Decimal("200"), Decimal("20"), "CN", "IT", vat_included=False)
    assert cn_to_it.estimated_duty == Decimal("8.80")
    assert cn_to_it.handling_fee == Decimal("2.00")
    assert cn_to_it.estimated_vat == Decimal("50.78")  # 22% on 200+20+8.80+2.00 UHF (EU Guidance 5 Oct 2026 sec. 9.2)


def test_unscraped_zero_price_offer_is_excluded():
    offers = [
        Offer(
            id=1,
            product_id=1,
            url="https://unscraped.example/item",
            domain="unscraped.example",
            unit_price=Decimal("0.00"),
            converted_unit_price=Decimal("0.00"),
            in_stock=True,
        ),
        Offer(
            id=2,
            product_id=1,
            url="https://real.example/item",
            domain="real.example",
            unit_price=Decimal("29.90"),
            converted_unit_price=Decimal("29.90"),
            in_stock=True,
        ),
    ]
    res = optimize_offers(offers, [], {}, _prefs(), target_qty=1, max_extra_qty=0)
    assert res.best_for_target_qty is not None
    assert res.best_for_target_qty.domain == "real.example"
    assert "https://unscraped.example/item" in res.excluded_offers
    assert "price_unavailable" in res.excluded_offers["https://unscraped.example/item"]


def test_origin_inference_deposit_detection_and_eu_queries(session):
    from config import Settings
    from discovery.global_finder import GlobalFinder
    from engine.currency import CurrencyService, infer_origin_country
    from models import Product
    from scrapers.store_templates import apply_localization_and_taxes, extract_json_ld_offer

    assert infer_origin_country("unicorncards.co.uk") == "GB"
    assert infer_origin_country("antiquestore.com.mx") == "MX"
    assert infer_origin_country("games-island.eu") == "EU"
    assert infer_origin_country("gameshop-marli.de") == "DE"

    # Deposit detection from JSON-LD description
    html = """
    <html><head><script type="application/ld+json">
    {
      "@type": "Product",
      "name": "Deck Preorder",
      "description": "Precio Final Aproximado: $440. Aparta con $100, Liquida al entregar.",
      "offers": {"@type": "Offer", "price": "100.00", "priceCurrency": "MXN"}
    }
    </script></head></html>
    """
    raw = extract_json_ld_offer(html, "https://store.com.mx/deck", "store.com.mx")
    assert raw is not None
    assert raw.is_deposit is True

    deposit_offer = Offer(
        id=1,
        product_id=1,
        url="https://store.com.mx/deck",
        domain="store.com.mx",
        unit_price=Decimal("4.69"),
        converted_unit_price=Decimal("4.69"),
        condition="deposit",
        in_stock=True,
    )
    res = optimize_offers([deposit_offer], [], {}, _prefs(), max_extra_qty=0)
    assert res.best_for_target_qty is None
    assert "partial_deposit_listing" in res.excluded_offers["https://store.com.mx/deck"]

    # Non-EU -> EU defaults conservatively to import VAT when IOSS is unconfirmed
    import asyncio

    async def _check_tax():
        fx = CurrencyService("https://invalid.example/fx")
        gb_raw = extract_json_ld_offer(
            '<script type="application/ld+json">{"@type":"Product","name":"Item","offers":{"@type":"Offer","price":"20.00","priceCurrency":"EUR"}}</script>',
            "https://shop.co.uk/item",
            "shop.co.uk",
        )
        assert gb_raw is not None
        loc = await apply_localization_and_taxes(
            gb_raw,
            session=session,
            currency_service=fx,
            target_currency="EUR",
            dest_country="IT",
        )
        assert loc["origin_country"] == "GB"
        assert loc["estimated_duty"] == Decimal("3.00")  # Regulation (EU) 2026/382: EUR 3 fixed duty line <=150 EUR
        assert loc["estimated_handling_fee"] == Decimal("2.00")  # EUR 2 UHF per line from 1 Nov 2026
        assert loc["estimated_vat"] == Decimal("5.50")  # 22% IT VAT on (20 goods + 3 duty + 2 UHF)

    asyncio.run(_check_tax())

    # EU destinations automatically search DE/FR/ES single-market stores too
    finder = GlobalFinder(Settings(llm_api_key="", llm_model=""))
    queries = finder.build_queries(Product(name="Structure Deck Hero Force"), "IT")
    assert any("kaufen preis" in q for q in queries)
    assert any("acheter prix" in q for q in queries)
    assert any("comprar precio" in q for q in queries)

    # English words ending in 'ht' (e.g. 'light', 'weight', 'right') must not flag VAT excluded
    from scrapers.store_templates import detect_store_hints

    hints = detect_store_hints("<html><body>Light weight box, right at your door tonight!</body></html>", "shop.eu")
    assert hints["vat_included"] is None

    excl_hints = detect_store_hints("<html><body>Price: 20 EUR excl. VAT</body></html>", "shop.eu")
    assert excl_hints["vat_included"] is False

    # Generic category URLs are rejected in discovery
    from discovery.global_finder import _is_candidate_url_valid

    assert _is_candidate_url_valid("https://games-island.eu/en/c/Yu-Gi-Oh", []) is False
    assert _is_candidate_url_valid("https://thecardvault.co.uk/collections/yu-gi-oh-sealed", []) is False
    assert _is_candidate_url_valid("https://gamersathart.co.uk/product-category/yugioh/", []) is False
    assert _is_candidate_url_valid("https://themanashop.ch/it/", []) is False
    assert _is_candidate_url_valid("https://tierzerogames.com/en-jp", []) is False
    assert _is_candidate_url_valid("https://games-island.eu/YuGiOh-Structure-Deck-Hero-Force-Englisch-All-Foil-Edition", []) is True

    # Currency-based origin fallback on generic .com domains
    assert infer_origin_country("cartoncitocards.com", "MXN") == "MX"
    assert infer_origin_country("shop.com", "EUR") is None

    # Failed offers expose their specific scrape error instead of generic price_unavailable
    err_offer = Offer(
        id=2,
        product_id=1,
        url="https://waf.example/item",
        domain="waf.example",
        unit_price=Decimal("0.00"),
        converted_unit_price=Decimal("0.00"),
        last_error="http_403",
        in_stock=True,
    )
    err_res = optimize_offers([err_offer], [], {}, _prefs(), max_extra_qty=0)
    assert "http_403" in err_res.excluded_offers["https://waf.example/item"]

    # Spanish deposit keywords ('anticipo' / 'liquida') in page body are detected
    carton_html = """
    <html><head><script type="application/ld+json">
    {"@type":"Product","name":"Structure Deck","offers":{"@type":"Offer","price":"150.00","priceCurrency":"MXN"}}
    </script></head><body><p>Preventa: anticipo de $150 y liquida al llegar.</p></body></html>
    """
    carton_raw = extract_json_ld_offer(carton_html, "https://carton.com/products/deck", "carton.com")
    assert carton_raw is not None
    assert carton_raw.is_deposit is True

    # Scoped Amazon DOM price and availability parsing (zero LLM tokens)
    from scrapers.store_templates import extract_meta_or_dom_offer

    amz_html = """
    <html><head><title>Deck XYZ</title></head><body>
      <div id="ppd">
        <span class="a-price"><span class="a-offscreen">21,56€</span></span>
        <div id="availability">Non disponibile.</div>
      </div>
    </body></html>
    """
    amz_raw = extract_meta_or_dom_offer(amz_html, "https://www.amazon.it/dp/B0000", "amazon.it")
    assert amz_raw is not None
    assert amz_raw.unit_price == Decimal("21.56")
    assert amz_raw.currency == "EUR"
    assert amz_raw.in_stock is False

    # CLP fallback conversion supported
    from engine.currency import FALLBACK_RATES_FROM_EUR

    assert compute_cross_rate("CLP", "EUR", FALLBACK_RATES_FROM_EUR) > Decimal("0")
