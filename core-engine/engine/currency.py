from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx
from sqlmodel import Session

from models import ZERO, ExchangeRate, ensure_utc, quantize_money, quantize_rate, utcnow

logger = logging.getLogger(__name__)

EU_COUNTRIES: frozenset[str] = frozenset(
    {
        "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR",
        "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL",
        "PL", "PT", "RO", "SK", "SI", "ES", "SE",
    }
)

VAT_RATES: dict[str, Decimal] = {
    "AT": Decimal("0.20"),
    "BE": Decimal("0.21"),
    "BG": Decimal("0.20"),
    "CH": Decimal("0.081"),
    "CY": Decimal("0.19"),
    "CZ": Decimal("0.21"),
    "DE": Decimal("0.19"),
    "DK": Decimal("0.25"),
    "EE": Decimal("0.22"),
    "ES": Decimal("0.21"),
    "FI": Decimal("0.255"),
    "FR": Decimal("0.20"),
    "GB": Decimal("0.20"),
    "GR": Decimal("0.24"),
    "HR": Decimal("0.25"),
    "HU": Decimal("0.27"),
    "IE": Decimal("0.23"),
    "IT": Decimal("0.22"),
    "JP": Decimal("0.10"),
    "LT": Decimal("0.21"),
    "LU": Decimal("0.17"),
    "LV": Decimal("0.21"),
    "MT": Decimal("0.18"),
    "NL": Decimal("0.21"),
    "NO": Decimal("0.25"),
    "PL": Decimal("0.23"),
    "PT": Decimal("0.23"),
    "RO": Decimal("0.19"),
    "SE": Decimal("0.25"),
    "SI": Decimal("0.22"),
    "SK": Decimal("0.23"),
    "UK": Decimal("0.20"),
    "US": Decimal("0.00"),
}

# Offline fallback rates: 1 EUR -> X foreign currency.
FALLBACK_RATES_FROM_EUR: dict[str, Decimal] = {
    "EUR": Decimal("1"),
    "USD": Decimal("1.08"),
    "GBP": Decimal("0.85"),
    "CHF": Decimal("0.94"),
    "JPY": Decimal("163.0"),
    "CAD": Decimal("1.48"),
    "AUD": Decimal("1.65"),
    "PLN": Decimal("4.28"),
    "SEK": Decimal("11.35"),
    "DKK": Decimal("7.46"),
    "CZK": Decimal("25.10"),
    "HUF": Decimal("398.0"),
    "RON": Decimal("4.97"),
    "CNY": Decimal("7.80"),
    "HKD": Decimal("8.42"),
    "KRW": Decimal("1490.0"),
    "MXN": Decimal("21.30"),
    "NOK": Decimal("11.75"),
    "CLP": Decimal("995.0"),
    "BRL": Decimal("6.15"),
    "ARS": Decimal("1150.0"),
    "COP": Decimal("4450.0"),
    "PEN": Decimal("4.05"),
    "SGD": Decimal("1.45"),
    "NZD": Decimal("1.80"),
    "TRY": Decimal("37.50"),
    "ZAR": Decimal("19.80"),
    "TWD": Decimal("35.0"),
    "THB": Decimal("37.0"),
    "MYR": Decimal("4.80"),
    "IDR": Decimal("17200.0"),
    "INR": Decimal("91.0"),
    "PHP": Decimal("63.0"),
}

DOMAIN_ORIGIN_COUNTRY: tuple[tuple[str, str], ...] = (
    (".co.uk", "GB"),
    (".uk", "GB"),
    (".com.mx", "MX"),
    (".mx", "MX"),
    (".cl", "CL"),
    (".com.br", "BR"),
    (".br", "BR"),
    (".ch", "CH"),
    (".jp", "JP"),
    (".co.jp", "JP"),
    (".cn", "CN"),
    (".hk", "HK"),
    (".kr", "KR"),
    (".ca", "CA"),
    (".com.au", "AU"),
    (".au", "AU"),
    (".nz", "NZ"),
    (".co.nz", "NZ"),
    (".za", "ZA"),
    (".co.za", "ZA"),
    (".sg", "SG"),
    (".tr", "TR"),
    (".com.tr", "TR"),
    (".tw", "TW"),
    (".th", "TH"),
    (".my", "MY"),
    (".id", "ID"),
    (".in", "IN"),
    (".ph", "PH"),
    (".us", "US"),
    (".no", "NO"),
    (".de", "DE"),
    (".it", "IT"),
    (".fr", "FR"),
    (".es", "ES"),
    (".nl", "NL"),
    (".be", "BE"),
    (".at", "AT"),
    (".pl", "PL"),
    (".pt", "PT"),
    (".se", "SE"),
    (".dk", "DK"),
    (".cz", "CZ"),
    (".ie", "IE"),
    (".fi", "FI"),
    (".gr", "GR"),
    (".hu", "HU"),
    (".ro", "RO"),
    (".eu", "EU"),
)


CURRENCY_ORIGIN_COUNTRY: dict[str, str] = {
    "USD": "US",
    "MXN": "MX",
    "CLP": "CL",
    "BRL": "BR",
    "ARS": "AR",
    "COP": "CO",
    "PEN": "PE",
    "GBP": "GB",
    "CHF": "CH",
    "JPY": "JP",
    "CAD": "CA",
    "AUD": "AU",
    "NZD": "NZ",
    "ZAR": "ZA",
    "SGD": "SG",
    "TRY": "TR",
    "TWD": "TW",
    "THB": "TH",
    "MYR": "MY",
    "IDR": "ID",
    "INR": "IN",
    "PHP": "PH",
    "CNY": "CN",
    "HKD": "HK",
    "KRW": "KR",
    "PLN": "PL",
    "SEK": "SE",
    "DKK": "DK",
    "CZK": "CZ",
    "NOK": "NO",
}


def infer_origin_country(domain: str | None, currency: str | None = None) -> str | None:
    if domain:
        dom = domain.strip().lower().rstrip(".")
        for suffix, code in DOMAIN_ORIGIN_COUNTRY:
            if dom.endswith(suffix):
                return code
    if currency:
        cur = currency.strip().upper()
        if cur in CURRENCY_ORIGIN_COUNTRY:
            return CURRENCY_ORIGIN_COUNTRY[cur]
    return None


def is_eu_area(country_code: str) -> bool:
    cc = normalize_country(country_code)
    return cc == "EU" or cc in EU_COUNTRIES

# Conservative EUR thresholds and heuristics for deterministic import estimates.
EU_DUTY_EXEMPTION_EUR = Decimal("150.00")
DEFAULT_NON_EU_DUTY_RATE = Decimal("0.04")
UK_DUTY_EXEMPTION_EUR = Decimal("160.00")  # ~135 GBP equivalent


@dataclass(frozen=True)
class ImportCharges:
    estimated_vat: Decimal
    estimated_duty: Decimal
    customs_note: str


def normalize_country(country_code: str | None) -> str:
    if not country_code:
        return ""
    cc = country_code.strip().upper()
    return "GB" if cc == "UK" else cc


def convert_amount(amount: Decimal, rate: Decimal) -> Decimal:
    return quantize_money(amount * rate)


def compute_cross_rate(from_currency: str, to_currency: str, rates_from_eur: dict[str, Decimal]) -> Decimal:
    src = from_currency.strip().upper()
    dst = to_currency.strip().upper()
    if src == dst:
        return Decimal("1")
    src_rate = rates_from_eur.get(src)
    dst_rate = rates_from_eur.get(dst)
    if not src_rate or not dst_rate or src_rate <= 0:
        raise ValueError(f"Unsupported currency pair: {src}->{dst}")
    return quantize_rate(dst_rate / src_rate)


def estimate_import_charges(
    goods_value_eur: Decimal,
    shipping_value_eur: Decimal,
    origin_country: str | None,
    dest_country: str,
    vat_included: bool = True,
) -> ImportCharges:
    """Deterministic VAT/customs duty estimate in EUR.

    Rates are intentionally conservative heuristics meant to prevent
    artificially cheap cross-border listings from beating local offers.
    """
    origin = normalize_country(origin_country)
    dest = normalize_country(dest_country)

    if not origin or not dest:
        if vat_included:
            return ImportCharges(ZERO, ZERO, "origin_unknown_assumed_tax_included")
        vat_rate = VAT_RATES.get(dest, Decimal("0.20"))
        est_vat = quantize_money((goods_value_eur + shipping_value_eur) * vat_rate)
        return ImportCharges(est_vat, ZERO, f"origin_unknown_vat_{int(vat_rate * 100)}pct")

    same_country = origin == dest
    both_eu = is_eu_area(origin) and is_eu_area(dest)

    if same_country or both_eu:
        if vat_included:
            return ImportCharges(ZERO, ZERO, "intra_area_vat_included")
        vat_rate = VAT_RATES.get(dest, Decimal("0.20"))
        est_vat = quantize_money((goods_value_eur + shipping_value_eur) * vat_rate)
        return ImportCharges(est_vat, ZERO, f"intra_area_vat_added_{int(vat_rate * 100)}pct")

    cif_value = goods_value_eur + shipping_value_eur

    if dest in EU_COUNTRIES:
        duty = ZERO
        note = "non_eu_to_eu_ioss_estimate"
        if goods_value_eur > EU_DUTY_EXEMPTION_EUR:
            duty = quantize_money(cif_value * DEFAULT_NON_EU_DUTY_RATE)
            note = "non_eu_to_eu_duty_4pct_plus_vat"
        vat = ZERO
        if not vat_included or goods_value_eur > EU_DUTY_EXEMPTION_EUR:
            vat_rate = VAT_RATES.get(dest, Decimal("0.22"))
            vat = quantize_money((cif_value + duty) * vat_rate)
        return ImportCharges(vat, duty, note)

    if dest == "GB":
        duty = quantize_money(cif_value * DEFAULT_NON_EU_DUTY_RATE) if goods_value_eur > UK_DUTY_EXEMPTION_EUR else ZERO
        vat = ZERO if (vat_included and goods_value_eur <= UK_DUTY_EXEMPTION_EUR) else quantize_money((cif_value + duty) * VAT_RATES["GB"])
        return ImportCharges(vat, duty, "cross_border_uk_estimate")

    if dest == "CH":
        vat = ZERO if vat_included else quantize_money(cif_value * VAT_RATES["CH"])
        return ImportCharges(vat, ZERO, "cross_border_ch_vat_estimate")

    if dest == "US":
        return ImportCharges(ZERO, ZERO, "cross_border_us_sales_tax_excluded")

    vat_rate = VAT_RATES.get(dest, Decimal("0.20"))
    vat = ZERO if vat_included else quantize_money(cif_value * vat_rate)
    return ImportCharges(vat, ZERO, "cross_border_generic_estimate")


class CurrencyService:
    """Fetches and caches FX rates from Frankfurter API with SQLite persistence."""

    def __init__(self, fx_api_url: str, cache_ttl_hours: int = 12) -> None:
        self.fx_api_url = fx_api_url
        self.cache_ttl = timedelta(hours=cache_ttl_hours)

    async def get_rate(
        self,
        session: Session,
        from_currency: str,
        to_currency: str,
        client: httpx.AsyncClient | None = None,
    ) -> Decimal:
        src = from_currency.strip().upper()
        dst = to_currency.strip().upper()
        if src == dst:
            return Decimal("1")

        pair = f"{src}->{dst}"
        cached = session.get(ExchangeRate, pair)
        now = utcnow()
        if cached and (now - ensure_utc(cached.updated_at)) <= self.cache_ttl:
            return cached.rate

        fetched_rates = await self._fetch_eur_rates(client=client)
        if fetched_rates:
            self._persist_eur_rates(session, fetched_rates, source="frankfurter", now=now)
            try:
                rate = compute_cross_rate(src, dst, fetched_rates)
                self._upsert_rate(session, pair, rate, source="frankfurter", now=now)
                return rate
            except ValueError:
                pass

        if cached:
            logger.warning("FX fetch unavailable; using stale cached rate for %s", pair)
            return cached.rate

        rate = compute_cross_rate(src, dst, FALLBACK_RATES_FROM_EUR)
        logger.warning("FX fetch unavailable; using static fallback rate for %s (%s)", pair, rate)
        self._upsert_rate(session, pair, rate, source="fallback", now=now)
        return rate

    def get_rate_sync(self, session: Session, from_currency: str, to_currency: str) -> Decimal:
        src = from_currency.strip().upper()
        dst = to_currency.strip().upper()
        if src == dst:
            return Decimal("1")
        pair = f"{src}->{dst}"
        cached = session.get(ExchangeRate, pair)
        if cached:
            return cached.rate
        return compute_cross_rate(src, dst, FALLBACK_RATES_FROM_EUR)

    async def _fetch_eur_rates(self, client: httpx.AsyncClient | None = None) -> dict[str, Decimal] | None:
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=10.0)
        try:
            resp = await http.get(self.fx_api_url, params={"base": "EUR"})
            resp.raise_for_status()
            payload = resp.json()
            raw_rates = payload.get("rates")
            if not isinstance(raw_rates, dict):
                return None
            rates: dict[str, Decimal] = {"EUR": Decimal("1")}
            for code, val in raw_rates.items():
                try:
                    dec = Decimal(str(val))
                    if dec > 0:
                        rates[str(code).upper()] = dec
                except (InvalidOperation, ValueError):
                    continue
            return rates
        except Exception as exc:
            logger.warning("Could not refresh FX rates from %s: %s", self.fx_api_url, exc)
            return None
        finally:
            if owns_client:
                await http.aclose()

    def _persist_eur_rates(
        self,
        session: Session,
        rates_from_eur: dict[str, Decimal],
        *,
        source: str,
        now: datetime,
    ) -> None:
        for code, rate in rates_from_eur.items():
            if code == "EUR":
                continue
            self._upsert_rate(session, f"EUR->{code}", quantize_rate(rate), source=source, now=now, commit=False)
            self._upsert_rate(session, f"{code}->EUR", quantize_rate(Decimal("1") / rate), source=source, now=now, commit=False)
        session.commit()

    def _upsert_rate(
        self,
        session: Session,
        pair: str,
        rate: Decimal,
        *,
        source: str,
        now: datetime,
        commit: bool = True,
    ) -> None:
        existing = session.get(ExchangeRate, pair)
        if existing:
            existing.rate = rate
            existing.source = source
            existing.updated_at = now
        else:
            session.add(ExchangeRate(pair=pair, rate=rate, source=source, updated_at=now))
        if commit:
            session.commit()
