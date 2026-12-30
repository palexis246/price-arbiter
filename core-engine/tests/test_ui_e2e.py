from __future__ import annotations

import csv
import io
from datetime import timedelta
from decimal import Decimal

import httpx
from bs4 import BeautifulSoup
from sqlmodel import Session

from config import Settings
from main import build_services, create_app
from models import Offer, PriceSnapshot, utcnow


async def test_ui_e2e_rendering_csv_exports_and_store_import(app_instance, db_engine):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://testserver",
    ) as client:
        # Bulk import store rules (and enforce 200-item cap)
        too_many = [{"domain": f"s{i}.example"} for i in range(201)]
        assert (await client.post("/api/stores/import", json=too_many)).status_code == 400

        imp = await client.post(
            "/api/stores/import",
            json=[
                {
                    "domain": "eu-shop.example",
                    "ships_from_country": "EU",
                    "vat_included": True,
                    "free_shipping_applies_pre_discount": True,
                    "payment_methods": ["paypal", "card"],
                    "notes": "Verified EU checkout",
                },
                {
                    "domain": "us-shop.example",
                    "ships_from_country": "US",
                    "vat_included": False,
                    "notes": "Non-EU shop",
                },
            ],
        )
        assert imp.status_code == 200
        assert imp.json()["imported"] == 2
        assert "eu-shop.example" in imp.json()["domains"]

        # Track product
        tp = await client.post(
            "/api/products/track",
            json={"name": "Sony WH-1000XM5 Headphones", "identifier": "4548736132610", "target_qty": 1, "auto_discover": False},
        )
        assert tp.status_code == 201
        pid = tp.json()["id"]

        now = utcnow()
        with Session(db_engine) as sess:
            sess.add(
                Offer(
                    product_id=pid,
                    url="https://eu-shop.example/xm5",
                    domain="eu-shop.example",
                    title="Sony WH-1000XM5 English",
                    unit_price=Decimal("279.00"),
                    converted_unit_price=Decimal("279.00"),
                    shipping_cost=Decimal("0.00"),
                    converted_shipping_cost=Decimal("0.00"),
                    shipping_known=True,
                    ships_from_country="EU",
                    extraction_method="json_ld",
                    promo_hints=[{"code": "SAVE10", "domain": "eu-shop.example", "context": "Use code SAVE10", "verified": False}],
                    last_checked_at=now - timedelta(hours=1),
                )
            )
            sess.add(
                Offer(
                    product_id=pid,
                    url="https://us-shop.example/xm5",
                    domain="us-shop.example",
                    title="Sony WH-1000XM5",
                    unit_price=Decimal("250.00"),
                    converted_unit_price=Decimal("250.00"),
                    shipping_known=False,
                    estimated_vat=Decimal("55.00"),
                    ships_from_country="US",
                    extraction_method="llm_fallback",
                    last_checked_at=now - timedelta(hours=36),
                )
            )
            for idx, price in enumerate(["329.00", "315.00", "305.00", "295.00", "279.00"]):
                sess.add(
                    PriceSnapshot(
                        product_id=pid,
                        domain="=CMD|evil" if idx == 0 else "eu-shop.example",
                        unit_price=Decimal(price),
                        shipping_cost=Decimal("0.00"),
                        estimated_taxes=Decimal("0.00"),
                        discount_total=Decimal("0.00"),
                        total_cost=Decimal(price),
                        effective_unit_cost=Decimal(price),
                        quantity=1,
                        currency="EUR",
                        recorded_at=now - timedelta(days=(20 - idx * 4)),
                    )
                )
            sess.commit()

        # Verify coupon creation
        cp = await client.post(
            f"/api/products/{pid}/coupons",
            json={
                "domain": "eu-shop.example",
                "code": "AUDIO10",
                "discount_type": "fixed",
                "discount_value": "10.00",
                "verified": True,
            },
        )
        assert cp.status_code == 201

        # Dashboard HTML structural check
        dash_resp = await client.get("/")
        assert dash_resp.status_code == 200
        dash_soup = BeautifulSoup(dash_resp.text, "html.parser")
        assert dash_soup.select_one("#products-grid") is not None
        assert dash_soup.select_one("#settings-drawer") is not None
        assert dash_soup.select_one("svg[aria-label='Price trend sparkline']") is not None
        # Card UI stays clean: price basis and coupon are shown, verbose parser labels stay in offers detail.
        assert "incl. shipping" in dash_resp.text
        assert "View offers" in dash_resp.text
        assert "AUDIO10" in dash_resp.text

        # Detail partial tabs check
        charts_resp = await client.get(f"/partials/products/{pid}/detail", params={"tab": "charts"})
        assert charts_resp.status_code == 200
        charts_soup = BeautifulSoup(charts_resp.text, "html.parser")
        assert charts_soup.select_one(f"#price-chart-{pid}") is not None
        assert charts_soup.select_one(f"#breakdown-chart-{pid}") is not None
        assert f"/api/products/{pid}/history.csv" in charts_resp.text

        offers_resp = await client.get(f"/partials/products/{pid}/detail", params={"tab": "offers"})
        assert offers_resp.status_code == 200
        offers_text = BeautifulSoup(offers_resp.text, "html.parser").get_text(" ")
        assert "EN" in offers_text
        assert "JSON-LD + ship known" in offers_text
        assert "LLM fallback (verify)" in offers_text
        assert "TBD" in offers_text
        assert "Int'l ship + fee TBD" in offers_text
        assert "Stale >24h" in offers_text
        assert "SAVE10" in offers_text
        assert f"/api/products/{pid}/offers.csv" in offers_resp.text

        dossier_resp = await client.get(f"/partials/products/{pid}/detail", params={"tab": "dossier"})
        assert dossier_resp.status_code == 200
        assert f'id="tab-dossier-{pid}" class="tab-pane active"' in dossier_resp.text

        # CSV history export (+ spreadsheet formula-injection sanitization)
        hist_csv = await client.get(f"/api/products/{pid}/history.csv", params={"days": 30})
        assert hist_csv.status_code == 200
        assert "text/csv" in hist_csv.headers["content-type"]
        hist_rows = list(csv.DictReader(io.StringIO(hist_csv.text)))
        assert len(hist_rows) == 5
        assert hist_rows[0]["domain"] == "'=CMD|evil"
        assert hist_rows[-1]["total_cost"] == "279.00"

        # CSV offers export
        off_csv = await client.get(f"/api/products/{pid}/offers.csv")
        assert off_csv.status_code == 200
        assert "text/csv" in off_csv.headers["content-type"]
        off_rows = list(csv.DictReader(io.StringIO(off_csv.text)))
        assert len(off_rows) == 2
        by_dom = {r["domain"]: r for r in off_rows}
        assert by_dom["eu-shop.example"]["total_cost"] == "269.00"
        assert by_dom["eu-shop.example"]["shipping_known"] == "true"
        assert by_dom["eu-shop.example"]["detected_language"] == "EN"
        assert by_dom["us-shop.example"]["is_stale"] == "true"


async def test_csv_exports_and_store_import_require_api_key_when_set():
    cfg = Settings(api_key="export-secret", database_path=":memory:", enable_scheduler=False)
    app = create_app(settings=cfg, services=build_services(cfg))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/api/products/1/history.csv")).status_code == 401
        assert (await client.get("/api/products/1/offers.csv")).status_code == 401
        assert (await client.post("/api/stores/import", json=[{"domain": "a.example"}])).status_code == 401
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["search_providers"] == ["searxng"]
