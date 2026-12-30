from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
    "EE": Decimal("0.24"),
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
    "RO": Decimal("0.21"),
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

# EU 2026 low-value customs reform (Council Regulation (EU) 2026/382 + nUCC Art. 20(2)):
# - EUR 150 duty relief abolished from 2026-07-01.
# - Temporary EUR 3 duty per declaration line on distance-sale consignments <= EUR 150 (2026-07-01..2028-07-01),
#   regardless of IOSS/VAT scheme. "Item" = Art. 5(78) nUCC tariff/description/origin line, not per physical piece.
# - EUR 2 Union Handling Fee (UHF) per line from 2026-11-01 on all distance-sale imports regardless of value,
#   and UHF is included in the import VAT taxable amount (official EC Guidance v5, 5 Oct 2026, sections 3.1-3.2 and 9).
EU_DUTY_EXEMPTION_EUR = Decimal("150.00")
EU_TEMP_LINE_DUTY_EUR = Decimal("3.00")
EU_UHF_PER_LINE_EUR = Decimal("2.00")
EU_TEMP_DUTY_START = date(2026, 7, 1)
EU_TEMP_DUTY_END = date(2028, 7, 1)
EU_UHF_START = date(2026, 11, 1)
DEFAULT_NON_EU_DUTY_RATE = Decimal("0.04")
UK_DUTY_EXEMPTION_EUR = Decimal("160.00")  # ~135 GBP equivalent


@dataclass(frozen=True)
class ImportCharges:
    estimated_vat: Decimal
    estimated_duty: Decimal
    customs_note: str
    handling_fee: Decimal = ZERO
    customs_incomplete: bool = False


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
    *,
    hs_lines: int = 1,
    apply_uhf: bool = True,
    as_of: date | None = None,
) -> ImportCharges:
    """Deterministic VAT/customs duty + EU handling fee estimate in EUR (pure Decimal).

    `hs_lines` counts distinct tariff/description/origin declaration lines in this parcel.
    For a single offer line (any physical quantity of the same item), `hs_lines` is 1.
    """
    origin = normalize_country(origin_country)
    dest = normalize_country(dest_country)
    ref_date = as_of or date.today()
    lines = Decimal(max(1, int(hs_lines)))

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
        vat_rate = VAT_RATES.get(dest, Decimal("0.22"))
        temp_duty_active = EU_TEMP_DUTY_START <= ref_date < EU_TEMP_DUTY_END
        uhf = (
            quantize_money(EU_UHF_PER_LINE_EUR * lines)
            if (apply_uhf and ref_date >= EU_UHF_START)
            else ZERO
        )
        low_value = goods_value_eur <= EU_DUTY_EXEMPTION_EUR
        if low_value and ref_date < EU_TEMP_DUTY_START:
            # Historical pre-reform relief window (before 1 Jul 2026) had EUR 150 duty relief.
            duty = ZERO
            vat = ZERO if vat_included else quantize_money((cif_value + duty) * vat_rate)
            return ImportCharges(vat, duty, "legacy_eu_150_duty_relief_period", handling_fee=uhf)

        if low_value and temp_duty_active:
            duty = quantize_money(EU_TEMP_LINE_DUTY_EUR * lines)
            if vat_included:
                # IOSS VAT on goods/shipping collected at checkout; VAT is still due on UHF.
                vat_on_uhf = quantize_money(uhf * vat_rate)
                return ImportCharges(
                    vat_on_uhf,
                    duty,
                    "eu_2026_fixed_3eur_duty_per_line_ioss_uhf_vat",
                    handling_fee=uhf,
                )
            vat_base = cif_value + duty + uhf
            vat = quantize_money(vat_base * vat_rate)
            return ImportCharges(
                vat,
                duty,
                "eu_2026_fixed_3eur_duty_per_line_plus_vat_uhf",
                handling_fee=uhf,
            )

        duty = quantize_money(cif_value * DEFAULT_NON_EU_DUTY_RATE)
        note = "non_eu_to_eu_ad_valorem_duty_plus_vat_uhf" if uhf > ZERO else "non_eu_to_eu_ad_valorem_duty_plus_vat"
        vat_base = cif_value + duty + uhf
        vat = quantize_money(vat_base * vat_rate)
        return ImportCharges(vat, duty, note, handling_fee=uhf)

    if dest == "GB":
        duty = quantize_money(cif_value * DEFAULT_NON_EU_DUTY_RATE) if goods_value_eur > UK_DUTY_EXEMPTION_EUR else ZERO
        vat = ZERO if (vat_included and goods_value_eur <= UK_DUTY_EXEMPTION_EUR) else quantize_money((cif_value + duty) * VAT_RATES["GB"])
        return ImportCharges(vat, duty, "cross_border_uk_estimate")

    if dest == "CH":
        vat = ZERO if vat_included else quantize_money(cif_value * VAT_RATES["CH"])
        return ImportCharges(vat, ZERO, "cross_border_ch_vat_estimate")

    if dest == "US":
        # US de minimis ($800) ended 2025-08-29 (EO 14324). Never show non-US offers as duty-free 0.00.
        return ImportCharges(
            ZERO,
            ZERO,
            "us_duty_and_sales_tax_tbd_de_minimis_ended",
            customs_incomplete=True,
        )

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
