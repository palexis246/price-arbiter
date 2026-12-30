from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field as PydanticField, PlainSerializer, field_validator
from sqlalchemy import JSON, Boolean, Column, Index, UniqueConstraint
from sqlmodel import Field, SQLModel

from database import DecimalString

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.000001")
ZERO = Decimal("0.00")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def quantize_rate(value: Decimal) -> Decimal:
    return value.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)


def to_decimal(value: Any, default: Decimal | None = None) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid Decimal amount")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            if default is not None:
                return default
            raise ValueError("Empty string is not a valid Decimal amount")
        try:
            return Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal string: {value!r}") from exc
    if isinstance(value, float):
        return Decimal(str(value))
    if value is None and default is not None:
        return default
    raise ValueError(f"Cannot convert {type(value).__name__} to Decimal")


MoneyDecimal = Annotated[
    Decimal,
    PlainSerializer(lambda v: format(quantize_money(v), "f"), return_type=str),
]


def _money_col(*, nullable: bool = False) -> Column:
    return Column(DecimalString(), nullable=nullable)


def _money_field(default: Decimal = ZERO) -> Any:
    return Field(default=default, sa_column=Column(DecimalString(), nullable=False))


def _opt_money_field() -> Any:
    return Field(default=None, sa_column=Column(DecimalString(), nullable=True))


# ---------------------------------------------------------------------------
# SQLModel Tables
# ---------------------------------------------------------------------------


class StoreKnowledge(SQLModel, table=True):
    __tablename__ = "store_knowledge"

    domain: str = Field(primary_key=True, max_length=255)
    coupons_stackable_with_sales: bool = Field(default=False)
    free_shipping_applies_pre_discount: bool = Field(default=True)
    ships_from_country: str | None = Field(default=None, max_length=8)
    vat_included: bool = Field(default=True)
    payment_methods: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    default_courier: str | None = Field(default=None, max_length=120)
    typical_delivery_days: int | None = Field(default=None)
    notes: str = Field(default="", max_length=2000)
    updated_at: datetime = Field(default_factory=utcnow)


class UserPreferences(SQLModel, table=True):
    __tablename__ = "user_preferences"

    id: int = Field(default=1, primary_key=True)
    postal_code: str = Field(default="16121", max_length=24)
    country_code: str = Field(default="IT", max_length=8)
    target_currency: str = Field(default="EUR", max_length=8)
    require_paypal: bool = Field(default=False)
    blocked_couriers: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    blocked_domains: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    max_delivery_days: int | None = Field(default=None)
    allow_refurbished: bool = Field(default=False)
    preferred_languages: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    updated_at: datetime = Field(default_factory=utcnow)


class Product(SQLModel, table=True):
    __tablename__ = "products"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=300, index=True)
    original_query: str | None = Field(default=None, max_length=300)
    identifier: str | None = Field(default=None, max_length=64, index=True)
    category: str | None = Field(default=None, max_length=120)
    target_qty: int = Field(default=1, ge=1)
    postal_code_override: str | None = Field(default=None, max_length=24)
    country_code_override: str | None = Field(default=None, max_length=8)
    currency: str = Field(default="EUR", max_length=8)
    active: bool = Field(default=True, index=True)
    target_price: Decimal | None = _opt_money_field()
    monitoring_paused: bool = Field(default=False)
    check_interval_minutes: int | None = Field(default=None)
    next_scrape_at: datetime | None = Field(default=None)
    last_discovery_summary: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    last_discovery_at: datetime | None = Field(default=None)
    last_scraped_at: datetime | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Offer(SQLModel, table=True):
    __tablename__ = "offers"
    __table_args__ = (UniqueConstraint("product_id", "url", name="uq_offer_product_url"),)

    id: int | None = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="products.id", index=True)
    url: str = Field(max_length=1000)
    domain: str = Field(max_length=255, index=True)
    title: str = Field(default="", max_length=400)
    seller: str | None = Field(default=None, max_length=200)
    condition: str = Field(default="new", max_length=32)

    unit_price: Decimal = _money_field(ZERO)
    original_price: Decimal | None = _opt_money_field()
    currency: str = Field(default="EUR", max_length=8)
    converted_unit_price: Decimal = _money_field(ZERO)
    shipping_cost: Decimal = _money_field(ZERO)
    converted_shipping_cost: Decimal = _money_field(ZERO)
    shipping_known: bool = Field(default=False)
    shipping_destination_supported: bool | None = Field(default=None, sa_column=Column(Boolean, nullable=True))
    is_aggregate_offer: bool = Field(default=False)
    free_shipping_threshold: Decimal | None = _opt_money_field()
    free_shipping_threshold_currency: str | None = Field(default=None, max_length=8)
    estimated_vat: Decimal = _money_field(ZERO)
    estimated_duty: Decimal = _money_field(ZERO)
    estimated_handling_fee: Decimal = _money_field(ZERO)
    vat_included: bool | None = Field(default=None, sa_column=Column(Boolean, nullable=True))
    gtin: str | None = Field(default=None, max_length=64)
    mpn: str | None = Field(default=None, max_length=64)
    promo_hints: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    variant_flag: str | None = Field(default=None, max_length=64)

    ships_from_country: str | None = Field(default=None, max_length=8)
    courier: str | None = Field(default=None, max_length=120)
    delivery_days: int | None = Field(default=None)
    payment_methods: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    in_stock: bool = Field(default=True)
    on_sale: bool = Field(default=False)
    extraction_method: str = Field(default="discovery", max_length=64)
    discovery_source: str = Field(default="discovery", max_length=120)
    last_error: str | None = Field(default=None, max_length=500)
    last_checked_at: datetime | None = Field(default=None)
    price_last_verified_at: datetime | None = Field(default=None)
    etag: str | None = Field(default=None, max_length=128)
    last_modified_header: str | None = Field(default=None, max_length=120)
    needs_browser: bool = Field(default=False)
    updated_at: datetime = Field(default_factory=utcnow)


class Coupon(SQLModel, table=True):
    __tablename__ = "coupons"

    id: int | None = Field(default=None, primary_key=True)
    product_id: int | None = Field(default=None, foreign_key="products.id", index=True)
    domain: str = Field(max_length=255, index=True)
    code: str = Field(max_length=80)
    discount_type: str = Field(default="fixed", max_length=32)  # fixed | percent | free_shipping
    discount_value: Decimal = _money_field(ZERO)
    currency: str = Field(default="EUR", max_length=8)
    min_order_amount: Decimal = _money_field(ZERO)
    max_discount_amount: Decimal | None = _opt_money_field()
    applies_to_shipping: bool = Field(default=False)
    stackable: bool = Field(default=False)
    stackable_with_sales: bool | None = Field(default=None)
    min_qty: int = Field(default=1, ge=1)
    expires_at: datetime | None = Field(default=None)
    verified: bool = Field(default=False)
    source: str = Field(default="manual", max_length=120)
    created_at: datetime = Field(default_factory=utcnow)


class PriceSnapshot(SQLModel, table=True):
    __tablename__ = "price_snapshots"

    id: int | None = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="products.id", index=True)
    offer_id: int | None = Field(default=None, foreign_key="offers.id")
    domain: str = Field(max_length=255, index=True)
    unit_price: Decimal = _money_field(ZERO)
    shipping_cost: Decimal = _money_field(ZERO)
    estimated_taxes: Decimal = _money_field(ZERO)
    discount_total: Decimal = _money_field(ZERO)
    total_cost: Decimal = _money_field(ZERO)
    effective_unit_cost: Decimal = _money_field(ZERO)
    quantity: int = Field(default=1, ge=1)
    applied_coupons: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    currency: str = Field(default="EUR", max_length=8)
    recorded_at: datetime = Field(default_factory=utcnow, index=True)


class OfferPriceSnapshot(SQLModel, table=True):
    """Per-offer price history so alerts never compare different stores as one series."""

    __tablename__ = "offer_price_snapshots"
    __table_args__ = (Index("ix_offer_price_offer_time", "offer_id", "recorded_at"),)

    id: int | None = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="products.id", index=True)
    offer_id: int | None = Field(default=None, foreign_key="offers.id", index=True)
    domain: str = Field(max_length=255, index=True)
    item_unit_price: Decimal = _money_field(ZERO)
    landed_unit_cost: Decimal = _money_field(ZERO)
    shipping_cost: Decimal = _money_field(ZERO)
    shipping_known: bool = Field(default=False)
    total_cost: Decimal = _money_field(ZERO)
    currency: str = Field(default="EUR", max_length=8)
    recorded_at: datetime = Field(default_factory=utcnow, index=True)


class ProductDossier(SQLModel, table=True):
    __tablename__ = "product_dossiers"

    id: int | None = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="products.id", unique=True, index=True)
    summary: str = Field(default="")
    key_specs: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    pros: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    cons_and_known_issues: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    buying_verdict: str = Field(default="")
    sources: list[dict[str, str]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    chunks_indexed: int = Field(default=0)
    generated_by_model: str = Field(default="", max_length=120)
    token_count: int = Field(default=0)
    updated_at: datetime = Field(default_factory=utcnow)


class AlertLog(SQLModel, table=True):
    __tablename__ = "alert_logs"

    id: int | None = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="products.id", index=True)
    domain: str = Field(max_length=255, index=True)
    offer_url: str = Field(default="", max_length=1000)
    triggered_price: Decimal = _money_field(ZERO)
    baseline_avg_30d: Decimal | None = _opt_money_field()
    historical_low: Decimal | None = _opt_money_field()
    discount_percent: Decimal = _money_field(ZERO)
    savings_amount: Decimal = _money_field(ZERO)
    reason: str = Field(default="", max_length=200)
    notified_telegram: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class DailyTokenUsage(SQLModel, table=True):
    __tablename__ = "daily_token_usage"

    usage_date: str = Field(primary_key=True, max_length=16)  # YYYY-MM-DD (UTC)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    cached_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    request_count: int = Field(default=0)
    blocked_count: int = Field(default=0)
    updated_at: datetime = Field(default_factory=utcnow)


class ExchangeRate(SQLModel, table=True):
    __tablename__ = "exchange_rates"

    pair: str = Field(primary_key=True, max_length=16)  # e.g. USD->EUR
    rate: Decimal = _money_field(Decimal("1.0"))
    source: str = Field(default="fallback", max_length=64)
    updated_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Pydantic v2 Request / Response Schemas
# ---------------------------------------------------------------------------


def _opt_non_negative_decimal(value: Any) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    dec = to_decimal(value)
    if dec < ZERO:
        raise ValueError("Amount must be non-negative")
    return dec


class ProductCreateRequest(BaseModel):
    name: str = PydanticField(min_length=2, max_length=1000)
    identifier: str | None = PydanticField(default=None, max_length=64)
    url: str | None = PydanticField(default=None, max_length=1000)
    category: str | None = PydanticField(default=None, max_length=120)
    target_price: Decimal | None = None
    target_qty: int = PydanticField(default=1, ge=1, le=100)
    postal_code_override: str | None = PydanticField(default=None, max_length=24)
    country_code_override: str | None = PydanticField(default=None, max_length=8)
    auto_discover: bool = True

    @field_validator("target_price", mode="before")
    @classmethod
    def _target_dec(cls, value: Any) -> Decimal | None:
        return _opt_non_negative_decimal(value)

    @field_validator("country_code_override")
    @classmethod
    def _upper_cc(cls, value: str | None) -> str | None:
        return value.strip().upper() if value and value.strip() else None

    @field_validator("postal_code_override")
    @classmethod
    def _strip_pc(cls, value: str | None) -> str | None:
        return value.strip() if value and value.strip() else None


class ProductUpdateRequest(BaseModel):
    target_price: Decimal | None = None
    target_qty: int | None = PydanticField(default=None, ge=1, le=100)
    postal_code_override: str | None = PydanticField(default=None, max_length=24)
    country_code_override: str | None = PydanticField(default=None, max_length=8)
    check_interval_minutes: int | None = PydanticField(default=None, ge=15, le=10080)
    monitoring_paused: bool | None = None

    @field_validator("target_price", mode="before")
    @classmethod
    def _target_dec(cls, value: Any) -> Decimal | None:
        return _opt_non_negative_decimal(value)

    @field_validator("country_code_override")
    @classmethod
    def _upper_cc(cls, value: str | None) -> str | None:
        return value.strip().upper() if value and value.strip() else None

    @field_validator("postal_code_override")
    @classmethod
    def _strip_pc(cls, value: str | None) -> str | None:
        return value.strip() if value and value.strip() else None


class StoreRuleUpdateRequest(BaseModel):
    coupons_stackable_with_sales: bool | None = None
    free_shipping_applies_pre_discount: bool | None = None
    ships_from_country: str | None = PydanticField(default=None, max_length=8)
    vat_included: bool | None = None
    payment_methods: list[str] | None = None
    default_courier: str | None = PydanticField(default=None, max_length=120)
    typical_delivery_days: int | None = PydanticField(default=None, ge=0, le=180)
    notes: str | None = PydanticField(default=None, max_length=2000)

    @field_validator("ships_from_country")
    @classmethod
    def _upper_country(cls, value: str | None) -> str | None:
        return value.strip().upper() if value and value.strip() else None


class StoreRuleImportItem(StoreRuleUpdateRequest):
    domain: str = PydanticField(min_length=3, max_length=255)


class PreferencesUpdateRequest(BaseModel):
    postal_code: str | None = PydanticField(default=None, max_length=24)
    country_code: str | None = PydanticField(default=None, max_length=8)
    target_currency: str | None = PydanticField(default=None, max_length=8)
    require_paypal: bool | None = None
    blocked_couriers: list[str] | None = None
    blocked_domains: list[str] | None = None
    max_delivery_days: int | None = PydanticField(default=None, ge=0, le=180)
    allow_refurbished: bool | None = None
    preferred_languages: list[str] | None = None

    @field_validator("country_code", "target_currency")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        return value.strip().upper() if value and value.strip() else None

    @field_validator("preferred_languages")
    @classmethod
    def _upper_langs(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return list(dict.fromkeys(str(v).strip().upper() for v in value if str(v).strip()))


class CouponCreateRequest(BaseModel):
    product_id: int | None = None
    domain: str = PydanticField(min_length=3, max_length=255)
    code: str = PydanticField(min_length=1, max_length=80)
    discount_type: Literal["fixed", "percent", "free_shipping"] = "fixed"
    discount_value: Decimal = Decimal("0.00")
    currency: str = "EUR"
    min_order_amount: Decimal = Decimal("0.00")
    max_discount_amount: Decimal | None = None
    applies_to_shipping: bool = False
    stackable: bool = False
    stackable_with_sales: bool | None = None
    min_qty: int = PydanticField(default=1, ge=1)
    expires_at: datetime | None = None
    verified: bool = False
    source: str = "manual"

    @field_validator("expires_at")
    @classmethod
    def _aware_expires(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("discount_value", "min_order_amount", "max_discount_amount", mode="before")
    @classmethod
    def _dec(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return to_decimal(value)

    @field_validator("domain")
    @classmethod
    def _norm_domain(cls, value: str) -> str:
        d = value.strip().lower()
        if d.startswith("www."):
            d = d[4:]
        return d

    @field_validator("currency")
    @classmethod
    def _upper_cur(cls, value: str) -> str:
        return value.strip().upper()


class CouponUpdateRequest(BaseModel):
    verified: bool | None = None
    discount_type: Literal["fixed", "percent", "free_shipping"] | None = None
    discount_value: Decimal | None = None
    stackable: bool | None = None

    @field_validator("discount_value", mode="before")
    @classmethod
    def _dec_opt(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return to_decimal(value)


class ManualOfferRequest(BaseModel):
    url: str = PydanticField(min_length=8, max_length=1000)


class ManualOfferPriceRequest(BaseModel):
    url: str = PydanticField(min_length=8, max_length=1000)
    unit_price: Decimal
    shipping_cost: Decimal = Decimal("0.00")
    shipping_known: bool = True
    currency: str = "EUR"
    in_stock: bool = True
    on_sale: bool = False
    condition: str = "new"
    title: str | None = PydanticField(default=None, max_length=400)
    gtin: str | None = PydanticField(default=None, max_length=64)
    mpn: str | None = PydanticField(default=None, max_length=64)
    seller: str | None = PydanticField(default=None, max_length=200)
    shipping_destination_supported: bool | None = None
    ships_from_country: str | None = PydanticField(default=None, max_length=8)

    @field_validator("unit_price", "shipping_cost", mode="before")
    @classmethod
    def _dec_amount(cls, value: Any) -> Decimal:
        return to_decimal(value)

    @field_validator("unit_price")
    @classmethod
    def _positive_price(cls, value: Decimal) -> Decimal:
        if value <= ZERO:
            raise ValueError("unit_price must be greater than zero")
        return value

    @field_validator("shipping_cost")
    @classmethod
    def _non_negative_shipping(cls, value: Decimal) -> Decimal:
        if value < ZERO:
            raise ValueError("shipping_cost cannot be negative")
        return value

    @field_validator("currency")
    @classmethod
    def _upper_currency(cls, value: str) -> str:
        return value.strip().upper() or "EUR"

    @field_validator("ships_from_country")
    @classmethod
    def _upper_origin(cls, value: str | None) -> str | None:
        return value.strip().upper() if value and value.strip() else None


class DossierSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    summary: str = ""
    key_specs: dict[str, str] = PydanticField(default_factory=dict)
    pros: list[str] = PydanticField(default_factory=list)
    cons_and_known_issues: list[str] = PydanticField(default_factory=list)
    buying_verdict: str = ""


class OptimizationCandidate(BaseModel):
    offer_id: int | None = None
    domain: str
    url: str
    title: str
    seller: str | None = None
    quantity: int
    unit_price: MoneyDecimal
    raw_unit_price: MoneyDecimal | None = None
    raw_currency: str | None = None
    ships_from_country: str | None = None
    goods_subtotal: MoneyDecimal
    discount_total: MoneyDecimal
    shipping_cost: MoneyDecimal
    shipping_known: bool = False
    estimated_vat: MoneyDecimal
    estimated_duty: MoneyDecimal
    estimated_handling_fee: MoneyDecimal = ZERO
    customs_note: str = ""
    total_cost_complete: bool = True
    total_cost: MoneyDecimal
    effective_unit_cost: MoneyDecimal
    net_item_unit_cost: MoneyDecimal = ZERO
    goods_discount: MoneyDecimal = ZERO
    gtin_verified: bool = False
    cost_basis: str = "landed"
    discovery_source: str = "discovery"
    free_shipping_threshold: MoneyDecimal | None = None
    currency: str = "EUR"
    applied_coupons: list[str] = PydanticField(default_factory=list)
    free_shipping_applied: bool = False
    on_sale: bool = False
    courier: str | None = None
    delivery_days: int | None = None
    payment_methods: list[str] = PydanticField(default_factory=list)
    condition: str = "new"
    variant_flag: str | None = None
    detected_language: str | None = None
    confidence_tier: str = "unverified"
    confidence_label: str = "Unverified"
    is_stale: bool = False
    is_cross_customs_ship_unknown: bool = False
    notes: list[str] = PydanticField(default_factory=list)


class OptimizationResult(BaseModel):
    product_id: int | None = None
    target_qty: int
    currency: str
    best_for_target_qty: OptimizationCandidate | None = None
    best_unit_deal: OptimizationCandidate | None = None
    candidates: list[OptimizationCandidate] = PydanticField(default_factory=list)
    excluded_offers: dict[str, list[str]] = PydanticField(default_factory=dict)


class AlertEvaluation(BaseModel):
    should_alert: bool
    reason: str
    triggered_price: MoneyDecimal
    baseline_avg_30d: MoneyDecimal | None = None
    historical_low: MoneyDecimal | None = None
    discount_percent: MoneyDecimal = ZERO
    savings_amount: MoneyDecimal = ZERO
    is_historical_low: bool = False
    target_price: MoneyDecimal | None = None
    shipping_known: bool = True
    domain: str = ""
    offer_url: str = ""
    currency: str = "EUR"


class AskResponse(BaseModel):
    product_id: int
    question: str
    answer: str
    sources: list[dict[str, Any]] = PydanticField(default_factory=list)
    used_llm: bool = False
