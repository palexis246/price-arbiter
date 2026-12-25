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
            json={"domain": "shop.example", "code": "SAVE10", "discount_type": "fixed", "discount_value": "10.00"},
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
        assert gb_resp.json()["estimated_vat"] == "2.20"
        assert gb_resp.json()["best_offer"]["domain"] == "games-island.eu"

        # Refresh skips manual_entry offers so user-verified prices are preserved
        ref = await client.post(f"/api/products/{pid}/refresh")
        assert ref.status_code == 200
        assert ref.json()["best_offer"]["total_cost"] == "11.99"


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
