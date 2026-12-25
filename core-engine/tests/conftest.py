from __future__ import annotations

import pytest
from sqlmodel import Session

from config import Settings
from database import create_sqlite_engine, init_db
from main import build_services, create_app


@pytest.fixture()
def test_settings() -> Settings:
    return Settings(
        llm_api_key="",
        llm_model="",
        daily_token_budget=1000,
        database_path=":memory:",
        default_postal_code="16121",
        default_country_code="IT",
        default_currency="EUR",
        max_concurrent_scrapes=2,
        min_domain_delay_sec=0.0,
        max_domain_delay_sec=0.0,
        min_discount_percent="15.0",
        min_price_drop_eur="5.00",
        alert_cooldown_hours=24,
        enable_scheduler=False,
        telegram_bot_token="",
        telegram_chat_id="",
        api_key="",
    )


@pytest.fixture()
def db_engine(test_settings: Settings):
    engine = create_sqlite_engine(":memory:")
    init_db(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def session(db_engine):
    with Session(db_engine) as sess:
        yield sess


@pytest.fixture()
def app_instance(test_settings: Settings, db_engine):
    services = build_services(test_settings, engine=db_engine)
    return create_app(settings=test_settings, services=services)
