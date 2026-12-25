from __future__ import annotations

import asyncio
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlmodel import Session

from config import Settings
from database import create_sqlite_engine, init_db
from discovery.global_finder import _is_candidate_url_valid, is_excluded_host, is_non_product_url
from discovery.normalizer import deterministic_normalize_name, normalize_product_name, validate_gtin
from engine.currency import CurrencyService
from engine.optimizer import optimize_offers
from models import Coupon, Offer, Product, StoreKnowledge, UserPreferences
from scrapers.anti_ban import AntiBanRateLimiter
from scrapers.base_scraper import OfferScraper
from scrapers.fallback_llm import LLMClient
from scrapers.store_templates import (
    RawOfferData,
    detect_currency,
    detect_variant_mismatch,
    extract_json_ld_offer,
    extract_meta_or_dom_offer,
    extract_promo_hints,
    extract_shipping_hint,
)


def _prefs() -> UserPreferences:
    return UserPreferences(
        id=1,
        postal_code="16121",
        country_code="IT",
        target_currency="EUR",
        require_paypal=False,
        blocked_couriers=[],
        blocked_domains=[],
        max_delivery_days=None,
        allow_refurbished=False,
    )


def test_sqlite_schema_migration_on_legacy_db(tmp_path: Path):
    db_file = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.execute(
        """
        CREATE TABLE products (
            id INTEGER PRIMARY KEY,
            name VARCHAR(300) NOT NULL,
            identifier VARCHAR(64),
            category VARCHAR(120),
            target_qty INTEGER NOT NULL DEFAULT 1,
            postal_code_override VARCHAR(24),
            country_code_override VARCHAR(8),
            currency VARCHAR(8) NOT NULL DEFAULT 'EUR',
            active BOOLEAN NOT NULL DEFAULT 1,
            last_discovery_at DATETIME,
            last_scraped_at DATETIME,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        """
    )
    con.execute(
        """
        CREATE TABLE offers (
            id INTEGER PRIMARY KEY,
            product_id INTEGER NOT NULL,
            url VARCHAR(1000) NOT NULL,
            domain VARCHAR(255) NOT NULL,
            title VARCHAR(400) NOT NULL DEFAULT '',
            seller VARCHAR(200),
            condition VARCHAR(32) NOT NULL DEFAULT 'new',
            unit_price VARCHAR(64) NOT NULL DEFAULT '0.00',
            original_price VARCHAR(64),
            currency VARCHAR(8) NOT NULL DEFAULT 'EUR',
            converted_unit_price VARCHAR(64) NOT NULL DEFAULT '0.00',
            shipping_cost VARCHAR(64) NOT NULL DEFAULT '0.00',
            converted_shipping_cost VARCHAR(64) NOT NULL DEFAULT '0.00',
            free_shipping_threshold VARCHAR(64),
            estimated_vat VARCHAR(64) NOT NULL DEFAULT '0.00',
            estimated_duty VARCHAR(64) NOT NULL DEFAULT '0.00',
            ships_from_country VARCHAR(8),
            courier VARCHAR(120),
            delivery_days INTEGER,
            payment_methods TEXT NOT NULL DEFAULT '[]',
            in_stock BOOLEAN NOT NULL DEFAULT 1,
            on_sale BOOLEAN NOT NULL DEFAULT 0,
            extraction_method VARCHAR(64) NOT NULL DEFAULT 'discovery',
            last_error VARCHAR(500),
            last_checked_at DATETIME,
            updated_at DATETIME NOT NULL
        );
        """
    )
    con.execute(
        "INSERT INTO products (id, name, created_at, updated_at) VALUES (1, 'old name', '2026-01-01', '2026-01-01')"
    )
    con.execute(
        "INSERT INTO offers (id, product_id, url, domain, updated_at) VALUES (1, 1, 'https://a.example/p', 'a.example', '2026-01-01')"
    )
    con.execute(
        """
        CREATE TABLE user_preferences (
            id INTEGER PRIMARY KEY,
            postal_code VARCHAR(24) NOT NULL DEFAULT '16121',
            country_code VARCHAR(8) NOT NULL DEFAULT 'IT',
            target_currency VARCHAR(8) NOT NULL DEFAULT 'EUR',
            require_paypal BOOLEAN NOT NULL DEFAULT 0,
            blocked_couriers TEXT NOT NULL DEFAULT '[]',
            blocked_domains TEXT NOT NULL DEFAULT '[]',
            max_delivery_days INTEGER,
            allow_refurbished BOOLEAN NOT NULL DEFAULT 0,
            updated_at DATETIME NOT NULL
        );
        """
    )
    con.execute(
        "INSERT INTO user_preferences (id, updated_at) VALUES (1, '2026-01-01')"
    )
    con.commit()
    con.close()

    engine = create_sqlite_engine(db_file)
    init_db(engine)
    # Second init must remain idempotent
    init_db(engine)

    with Session(engine) as sess:
        prod = sess.get(Product, 1)
        off = sess.get(Offer, 1)
        prefs = sess.get(UserPreferences, 1)
        assert prod is not None
        assert prod.original_query is None
        assert off is not None
        assert off.shipping_known is False
        assert off.gtin is None
        assert off.promo_hints == []
        assert off.variant_flag is None
        assert prefs is not None
        assert prefs.preferred_languages == []


def test_deterministic_and_llm_product_normalization(session):
    assert deterministic_normalize_name("buy structure deck hero force all foil price") == "Structure Deck HERO Force All Foil"
    assert deterministic_normalize_name("sony sony wh-1000xm5 usb-c 4k") == "Sony WH-1000XM5 USB-C 4K"
    assert deterministic_normalize_name("yugioh tcg structure deck hero force") == "Yu-Gi-Oh! TCG Structure Deck HERO Force"

    assert validate_gtin("4012927176443") == "4012927176443"  # valid EAN-13
    assert validate_gtin("4012927176449") is None  # bad checksum
    assert validate_gtin("WH-1000XM5") == "WH-1000XM5"  # MPN with digits
    assert validate_gtin("none") is None
    assert validate_gtin("INVALID") is None

    # Fake OpenAI-compatible client returning canonical name + valid EAN
    class _FakeCompletions:
        def __init__(self, payload: str) -> None:
            self._payload = payload

        async def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=self._payload))],
                usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            )

    good_client = LLMClient(
        Settings(llm_api_key="test", llm_model="test-model"),
        client=SimpleNamespace(
            chat=SimpleNamespace(
                completions=_FakeCompletions(
                    '{"canonical_name":"Yu-Gi-Oh! TCG Structure Deck: HERO Force (All-Foil Edition)","identifier":"4012927176443","category":"Trading Cards"}'
                )
            )
        ),
    )
    name, ident, cat = asyncio.run(
        normalize_product_name(
            session,
            good_client,
            "structure deck hero force all foil",
            sample_titles=["Yu-Gi-Oh! Structure Deck: HERO Force (All-Foil Edition)"],
        )
    )
    assert name == "Yu-Gi-Oh! TCG Structure Deck: HERO Force (All-Foil Edition)"
    assert ident == "4012927176443"
    assert cat == "Trading Cards"

    # Unrelated hallucinated rename must fall back to deterministic normalization
    bad_client = LLMClient(
        Settings(llm_api_key="test", llm_model="test-model"),
        client=SimpleNamespace(
            chat=SimpleNamespace(
                completions=_FakeCompletions(
                    '{"canonical_name":"Totally Different Toaster Oven","identifier":"12345678","category":"Kitchen"}'
                )
            )
        ),
    )
    bad_name, bad_id, _ = asyncio.run(
        normalize_product_name(session, bad_client, "structure deck hero force all foil")
    )
    assert bad_name == "Structure Deck HERO Force All Foil"
    assert bad_id is None


def test_variant_mismatch_and_aggregator_blocking():
    target = "Structure Deck HERO Force All Foil"
    assert (
        detect_variant_mismatch(
            target,
            "Yu-Gi-Oh: Hero Force Structure Deck",
            "https://www.holohorsegames.com/products/yu-gi-oh-hero-force-structure-deck-display-all-foil-edition8-decks",
        )
        == "variant_mismatch:display_or_bundle"
    )
    assert (
        detect_variant_mismatch(
            target,
            "Yu-Gi-Oh! TCG Structure Deck HERO Force (All-Foil Edition) Display (8) *Deutsche Version*",
            "https://comiccave.de/item",
        )
        == "variant_mismatch:display_or_bundle"
    )
    assert (
        detect_variant_mismatch(
            target,
            "Mazzi - Yu-Gi-Oh!",
            "https://www.cardgamecorner.com/it/prodotti/274/731/mazzi",
        )
        == "product_mismatch"
    )
    assert (
        detect_variant_mismatch(
            target,
            "Yu-Gi-Oh! - Hero Force Structure Deck All-Foil Edition",
            "https://games-island.eu/YuGiOh-Structure-Deck-Hero-Force-Englisch-All-Foil-Edition",
        )
        is None
    )
    # Explicit display search must allow display listings
    assert (
        detect_variant_mismatch(
            "Structure Deck HERO Force Display 8 Decks",
            "Yu-Gi-Oh! Structure Deck HERO Force Display (8 Decks)",
            "https://store.example/display",
        )
        is None
    )

    for bad_host in ("tcgping.com", "tcgprices.app", "idealo.it", "trovaprezzi.it", "geizhals.de"):
        assert is_excluded_host(bad_host) is True
        assert _is_candidate_url_valid(f"https://{bad_host}/product/x", []) is False

    assert is_non_product_url("https://www.cardgamecorner.com/it/prodotti/274/731/mazzi") is True
    assert is_non_product_url("https://www.cardgamecorner.com/it/prodotti/yu-gi-oh-hero-force-deck") is False


def test_currency_shipping_gtin_and_promo_hints():
    # Whole-word ISO matching must not match substrings inside normal words
    assert detect_currency("amateur edition", "shop.de", "EUR") == "EUR"
    assert detect_currency("mercado especial", "shop.com.mx", "MXN") == "MXN"
    assert detect_currency("audio gear", "shop.co.uk", "GBP") == "GBP"
    assert detect_currency("18,01 €", "amazon.de", "EUR") == "EUR"
    assert detect_currency("$18.01", "amazon.de", "EUR") == "USD"

    # DOM buy-box currency beats mismatched generic meta tag
    html_dom = """
    <html><head>
      <meta property="og:price:currency" content="USD">
      <title>Hero Force Deck</title>
    </head><body>
      <div id="ppd"><span class="a-price"><span class="a-offscreen">18,01 €</span></span></div>
      <p>Versandkosten: 4,90 €</p>
    </body></html>
    """
    raw_dom = extract_meta_or_dom_offer(html_dom, "https://www.amazon.de/dp/B0HRRV1J8B", "amazon.de")
    assert raw_dom is not None
    assert raw_dom.unit_price == Decimal("18.01")
    assert raw_dom.currency == "EUR"
    assert raw_dom.shipping_cost == Decimal("4.90")
    assert raw_dom.shipping_known is True

    # Shipping hint avoids confusing transit days with cost, handles unconditional free shipping
    ship, known, thresh = extract_shipping_hint("Delivery in 3 days. Free shipping over €50.")
    assert ship is None
    assert known is False
    assert thresh == Decimal("50.00")

    ship_free, known_free, _ = extract_shipping_hint("In stock now. Kostenloser Versand!")
    assert ship_free == Decimal("0.00")
    assert known_free is True

    # JSON-LD GTIN + unknown shipping + deposit preservation in parse_html_snapshot
    jld_html = """
    <html><head><script type="application/ld+json">
    {
      "@type": "Product",
      "name": "Hero Force Structure Deck",
      "gtin13": "4012927176443",
      "offers": {"@type": "Offer", "price": "19.99", "priceCurrency": "EUR"}
    }
    </script></head><body><p>Use code HERO10 at checkout. Save today! Code here. Promo code 2027.</p></body></html>
    """
    raw_jld = extract_json_ld_offer(jld_html, "https://store.eu/deck", "store.eu")
    assert raw_jld is not None
    assert raw_jld.gtin == "4012927176443"
    assert raw_jld.shipping_known is False
    codes = [h["code"] for h in raw_jld.promo_hints]
    assert codes == ["HERO10"]
    assert raw_jld.promo_hints[0]["verified"] is False

    # Deposit note must survive store hint merging
    dep_html = """
    <html><head><script type="application/ld+json">
    {
      "@type": "Product",
      "name": "Hero Force Deck",
      "description": "Aparta con $100",
      "offers": {"@type": "Offer", "price": "100.00", "priceCurrency": "MXN"}
    }
    </script></head><body><p>Free shipping over 1000 MXN</p></body></html>
    """
    scraper = OfferScraper(
        Settings(llm_api_key="", llm_model=""),
        AntiBanRateLimiter(),
        CurrencyService("https://invalid.example/fx"),
    )
    parsed = asyncio.run(
        scraper.parse_html_snapshot(
            dep_html,
            "https://shop.com.mx/deck",
            session=None,  # type: ignore[arg-type]
            postal_code="16121",
            country_code="IT",
            target_currency="EUR",
        )
    )
    assert parsed is not None
    assert parsed.is_deposit is True
    assert "partial_deposit_detected" in parsed.store_notes


def test_promo_hints_never_auto_applied_and_outlier_warning():
    offers = [
        Offer(
            id=1, product_id=1, url="https://a.eu/p", domain="a.eu",
            unit_price=Decimal("12.00"), converted_unit_price=Decimal("12.00"),
            shipping_known=True,
            promo_hints=[{"code": "UNVERIFIED50", "verified": False, "source": "store_page", "domain": "a.eu"}],
        ),
        Offer(
            id=2, product_id=1, url="https://b.eu/p", domain="b.eu",
            unit_price=Decimal("13.00"), converted_unit_price=Decimal("13.00"),
            shipping_known=False,
        ),
        Offer(
            id=3, product_id=1, url="https://c.eu/p", domain="c.eu",
            unit_price=Decimal("4.00"), converted_unit_price=Decimal("4.00"),
            shipping_known=False,
        ),
        Offer(
            id=4, product_id=1, url="https://d.eu/display", domain="d.eu",
            unit_price=Decimal("160.00"), converted_unit_price=Decimal("160.00"),
            variant_flag="variant_mismatch:display_or_bundle",
        ),
    ]
    res = optimize_offers(offers, [], {}, _prefs(), target_qty=1, max_extra_qty=0)
    assert "https://d.eu/display" in res.excluded_offers
    assert "variant_mismatch:display_or_bundle" in res.excluded_offers["https://d.eu/display"]

    # Median of [4, 12, 13] is 12 -> 4 < 0.40 * 12 (4.80) => warning note, still not silently hidden
    by_domain = {c.domain: c for c in res.candidates}
    assert by_domain["a.eu"].total_cost == Decimal("12.00")
    assert by_domain["a.eu"].applied_coupons == []
    assert by_domain["a.eu"].shipping_known is True
    assert "shipping_unknown" in by_domain["b.eu"].notes
    assert "price_outlier_check_variant" in by_domain["c.eu"].notes


def test_merge_store_knowledge_skips_aggregators_and_product_notes(session):
    scraper = OfferScraper(
        Settings(llm_api_key="", llm_model=""),
        AntiBanRateLimiter(),
        CurrencyService("https://invalid.example/fx"),
    )
    scraper._merge_store_knowledge(
        session,
        "tcgping.com",
        RawOfferData(url="https://tcgping.com/x", domain="tcgping.com", store_notes="free shipping detected at 50"),
    )
    assert session.get(StoreKnowledge, "tcgping.com") is None

    scraper._merge_store_knowledge(
        session,
        "clean.example",
        RawOfferData(
            url="https://clean.example/x",
            domain="clean.example",
            payment_methods=["paypal"],
            store_notes="Pre-order 137 available; free shipping detected at 79.00",
        ),
    )
    rule = session.get(StoreKnowledge, "clean.example")
    assert rule is not None
    assert "Pre-order" not in rule.notes
    assert "free shipping detected at 79.00" in rule.notes


async def test_normalize_and_coupon_patch_endpoints(app_instance, db_engine):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://testserver",
    ) as client:
        tp = await client.post(
            "/api/products/track",
            json={"name": "buy yugioh tcg hero force all foil price", "target_qty": 1, "auto_discover": False},
        )
        assert tp.status_code == 201
        data = tp.json()
        assert data["original_query"] == "buy yugioh tcg hero force all foil price"
        assert data["name"] == "Yu-Gi-Oh! TCG HERO Force All Foil"
        pid = data["id"]

        # Seed a verified offer with GTIN and an unverified promo hint
        with Session(db_engine) as sess:
            sess.add(
                Offer(
                    product_id=pid,
                    url="https://store.eu/deck",
                    domain="store.eu",
                    title="Yu-Gi-Oh! TCG HERO Force All Foil",
                    unit_price=Decimal("12.00"),
                    converted_unit_price=Decimal("12.00"),
                    shipping_known=False,
                    gtin="4012927176443",
                    promo_hints=[{"code": "SAVE5", "domain": "store.eu", "context": "Use code SAVE5", "verified": False}],
                )
            )
            sess.commit()

        norm = await client.post(f"/api/products/{pid}/normalize")
        assert norm.status_code == 200
        assert norm.json()["identifier"] == "4012927176443"

        # Manual offer without explicit shipping marks shipping_known=False
        man = await client.post(
            f"/api/products/{pid}/offers/manual",
            json={
                "url": "https://games-island.eu/deck",
                "unit_price": "11.99",
                "shipping_cost": "0.00",
                "shipping_known": False,
                "currency": "EUR",
            },
        )
        assert man.status_code == 201
        assert man.json()["shipping_known"] is False

        detail = await client.get(f"/partials/products/{pid}/detail", params={"tab": "offers"})
        assert detail.status_code == 200
        assert "SAVE5" in detail.text
        assert "not auto-applied" in detail.text
        assert "TBD" in detail.text

        # JSON /offers endpoint exposes destination and unverified promo_hints directly
        offers_json = await client.get(f"/api/products/{pid}/offers")
        assert offers_json.status_code == 200
        oj = offers_json.json()
        assert oj["destination"] == {"postal_code": "16121", "country_code": "IT"}
        assert oj["identifier"] == "4012927176443"
        assert [h["code"] for h in oj["promo_hints"]] == ["SAVE5"]
        assert oj["promo_hints"][0]["verified"] is False

        cp = await client.post(
            f"/api/products/{pid}/coupons",
            json={"domain": "store.eu", "code": "SAVE5", "discount_type": "fixed", "discount_value": "1.00", "verified": False},
        )
        assert cp.status_code == 201
        cid = cp.json()["id"]
        assert cp.json()["verified"] is False

        patched = await client.patch(f"/api/coupons/{cid}", json={"verified": True})
        assert patched.status_code == 200
        assert patched.json()["verified"] is True

        # Confirm promo hint disappears once saved as a coupon
        detail2 = await client.get(f"/partials/products/{pid}/detail", params={"tab": "offers"})
        assert "not auto-applied" not in detail2.text
        assert "Verified" in detail2.text


def test_global_finder_drilldown_and_query_cleaning(session):
    from discovery.global_finder import GlobalFinder, _build_drilldown_query, _clean_query_text

    assert _clean_query_text("Yu-Gi-Oh! Structure Deck: HERO Force (All-Foil Edition)") == (
        "Yu-Gi-Oh Structure Deck HERO Force All-Foil Edition"
    )
    # Subtracting category words isolates the distinctive product words for site: drill-down.
    assert _build_drilldown_query(
        "Yu-Gi-Oh! Structure Deck: HERO Force (All-Foil Edition)",
        "Yu-Gi-Oh! Structure Decks",
        "https://shop-a.example/Yu-Gi-Oh/Structure-Decks",
    ) == "HERO Force Foil"

    # Mock SearXNG: Round 1 returns only a category URL on shop-a.example; Round 2 drills down and finds deep URL.
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "")
        seen_queries.append(q)
        if q.startswith("site:shop-a.example"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://shop-a.example/tcg/yu-gi-oh/structure-deck-hero-force-all-foil-edition",
                            "title": "Yu-Gi-Oh! Structure Deck: HERO Force All-Foil Edition",
                            "content": "12.65 EUR",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://shop-a.example/en/c/Yu-Gi-Oh/Structure-Decks",
                        "title": "Yu-Gi-Oh! Structure Decks",
                        "content": "All Yu-Gi-Oh structure decks",
                    }
                ]
            },
        )

    prod = Product(name="Yu-Gi-Oh! Structure Deck: HERO Force (All-Foil Edition)")
    session.add(prod)
    session.commit()
    session.refresh(prod)

    finder = GlobalFinder(Settings(llm_api_key="", llm_model=""))

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await finder.discover_offers(session, prod, _prefs(), client=client)

    offers = asyncio.run(_run())
    assert any(q.startswith("site:shop-a.example") for q in seen_queries)
    assert any("structure-deck-hero-force-all-foil-edition" in o.url for o in offers)


def test_currency_origins_wrong_title_and_multilang_display_guards():
    from engine.currency import infer_origin_country

    assert infer_origin_country("collectorstore.com", "USD") == "US"
    assert infer_origin_country("popstop.co.nz", "NZD") == "NZ"
    assert infer_origin_country("elitegames.co.za", "ZAR") == "ZA"
    assert infer_origin_country("shop.co.uk", "USD") == "GB"
    assert infer_origin_country("shop.com", "EUR") is None

    target = "Yu-Gi-Oh! Structure Deck: HERO Force (All-Foil Edition)"
    # Wrong scraped title must be flagged even when the URL slug matches the product
    assert (
        detect_variant_mismatch(
            target,
            "Pokémon TCG: 30th Celebration Poster Collection",
            "https://darnim.ca/products/yu-gi-oh-structure-deck-hero-force-all-foil-edition",
        )
        == "product_mismatch"
    )
    # Spanish multi-deck ("8-mazos") and count ("8ct") displays must be caught
    assert (
        detect_variant_mismatch(
            target,
            "Hero Force Structure Deck",
            "https://www.turolgames.com/es/yu-gi-oh-tcg/135970-hero-force-8-mazos-ingles",
        )
        == "variant_mismatch:display_or_bundle"
    )
    assert (
        detect_variant_mismatch(
            target,
            "Hero Force Structure Deck",
            "https://geekculture.co.nz/product/yu-gi-oh-structure-deck-hero-force-all-foil-edition-8ct/",
        )
        == "variant_mismatch:display_or_bundle"
    )


def test_confidence_tiers_language_detection_stale_and_cross_border_warning():
    from datetime import datetime, timedelta, timezone
    from scrapers.store_templates import detect_offer_language

    assert detect_offer_language("Deck", "https://games-island.eu/Hero-Force-Deutsch-All-Foil") == "DE"
    assert detect_offer_language("Deck", "https://junksplayground.de/Hero-Force/Deutsch/Englisch") == "DE/EN"
    assert detect_offer_language("Deck", "https://amazon.es/ESPA%C3%91OL/dp/B123") == "ES"
    assert detect_offer_language("Preordine Deck", "https://mangayo.it/hero-force-ita") == "IT"
    assert detect_offer_language("Structure Deck All-Foil Edition", "https://phoenix-feather.eu/hero-force") is None

    now = datetime(2026, 12, 25, 22, 0, tzinfo=timezone.utc)
    offers = [
        Offer(
            id=1, product_id=1, url="https://us.com/p", domain="us.com",
            title="Hero Force English", unit_price=Decimal("15.00"), converted_unit_price=Decimal("15.00"),
            ships_from_country="US", shipping_known=False, extraction_method="json_ld",
            last_checked_at=now - timedelta(hours=30),
        ),
        Offer(
            id=2, product_id=1, url="https://de.de/p", domain="de.de",
            title="Hero Force Deutsch", unit_price=Decimal("18.00"), converted_unit_price=Decimal("18.00"),
            ships_from_country="DE", shipping_known=True, extraction_method="manual_entry",
            last_checked_at=now - timedelta(hours=1),
        ),
        Offer(
            id=3, product_id=1, url="https://fr.fr/p", domain="fr.fr",
            title="Hero Force Francais", unit_price=Decimal("16.00"), converted_unit_price=Decimal("16.00"),
            ships_from_country="FR", shipping_known=False, extraction_method="llm_fallback",
            last_checked_at=now - timedelta(hours=1),
        ),
    ]
    res = optimize_offers(
        offers, [], {}, _prefs(), target_qty=1, max_extra_qty=0, now=now, dest_country="IT"
    )
    by_dom = {c.domain: c for c in res.candidates}
    assert by_dom["us.com"].confidence_tier == "medium"
    assert by_dom["us.com"].is_stale is True
    assert by_dom["us.com"].is_cross_customs_ship_unknown is True
    assert "stale_offer_gt_24h" in by_dom["us.com"].notes
    assert "cross_border_shipping_and_carrier_fee_tbd" in by_dom["us.com"].notes
    assert by_dom["us.com"].detected_language == "EN"

    assert by_dom["de.de"].confidence_tier == "verified_manual"
    assert by_dom["de.de"].confidence_label == "Manual (verified)"
    assert by_dom["de.de"].is_stale is False
    assert by_dom["de.de"].is_cross_customs_ship_unknown is False

    assert by_dom["fr.fr"].confidence_tier == "low"
    assert by_dom["fr.fr"].is_cross_customs_ship_unknown is False

    # Language preference filters out explicit non-matching languages while keeping ambiguous/matching ones
    prefs_it_en = _prefs()
    prefs_it_en.preferred_languages = ["IT", "EN"]
    res_filtered = optimize_offers(
        offers, [], {}, prefs_it_en, target_qty=1, max_extra_qty=0, now=now, dest_country="IT"
    )
    assert "https://de.de/p" in res_filtered.excluded_offers
    assert "language_disallowed:DE" in res_filtered.excluded_offers["https://de.de/p"]
    assert "https://fr.fr/p" in res_filtered.excluded_offers
    assert any(c.domain == "us.com" for c in res_filtered.candidates)


async def test_search_providers_brave_serper_hybrid_and_auto_fallback():
    from discovery.global_finder import GlobalFinder

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.search.brave.com" in url:
            assert request.headers.get("X-Subscription-Token") == "brave-key"
            return httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "url": "https://brave-shop.example/item",
                                "title": "Brave Item",
                                "description": "19.99 EUR",
                            }
                        ]
                    }
                },
            )
        if "google.serper.dev" in url:
            assert request.headers.get("X-API-KEY") == "serper-key"
            return httpx.Response(
                200,
                json={
                    "organic": [
                        {
                            "link": "https://serper-shop.example/item",
                            "title": "Serper Item",
                            "snippet": "21.00 EUR",
                        },
                        {
                            "link": "https://brave-shop.example/item",
                            "title": "Duplicate",
                            "snippet": "",
                        },
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://searxng-shop.example/item",
                        "title": "SearXNG Item",
                        "content": "22.00 EUR",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)) as client:
        # Hybrid merges SearXNG + Brave + Serper and deduplicates URLs
        hybrid_cfg = Settings(
            search_provider="hybrid",
            brave_search_api_key="brave-key",
            serper_api_key="serper-key",
        )
        assert hybrid_cfg.active_search_providers == ["searxng", "brave", "serper"]
        hybrid_res = await GlobalFinder(hybrid_cfg).search_web("widget", limit=10, client=client)
        assert [r["url"] for r in hybrid_res] == [
            "https://searxng-shop.example/item",
            "https://brave-shop.example/item",
            "https://serper-shop.example/item",
        ]

        # Brave-only mode
        brave_cfg = Settings(search_provider="brave", brave_search_api_key="brave-key")
        brave_res = await GlobalFinder(brave_cfg).search_web("widget", limit=5, client=client)
        assert [r["url"] for r in brave_res] == ["https://brave-shop.example/item"]

        # Serper-only mode
        serper_cfg = Settings(search_provider="serper", serper_api_key="serper-key")
        serper_res = await GlobalFinder(serper_cfg).search_web("widget", limit=5, client=client)
        assert [r["url"] for r in serper_res] == [
            "https://serper-shop.example/item",
            "https://brave-shop.example/item",
        ]

    # Auto mode falls back to SearXNG if official API fails
    def _failing_brave(request: httpx.Request) -> httpx.Response:
        if "api.search.brave.com" in str(request.url):
            return httpx.Response(503, json={"error": "rate_limited"})
        return httpx.Response(
            200,
            json={"results": [{"url": "https://fallback.example/item", "title": "Fallback", "content": ""}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_failing_brave)) as client:
        auto_cfg = Settings(search_provider="auto", brave_search_api_key="brave-key")
        assert auto_cfg.active_search_providers == ["brave", "searxng"]
        auto_res = await GlobalFinder(auto_cfg).search_web("widget", limit=5, client=client)
        assert [r["url"] for r in auto_res] == ["https://fallback.example/item"]

    # Invalid provider string normalizes safely to auto
    assert Settings(search_provider="bogus").search_provider == "auto"
