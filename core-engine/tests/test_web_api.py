from __future__ import annotations

from decimal import Decimal

import httpx
from sqlmodel import Session

from config import Settings
from main import build_services, create_app
from models import Offer, PriceSnapshot
from scrapers.store_templates import extract_json_ld_offer, parse_price_decimal


def test_price_parsing_eu_and_us_formats():
    assert parse_price_decimal("€ 1.299,99") == Decimal("1299.99")
    assert parse_price_decimal("$1,299.99") == Decimal("1299.99")
    assert parse_price_decimal("49,90 €") == Decimal("49.90")
    assert parse_price_decimal("120") == Decimal("120.00")


def test_json_ld_offer_extraction():
    html = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@type": "Product",
      "name": "Monitor 27 4K",
      "offers": {
        "@type": "Offer",
        "price": "349.90",
        "priceCurrency": "EUR",
        "availability": "https://schema.org/InStock",
        "shippingDetails": {
          "shippingRate": {"value": "9.90", "currency": "EUR"},
          "deliveryTime": {"transitTime": {"maxValue": 3}}
        }
      }
    }
    </script>
    </head><body></body></html>
    """
    raw = extract_json_ld_offer(html, "https://store.example/monitor", "store.example")
    assert raw is not None
    assert raw.title == "Monitor 27 4K"
    assert raw.unit_price == Decimal("349.90")
    assert raw.shipping_cost == Decimal("9.90")
    assert raw.delivery_days == 3
    assert raw.in_stock is True


async def test_dashboard_and_api_end_to_end(app_instance, db_engine):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://testserver",
    ) as client:
        # Health & Dark Mode Dashboard
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        dash = await client.get("/")
        assert dash.status_code == 200
        assert "bg-slate-950" in dash.text
        assert "Price Arbiter" in dash.text

        # Preferences
        gp = await client.get("/api/preferences")
        assert gp.status_code == 200
        assert gp.json()["postal_code"] == "16121"

        up = await client.post(
            "/api/preferences",
            json={"postal_code": "20121", "country_code": "IT", "blocked_domains": ["spam.example"]},
        )
        assert up.status_code == 200
        assert up.json()["postal_code"] == "20121"
        assert up.json()["blocked_domains"] == ["spam.example"]

        # Store rule
        sr = await client.post(
            "/api/stores/shop.example/rules",
            json={
                "coupons_stackable_with_sales": True,
                "free_shipping_applies_pre_discount": False,
                "payment_methods": ["paypal", "card"],
                "notes": "Verified checkout",
            },
        )
        assert sr.status_code == 200
        assert sr.json()["coupons_stackable_with_sales"] is True

        # Track product (without background discovery in unit test)
        tp = await client.post(
            "/api/products/track",
            json={"name": "USB-C Charger 100W", "identifier": "1234567890123", "target_qty": 1, "auto_discover": False},
        )
        assert tp.status_code == 201
        pid = tp.json()["id"]

        # Seed an offer and historical snapshot directly using exact Decimal
        with Session(db_engine) as sess:
            sess.add(
                Offer(
                    product_id=pid,
                    url="https://shop.example/charger",
                    domain="shop.example",
                    title="USB-C Charger 100W",
                    unit_price=Decimal("49.99"),
                    converted_unit_price=Decimal("49.99"),
                    shipping_cost=Decimal("5.00"),
                    converted_shipping_cost=Decimal("5.00"),
                    free_shipping_threshold=Decimal("45.00"),
                    on_sale=True,
                    in_stock=True,
                )
            )
            sess.add(
                PriceSnapshot(
                    product_id=pid,
                    domain="shop.example",
                    unit_price=Decimal("60.00"),
                    total_cost=Decimal("60.00"),
                    effective_unit_cost=Decimal("60.00"),
                )
            )
            sess.commit()

        # Add coupon
        cp = await client.post(
            f"/api/products/{pid}/coupons",
            json={"domain": "shop.example", "code": "SAVE10", "discount_type": "fixed", "discount_value": "10.00", "verified": True},
        )
        assert cp.status_code == 201

        # Verify offers apply StoreKnowledge (post-discount threshold: 39.99 < 45 => shipping 5.00 applies => 44.99)
        offers_resp = await client.get(f"/api/products/{pid}/offers")
        assert offers_resp.status_code == 200
        best = offers_resp.json()["best_for_target_qty"]
        assert best["total_cost"] == "44.99"
        assert best["applied_coupons"] == ["SAVE10"]

        # Summary, history, dossier, ask, usage
        summary = await client.get("/api/products/summary")
        assert summary.status_code == 200
        assert summary.json()["count"] == 1

        history = await client.get(f"/api/products/{pid}/history")
        assert history.status_code == 200
        assert len(history.json()["points"]) == 1

        dossier = await client.get(f"/api/products/{pid}/dossier")
        assert dossier.status_code == 200
        assert dossier.json()["exists"] is False

        ask = await client.get(f"/api/products/{pid}/ask", params={"q": "wattage"})
        assert ask.status_code == 200
        assert ask.json()["used_llm"] is False

        usage = await client.get("/api/usage")
        assert usage.status_code == 200
        assert usage.json()["budget"] == 1000

        # HTMX partials
        part_grid = await client.get("/partials/products")
        assert part_grid.status_code == 200
        assert "USB-C Charger 100W" in part_grid.text

        part_detail = await client.get(f"/partials/products/{pid}/detail")
        assert part_detail.status_code == 200
        assert "44.99" in part_detail.text

        # Delete
        dl = await client.delete(f"/api/products/{pid}")
        assert dl.status_code == 200
        assert dl.json()["deleted"] is True


async def test_manual_offer_price_endpoint_and_preservation(app_instance):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://testserver",
    ) as client:
        tp = await client.post(
            "/api/products/track",
            json={"name": "Deck Box", "target_qty": 1, "auto_discover": False},
        )
        assert tp.status_code == 201
        pid = tp.json()["id"]

        # EU manual entry (zero import VAT)
        eu_resp = await client.post(
            f"/api/products/{pid}/offers/manual",
            json={
                "url": "https://games-island.eu/deck-box",
                "unit_price": "11.99",
                "shipping_cost": "0.00",
                "currency": "EUR",
                "title": "Deck Box EU",
            },
        )
        assert eu_resp.status_code == 201
        assert eu_resp.json()["converted_unit_price"] == "11.99"
        assert eu_resp.json()["estimated_vat"] == "0.00"
        assert eu_resp.json()["ships_from_country"] == "EU"
        assert eu_resp.json()["extraction_method"] == "manual_entry"

        # Non-EU manual entry (22% IT VAT estimated conservatively)
        gb_resp = await client.post(
            f"/api/products/{pid}/offers/manual",
            json={
                "url": "https://shop.co.uk/deck-box",
                "unit_price": "10.00",
                "shipping_cost": "0.00",
                "currency": "EUR",
            },
        )
        assert gb_resp.status_code == 201
        assert gb_resp.json()["ships_from_country"] == "GB"
        assert gb_resp.json()["estimated_vat"] == "3.30"  # 22% on 10 + 3 duty + 2 UHF
        assert gb_resp.json()["best_offer"]["domain"] == "games-island.eu"

        # Refresh skips manual_entry offers so user-verified prices are preserved
        ref = await client.post(f"/api/products/{pid}/refresh")
        assert ref.status_code == 200
        assert ref.json()["best_offer"]["total_cost"] == "11.99"

        # Manual entry immediately creates a PriceSnapshot and deduplicates identical repeats within 10 min
        hist = await client.get(f"/api/products/{pid}/history")
        assert hist.status_code == 200
        assert len(hist.json()["points"]) == 1
        assert hist.json()["points"][0]["domain"] == "games-island.eu"
        assert hist.json()["points"][0]["total_cost"] == "11.99"

        # Repeating identical manual offer does not duplicate snapshot
        eu_repeat = await client.post(
            f"/api/products/{pid}/offers/manual",
            json={
                "url": "https://games-island.eu/deck-box",
                "unit_price": "11.99",
                "shipping_cost": "0.00",
                "currency": "EUR",
            },
        )
        assert eu_repeat.status_code == 201
        hist2 = await client.get(f"/api/products/{pid}/history")
        assert len(hist2.json()["points"]) == 1

        # Detail partial renders KPI cards, tabs, Chart.js canvases, and coupons
        dash = await client.get("/")
        assert dash.status_code == 200
        assert "settings-drawer" in dash.text
        assert "track-options" in dash.text

        detail = await client.get(f"/partials/products/{pid}/detail", params={"days": 90})
        assert detail.status_code == 200
        assert f"price-chart-{pid}" in detail.text
        assert f"breakdown-chart-{pid}" in detail.text
        assert "Offers &amp; Coupons" in detail.text
        assert "11.99" in detail.text

        # Delete offer & coupon endpoints (+ 404 checks)
        offer_id = eu_resp.json()["id"]
        assert (await client.delete(f"/api/products/{pid}/offers/99999")).status_code == 404
        del_off = await client.delete(f"/api/products/{pid}/offers/{offer_id}")
        assert del_off.status_code == 200
        assert del_off.json()["deleted"] is True

        cp = await client.post(
            f"/api/products/{pid}/coupons",
            json={"domain": "shop.co.uk", "code": "DROP5", "discount_type": "fixed", "discount_value": "5.00"},
        )
        assert cp.status_code == 201
        cid = cp.json()["id"]
        assert (await client.delete("/api/coupons/99999")).status_code == 404
        del_cp = await client.delete(f"/api/coupons/{cid}")
        assert del_cp.status_code == 200
        assert del_cp.json()["deleted"] is True


async def test_refresh_lock_and_concurrent_scraping(app_instance, db_engine):
    import asyncio
    from main import refresh_product_pipeline

    services = app_instance.state.services
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://testserver",
    ) as client:
        tp = await client.post(
            "/api/products/track",
            json={"name": "Concurrent Item", "target_qty": 1, "auto_discover": False},
        )
        assert tp.status_code == 201
        pid = tp.json()["id"]

    with Session(db_engine) as sess:
        sess.add(Offer(product_id=pid, url="https://a.example/item", domain="a.example", currency="EUR"))
        sess.add(Offer(product_id=pid, url="https://b.example/item", domain="b.example", currency="EUR"))
        sess.commit()

    # Verify already_running guard when lock is held
    lock = services.refresh_locks.setdefault(pid, asyncio.Lock())
    async with lock:
        locked_res = await refresh_product_pipeline(services, pid)
        assert locked_res["status"] == "already_running"

    # Verify concurrent scrape uses isolated sessions and updates all offers
    async def _fake_scrape(offer, *, session, postal_code, country_code, target_currency, html_override=None, product_name=""):
        await asyncio.sleep(0.02)
        offer.unit_price = Decimal("25.00") if offer.domain == "a.example" else Decimal("19.50")
        offer.converted_unit_price = offer.unit_price
        offer.extraction_method = "json_ld"
        session.add(offer)
        session.commit()
        session.refresh(offer)
        return offer

    orig_scrape = services.scraper.scrape_offer
    services.scraper.scrape_offer = _fake_scrape
    try:
        res = await refresh_product_pipeline(services, pid)
    finally:
        services.scraper.scrape_offer = orig_scrape

    assert res["status"] == "completed"
    assert res["offers_checked"] == 2
    assert res["best_offer"]["domain"] == "b.example"
    assert res["best_offer"]["total_cost"] == "19.50"


async def test_store_rule_delete_background_refresh_and_decimal_multi_unit_tip(app_instance, db_engine):
    import asyncio
    from main import refresh_product_pipeline

    services = app_instance.state.services
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://testserver",
    ) as client:
        # Delete store rule 404 -> create -> delete 200
        assert (await client.delete("/api/stores/missing.example/rules")).status_code == 404
        cr = await client.post("/api/stores/rule.example/rules", json={"ships_from_country": "DE", "vat_included": True})
        assert cr.status_code == 200
        dr = await client.delete("/api/stores/rule.example/rules")
        assert dr.status_code == 200
        assert dr.json()["deleted"] is True

        # Track product and seed offer where qty=2 drops effective unit cost from "10.00" to "9.99"
        # (catches string comparison bug where "9.99" < "10.00" evaluates to False)
        tp = await client.post(
            "/api/products/track",
            json={"name": "Decimal Tip Item", "target_qty": 1, "auto_discover": False},
        )
        assert tp.status_code == 201
        pid = tp.json()["id"]

        with Session(db_engine) as sess:
            sess.add(
                Offer(
                    product_id=pid,
                    url="https://tip.example/item",
                    domain="tip.example",
                    unit_price=Decimal("9.99"),
                    converted_unit_price=Decimal("9.99"),
                    shipping_cost=Decimal("0.01"),
                    converted_shipping_cost=Decimal("0.01"),
                    free_shipping_threshold=Decimal("15.00"),
                    in_stock=True,
                )
            )
            sess.commit()

        summary = await client.get("/api/products/summary")
        assert summary.status_code == 200
        prod = next(p for p in summary.json()["products"] if p["id"] == pid)
        assert prod["best_offer"]["effective_unit_cost"] == "10.00"
        assert prod["multi_unit_tip"] is not None
        assert prod["multi_unit_tip"]["quantity"] == 2
        assert prod["multi_unit_tip"]["effective_unit_cost"] == "9.99"

        grid = await client.get("/partials/products")
        assert grid.status_code == 200
        # API exposes the tip; card banner stays clean and only appears for >=5% unit savings.
        assert prod["multi_unit_tip"]["effective_unit_cost"] == "9.99"
        assert "Buy 2 to drop unit cost to 9.99" not in grid.text

        # Tab query preserves active tab on HTMX reload
        detail = await client.get(f"/partials/products/{pid}/detail", params={"tab": "offers"})
        assert detail.status_code == 200
        assert f'id="tab-offers-{pid}" class="tab-pane active' in detail.text

        # Background refresh queues cleanly and returns immediately
        async def _noop_scrape(offer, *, session, postal_code, country_code, target_currency, html_override=None, product_name=""):
            offer.last_checked_at = offer.updated_at
            session.add(offer)
            session.commit()
            return offer

        orig_scrape = services.scraper.scrape_offer
        services.scraper.scrape_offer = _noop_scrape
        try:
            bg = await client.post(f"/api/products/{pid}/refresh", params={"background": "true"})
            assert bg.status_code == 200
            assert bg.json()["status"] == "queued"
        finally:
            services.scraper.scrape_offer = orig_scrape

    # 20-offer concurrent refresh completes cleanly without pool exhaustion
    with Session(db_engine) as sess:
        for i in range(20):
            sess.add(
                Offer(
                    product_id=pid,
                    url=f"https://bulk-{i}.example/item",
                    domain=f"bulk-{i}.example",
                    currency="EUR",
                )
            )
        sess.commit()

    async def _fast_scrape(offer, *, session, postal_code, country_code, target_currency, html_override=None, product_name=""):
        await asyncio.sleep(0.01)
        offer.unit_price = Decimal("15.00")
        offer.converted_unit_price = Decimal("15.00")
        session.add(offer)
        session.commit()
        return offer

    services.scraper.scrape_offer = _fast_scrape
    try:
        res = await refresh_product_pipeline(services, pid)
    finally:
        services.scraper.scrape_offer = orig_scrape

    assert res["status"] == "completed"
    assert res["offers_checked"] == 21


async def test_optional_api_key_guard():
    cfg = Settings(api_key="top-secret-key", database_path=":memory:", enable_scheduler=False)
    app = create_app(settings=cfg, services=build_services(cfg))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/api/preferences")).status_code == 401
        assert (await client.get("/api/preferences", headers={"X-API-Key": "wrong"})).status_code == 401
        assert (await client.get("/api/preferences", headers={"X-API-Key": "top-secret-key"})).status_code == 200
        assert (await client.get("/api/preferences", headers={"Authorization": "Bearer top-secret-key"})).status_code == 200
