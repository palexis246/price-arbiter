from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import httpx

from config import Settings
from engine.alert_rules import (
    compute_price_stats,
    evaluate_alert,
    send_discovery_summary_telegram,
    send_telegram_alert,
)
from models import AlertLog, OptimizationCandidate, PriceSnapshot


def _candidate(total: str, *, on_sale: bool = False, domain: str = "shop.example") -> OptimizationCandidate:
    val = Decimal(total)
    return OptimizationCandidate(
        offer_id=1,
        domain=domain,
        url=f"https://{domain}/p1",
        title="Item",
        quantity=1,
        unit_price=val,
        goods_subtotal=val,
        discount_total=Decimal("0.00"),
        shipping_cost=Decimal("0.00"),
        estimated_vat=Decimal("0.00"),
        estimated_duty=Decimal("0.00"),
        total_cost=val,
        effective_unit_cost=val,
        currency="EUR",
        on_sale=on_sale,
    )


def _snap(price: str, days_ago: int, now: datetime) -> PriceSnapshot:
    val = Decimal(price)
    return PriceSnapshot(
        product_id=1,
        domain="shop.example",
        unit_price=val,
        total_cost=val,
        effective_unit_cost=val,
        recorded_at=now - timedelta(days=days_ago),
    )


def test_real_drop_triggers_alert_and_flags_historical_low(test_settings: Settings):
    now = datetime(2026, 6, 1, 12, 0, 0)
    history = [_snap("100.00", 5, now), _snap("100.00", 12, now), _snap("95.00", 45, now)]
    stats = compute_price_stats(history, window_days=30, now=now)
    assert stats.avg_30d == Decimal("100.00")
    assert stats.historical_low == Decimal("95.00")

    ev = evaluate_alert(_candidate("80.00"), history, test_settings, now=now)
    assert ev.should_alert is True
    assert ev.is_historical_low is True
    assert ev.reason == "historical_low_drop"
    assert ev.discount_percent == Decimal("20.00")
    assert ev.savings_amount == Decimal("20.00")


def test_fake_sale_discount_is_blocked(test_settings: Settings):
    now = datetime(2026, 6, 1, 12, 0, 0)
    history = [_snap("100.00", 2, now), _snap("100.00", 10, now)]
    # Store claims item is on_sale, yet price is only 4% below real 30d average.
    ev = evaluate_alert(_candidate("96.00", on_sale=True), history, test_settings, now=now)
    assert ev.should_alert is False
    assert ev.reason == "fake_discount_blocked"


def test_cooldown_suppresses_repeat_alert_until_deeper_drop(test_settings: Settings):
    now = datetime(2026, 6, 1, 12, 0, 0)
    history = [_snap("100.00", 3, now), _snap("100.00", 10, now)]
    recent_alert = AlertLog(
        product_id=1,
        domain="shop.example",
        triggered_price=Decimal("80.00"),
        created_at=now - timedelta(hours=4),
    )

    suppressed = evaluate_alert(_candidate("79.00"), history, test_settings, last_alert=recent_alert, now=now)
    assert suppressed.should_alert is False
    assert suppressed.reason == "cooldown_active"

    # Deeper drop >= min_price_drop_eur (5.00) below previous alert breaks cooldown.
    deeper = evaluate_alert(_candidate("74.00"), history, test_settings, last_alert=recent_alert, now=now)
    assert deeper.should_alert is True


async def test_telegram_notification_optional_and_mocked():
    now = datetime(2026, 6, 1, 12, 0, 0)
    history = [_snap("100.00", 5, now)]
    cfg_off = Settings(telegram_bot_token="", telegram_chat_id="", min_discount_percent="15.0", min_price_drop_eur="5.00")
    ev = evaluate_alert(_candidate("75.00"), history, cfg_off, now=now)
    assert await send_telegram_alert(ev, "Test <Item>", cfg_off) is False

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"ok": True})

    cfg_on = Settings(telegram_bot_token="123:ABC", telegram_chat_id="999", min_discount_percent="15.0", min_price_drop_eur="5.00")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sent = await send_telegram_alert(ev, "Test <Item>", cfg_on, applied_coupons=["SAVE5"], client=client)

    assert sent is True
    assert "bot123:ABC/sendMessage" in captured["url"]
    assert "&lt;Item&gt;" in captured["body"]
    assert "SAVE5" in captured["body"]


async def test_discovery_summary_telegram_mocked():
    cfg_off = Settings(telegram_bot_token="", telegram_chat_id="")
    assert (
        await send_discovery_summary_telegram(
            product_id=1,
            product_name="Deck <Hero>",
            identifier="4012927176450",
            postal_code="16121",
            country_code="IT",
            target_qty=3,
            priced_count=3,
            total_offers=8,
            best_offer=_candidate("60.00", domain="phoenix-feather.eu"),
            blocked_urls=["https://blocked.example/item"],
            settings=cfg_off,
        )
        is False
    )

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"ok": True})

    cfg_on = Settings(telegram_bot_token="123:ABC", telegram_chat_id="999")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sent = await send_discovery_summary_telegram(
            product_id=1,
            product_name="Deck <Hero>",
            identifier="4012927176450",
            postal_code="16121",
            country_code="IT",
            target_qty=3,
            priced_count=3,
            total_offers=8,
            best_offer=_candidate("60.00", domain="phoenix-feather.eu"),
            blocked_urls=["https://blocked.example/item"],
            settings=cfg_on,
            client=client,
        )

    assert sent is True
    assert "bot123:ABC/sendMessage" in captured["url"]
    assert "Discovery Complete (#1)" in captured["body"]
    assert "&lt;Hero&gt;" in captured["body"]
    assert "4012927176450" in captured["body"]
    assert "ship TBD" in captured["body"]
    assert "https://blocked.example/item" in captured["body"]
