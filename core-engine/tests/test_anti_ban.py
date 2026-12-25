from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from config import Settings
from scrapers.anti_ban import AntiBanRateLimiter, UnsafeURLError, validate_remote_url
from scrapers.fallback_llm import (
    ENTITY_MATCH_SYSTEM_PROMPT,
    LLMClient,
    TokenBudgetExceededError,
    get_or_create_daily_usage,
)


async def test_global_semaphore_caps_concurrency():
    active = 0
    max_seen = 0
    limiter = AntiBanRateLimiter(max_concurrent=2, min_domain_delay_sec=0.0, max_domain_delay_sec=0.0)

    async def worker(idx: int) -> None:
        nonlocal active, max_seen
        async with limiter.acquire(f"store-{idx}.example"):
            active += 1
            max_seen = max(max_seen, active)
            await asyncio.sleep(0.03)
            active -= 1

    await asyncio.gather(*(worker(i) for i in range(6)))
    assert max_seen == 2


async def test_per_domain_delay_and_backoff_do_not_starve_other_domains():
    sleeps: list[float] = []
    now_ref = [100.0]

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now_ref[0] += sec

    limiter = AntiBanRateLimiter(
        max_concurrent=1,
        min_domain_delay_sec=20.0,
        max_domain_delay_sec=20.0,
        backoff_base_sec=30.0,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now_ref[0],
    )

    async with limiter.acquire("a.example"):
        pass
    # Immediate second request on same domain triggers 20s polite delay
    async with limiter.acquire("a.example"):
        pass
    assert any(s >= 19.9 for s in sleeps)

    # 429 triggers exponential backoff increasing per consecutive failure
    d1 = await limiter.record_block("a.example", 429)
    d2 = await limiter.record_block("a.example", 403)
    assert d1 >= 30.0
    assert d2 >= 60.0

    await limiter.record_success("a.example")
    # Different domain unaffected
    sleeps_before = len(sleeps)
    async with limiter.acquire("b.example"):
        pass
    assert len(sleeps) == sleeps_before


def test_ssrf_guard_blocks_private_and_invalid_urls():
    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1:8000/health",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/secret",
        "http://192.168.1.10/",
        "https://user:pass@example.com/item",
    ):
        with pytest.raises(UnsafeURLError):
            validate_remote_url(bad, resolve_dns=False)

    assert validate_remote_url("https://93.184.216.34/product", resolve_dns=False) == "https://93.184.216.34/product"


async def test_daily_token_budget_blocks_llm_calls(session: Session):
    cfg = Settings(llm_api_key="test-key", llm_model="test-model", daily_token_budget=150)

    captured_calls: list[dict] = []

    class FakeCompletions:
        async def create(self, **kwargs):
            captured_calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"matches": []}'))],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=80, total_tokens=180, prompt_tokens_details=None),
            )

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    client = LLMClient(cfg, client=fake_openai)

    await client.match_product_entities(
        session,
        product_name="Test Product",
        identifier=None,
        candidates=[{"url": "https://example.com/p", "title": "Test", "snippet": "Buy"}],
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["messages"][0]["content"] == ENTITY_MATCH_SYSTEM_PROMPT
    assert captured_calls[0]["extra_body"] == {"reasoning_effort": "none"}
    assert captured_calls[0]["response_format"] == {"type": "json_object"}

    with pytest.raises(TokenBudgetExceededError):
        await client.match_product_entities(
            session,
            product_name="Test Product",
            identifier=None,
            candidates=[{"url": "https://example.com/p", "title": "Test", "snippet": "Buy"}],
        )

    usage = get_or_create_daily_usage(session)
    assert usage.total_tokens == 180
    assert usage.blocked_count == 1


async def test_daily_token_budget_zero_means_unlimited(session: Session):
    from scrapers.fallback_llm import has_token_budget

    cfg = Settings(llm_api_key="test-key", llm_model="test-model", daily_token_budget=0)
    assert has_token_budget(session, cfg, estimated_tokens=9_999_999) is True


def test_bot_wall_detector_catches_short_challenge_pages():
    from scrapers.base_scraper import _is_bot_wall_html

    interstitial = (
        "<html><head><title>Item</title></head>"
        "<body>Validating please wait. This site is protected by reCAPTCHA.</body></html>"
    )
    assert _is_bot_wall_html(interstitial) is True
    assert _is_bot_wall_html("<html><head><title>Sicherheitscheck</title></head><body></body></html>") is True

    normal_product = "<html><body>" + ("Great product specs. " * 40) + "Protected by reCAPTCHA.</body></html>"
    assert _is_bot_wall_html(normal_product) is False
