from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote

from bs4 import BeautifulSoup
from sqlmodel import Session

from discovery.normalizer import validate_gtin
from engine.currency import (
    CurrencyService,
    convert_amount,
    estimate_import_charges,
    infer_origin_country,
    is_eu_area,
    normalize_country,
)
from models import ZERO, StoreKnowledge, quantize_money

logger = logging.getLogger(__name__)

# Ordered unambiguous symbols checked before ISO-3 word-boundary codes.
CURRENCY_SYMBOL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("€", "EUR"),
    ("£", "GBP"),
    ("¥", "JPY"),
    ("$", "USD"),
    ("zł", "PLN"),
)

CURRENCY_ISO_CODES: tuple[str, ...] = (
    "EUR", "USD", "GBP", "CHF", "PLN", "JPY", "CAD", "AUD", "SEK", "DKK",
    "CZK", "NOK", "CNY", "HKD", "KRW", "MXN", "CLP", "BRL", "ARS", "COP",
    "PEN", "SGD", "NZD", "TRY", "ZAR", "TWD", "THB", "MYR", "IDR", "INR", "PHP",
)

_CURRENCY_ISO_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(CURRENCY_ISO_CODES) + r")(?![A-Za-z])",
    re.IGNORECASE,
)
_CHF_FR_RE = re.compile(r"(?<![A-Za-z])fr\.\s*\d|\d\s*fr\.(?![A-Za-z])", re.IGNORECASE)

DOMAIN_DEFAULT_CURRENCY: tuple[tuple[str, str], ...] = (
    (".co.uk", "GBP"),
    (".uk", "GBP"),
    (".com.mx", "MXN"),
    (".mx", "MXN"),
    (".cl", "CLP"),
    (".com.br", "BRL"),
    (".br", "BRL"),
    (".ch", "CHF"),
    (".pl", "PLN"),
    (".se", "SEK"),
    (".dk", "DKK"),
    (".cz", "CZK"),
    (".no", "NOK"),
    (".co.jp", "JPY"),
    (".jp", "JPY"),
    (".ca", "CAD"),
    (".com.au", "AUD"),
    (".com", "USD"),
    (".it", "EUR"),
    (".de", "EUR"),
    (".fr", "EUR"),
    (".es", "EUR"),
    (".nl", "EUR"),
    (".be", "EUR"),
    (".at", "EUR"),
    (".eu", "EUR"),
)

COOKIE_ACCEPT_SELECTORS: tuple[str, ...] = (
    "#onetrust-accept-btn-handler",
    "#sp-cc-accept",
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "button[data-testid='accept-all']",
    "button[aria-label*='Accept' i]",
    "button[aria-label*='Accetta' i]",
)

POSTAL_INPUT_SELECTORS: tuple[str, ...] = (
    "input[name*='zip' i]",
    "input[name*='postal' i]",
    "input[name*='cap' i]",
    "input[id*='zip' i]",
    "input[id*='postal' i]",
    "#GLUXZipUpdateInput",
)

COUNTRY_SELECT_SELECTORS: tuple[str, ...] = (
    "select[name*='country' i]",
    "select[id*='country' i]",
)

_NUMBER_RE = re.compile(r"[-+]?\d[\d.,\s\u00a0']*")
_FREE_SHIP_RE = re.compile(
    r"(?:free shipping|free delivery|spedizione gratuita|kostenloser versand|versandkostenfrei|"
    r"livraison gratuite|env[ií]o gratis|gratis verzending)"
    r"[^0-9]{0,25}([€$£]?\s*\d[\d.,]*\s*(?:€|eur|usd|gbp|chf|pln|\$|£)?)",
    re.IGNORECASE,
)

_UNCONDITIONAL_FREE_SHIP_RE = re.compile(
    r"\b(?:free shipping|free delivery|spedizione gratuita|kostenloser versand|"
    r"versandkostenfrei|livraison gratuite|env[ií]o gratis)\b"
    r"(?!\s*(?:on\s+orders|over|above|from|starting|orders|ab|da|per\s+ordini|sopra|"
    r"oltre|d[èe]s|à\s+partir|desde|vanaf|boven|€|\$|£|\d))",
    re.IGNORECASE,
)

_EXPLICIT_SHIPPING_COST_RE = re.compile(
    r"\b(?:shipping|delivery|spedizione|versand|versandkosten|livraison|env[ií]o)"
    r"(?:\s+(?:cost|fee|costo|kosten|from|ab|da|starting\s+at|a\s+partire\s+da))?\s*[:\-]?\s*"
    r"(?:([€$£]|chf|eur|usd|gbp)\s*(\d{1,3}(?:[.,]\d{2})?)|(\d{1,3}(?:[.,]\d{2})?)\s*(€|£|\$|(?:eur|usd|gbp|chf|pln)(?![A-Za-z])))",
    re.IGNORECASE,
)

_PROMO_CODE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:use|apply|enter|promo|coupon|discount|voucher)\s+code\s*[:\-]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_-]{3,19})[\"']?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:codice\s+sconto|codice\s+promo|usa\s+il\s+codice)\s*[:\-]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_-]{3,19})[\"']?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:gutschein(?:code)?|rabattcode)\s*[:\-]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_-]{3,19})[\"']?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:code\s+promo|code\s+r[ée]duction)\s*[:\-]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_-]{3,19})[\"']?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:c[óo]digo\s+(?:de\s+)?descuento|c[óo]digo\s+promo)\s*[:\-]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9_-]{3,19})[\"']?",
        re.IGNORECASE,
    ),
)

_PROMO_STOPWORDS: frozenset[str] = frozenset(
    {
        "CODE", "CODES", "HERE", "MORE", "FREE", "NONE", "HTTP", "HTTPS", "HTML",
        "NULL", "TRUE", "FALSE", "YOUR", "THIS", "THAT", "WITH", "FROM", "ONLY",
        "SAVE", "PROMO", "COUPON", "APPLY", "ENTER", "CLICK", "BELOW", "ABOVE",
        "TODAY", "CHECKOUT", "CART", "SHOP", "STORE", "OFFER", "VALID", "ORDER",
        "EMAIL", "SIGN", "SUBSCRIBE", "INFO", "DETAILS", "TERMS", "CONDITIONS",
        "APPLIES", "REQUIRED", "DISCOUNT", "VOUCHER", "GUTSCHEIN", "RABATT",
        "SCONTO", "CODICE", "REMISE", "DESCUENTO", "PROMOCION", "PROMOZIONE",
        "EXAMPLE", "TEST", "NAME", "PRICE", "EUR", "USD", "GBP", "CHF", "PLN",
        "PAGE", "LINK", "FIELD", "BOX", "STEP", "WHEN", "WILL", "AUTO",
    }
)

_BULK_VARIANT_RE = re.compile(
    r"(?:^|[^a-z])display(?:[^a-z]|$)|\bbooster[\s_-]*box\b|\b(?:master|sealed)\s+case\b|"
    r"\bcase\s+of\s+(?:[2-9]|\d{2,})\b|\b(?:box|pack|set|lot)\s+of\s+(?:[2-9]|\d{2,})\b|"
    r"\bbundle\b|(?:[2-9]|[1-9]\d)\s*(?:decks?|mazos?|mazzi|ct)\b|\(\s*(?:[2-9]|[1-9]\d)\s*\)",
    re.IGNORECASE,
)

_MATCH_TOKEN_RE = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)
_MATCH_STOPWORDS: frozenset[str] = frozenset(
    {"the", "and", "for", "with", "edition", "version", "eng", "ita", "deu", "esp", "fra", "tcg", "yu", "gi", "oh", "yugioh"}
)

_DEPOSIT_RE = re.compile(
    r"\b(?:aparta con|apartado|liquida(?:r|s)?\s+(?:al|cuando|en)|anticipo|"
    r"saldo restante|pago inicial|deposit only|partial deposit|pre-?order deposit|"
    r"down payment|reservation fee|booking fee|acconto|caparra|anzahlung|acompte)\b",
    re.IGNORECASE,
)

_IOSS_RE = re.compile(
    r"\b(?:ioss|eu vat included|import taxes included|dazi inclusi|vat included in price)\b",
    re.IGNORECASE,
)

_VAT_EXCLUDED_RE = re.compile(
    r"\b(?:excl\.?\s*vat|excluding\s+vat|iva\s+esclusa|esclusa\s+iva|zzgl\.?\s*mwst\.?|hors\s+taxes?|prix\s+ht)\b",
    re.IGNORECASE,
)

_VAT_INCLUDED_RE = re.compile(
    r"\b(?:incl\.?\s*vat|including\s+vat|iva\s+inclusa|inclusa\s+iva|inkl\.?\s*mwst\.?|toutes?\s+taxes?\s+comprises?)\b",
    re.IGNORECASE,
)


@dataclass
class RawOfferData:
    url: str
    domain: str
    title: str = ""
    unit_price: Decimal | None = None
    original_price: Decimal | None = None
    currency: str = "EUR"
    shipping_cost: Decimal = ZERO
    shipping_known: bool = False
    free_shipping_threshold: Decimal | None = None
    in_stock: bool = True
    on_sale: bool = False
    condition: str = "new"
    ships_from_country: str | None = None
    courier: str | None = None
    delivery_days: int | None = None
    payment_methods: list[str] = field(default_factory=list)
    vat_included: bool | None = None
    is_deposit: bool = False
    gtin: str | None = None
    promo_hints: list[dict[str, Any]] = field(default_factory=list)
    variant_flag: str | None = None
    extraction_method: str = "unknown"
    store_notes: str = ""


def parse_price_decimal(raw: Any) -> Decimal | None:
    """Parse European ('1.299,99') and US ('1,299.99') formatted amounts into Decimal."""
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return quantize_money(raw) if raw >= 0 else None
    if isinstance(raw, int):
        return quantize_money(Decimal(raw)) if raw >= 0 else None
    if isinstance(raw, float):
        dec = Decimal(str(raw))
        return quantize_money(dec) if dec >= 0 else None

    text = str(raw).strip()
    if not text:
        return None
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    token = match.group(0).replace("\u00a0", "").replace(" ", "").replace("'", "")
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        parts = token.split(",")
        if len(parts[-1]) == 2:
            token = "".join(parts[:-1]) + "." + parts[-1]
        elif len(parts[-1]) == 3 and len(parts) > 1:
            token = "".join(parts)
        else:
            token = token.replace(",", ".")
    elif token.count(".") > 1:
        token = token.replace(".", "")

    try:
        dec = Decimal(token)
        return quantize_money(dec) if dec >= 0 else None
    except InvalidOperation:
        return None


def detect_currency(raw: str | None, domain: str, fallback: str = "EUR") -> str:
    if raw:
        text = raw.strip()
        upper = text.upper()
        if len(upper) == 3 and upper.isalpha() and upper in CURRENCY_ISO_CODES:
            return upper
        for symbol, code in CURRENCY_SYMBOL_PATTERNS:
            if symbol in text:
                return code
        if _CHF_FR_RE.search(text):
            return "CHF"
        iso_match = _CURRENCY_ISO_RE.search(text)
        if iso_match:
            return iso_match.group(1).upper()
    dom = domain.lower()
    for suffix, code in DOMAIN_DEFAULT_CURRENCY:
        if dom.endswith(suffix):
            return code
    return fallback


def extract_shipping_hint(text: str) -> tuple[Decimal | None, bool, Decimal | None]:
    """Return (shipping_cost, shipping_known, free_shipping_threshold) from visible text."""
    threshold: Decimal | None = None
    thresh_match = _FREE_SHIP_RE.search(text)
    if thresh_match:
        threshold = parse_price_decimal(thresh_match.group(1))

    cost_match = _EXPLICIT_SHIPPING_COST_RE.search(text)
    if cost_match:
        raw_amount = cost_match.group(2) or cost_match.group(3)
        parsed = parse_price_decimal(raw_amount)
        if parsed is not None:
            return parsed, True, threshold

    if _UNCONDITIONAL_FREE_SHIP_RE.search(text):
        return ZERO, True, threshold

    return None, False, threshold


def extract_promo_hints(html: str, domain: str) -> list[dict[str, Any]]:
    """Extract only explicitly labeled promo codes present in the merchant's own HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "svg", "noscript", "meta", "link", "iframe"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    if not text:
        return []

    seen: set[str] = set()
    hints: list[dict[str, Any]] = []
    for pattern in _PROMO_CODE_PATTERNS:
        for match in pattern.finditer(text):
            raw_code = match.group(1).strip("_-")
            if len(raw_code) < 4 or len(raw_code) > 20:
                continue
            # Require either ALL-CAPS or at least one digit to avoid matching normal prose words.
            if not (raw_code.isupper() or any(ch.isdigit() for ch in raw_code)):
                continue
            code = raw_code.upper()
            if code in _PROMO_STOPWORDS or code in seen:
                continue
            if code.isdigit() and len(code) == 4 and code.startswith(("19", "20")):
                continue
            start = max(0, match.start() - 25)
            end = min(len(text), match.end() + 45)
            snippet = text[start:end].strip()[:120]
            seen.add(code)
            hints.append(
                {
                    "code": code,
                    "context": snippet,
                    "verified": False,
                    "source": "store_page",
                    "domain": domain,
                }
            )
            if len(hints) >= 3:
                return hints
    return hints


_LANGUAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("IT", re.compile(r"\b(?:ita|italiano|italian|versione\s+italiana|preordine)\b", re.IGNORECASE)),
    ("DE", re.compile(r"\b(?:deutsch|deutsche\s+version|german|ger|deu|vorbestellung)\b", re.IGNORECASE)),
    ("EN", re.compile(r"\b(?:english|englisch|eng|ingles|ingl[eé]s|anglais)\b", re.IGNORECASE)),
    ("FR", re.compile(r"\b(?:fran[cç]ais|french|franz[oö]sisch|fra)\b", re.IGNORECASE)),
    ("ES", re.compile(r"\b(?:espa[nñ]ol|spanish|spanisch|castellano|esp)\b", re.IGNORECASE)),
    ("JP", re.compile(r"\b(?:japanese|japanisch|giapponese|jpn|ocg)\b", re.IGNORECASE)),
)


def detect_offer_language(offer_title: str, offer_url: str) -> str | None:
    """Detect explicit product edition language(s) from title and decoded URL slug."""
    decoded_url = unquote(offer_url or "")
    sample = f"{offer_title or ''} {decoded_url}".replace("-", " ").replace("_", " ").replace("/", " ")
    matched: list[str] = []
    for code, pattern in _LANGUAGE_PATTERNS:
        if pattern.search(sample):
            matched.append(code)
    if not matched:
        return None
    return "/".join(matched)


def detect_variant_mismatch(product_name: str, offer_title: str, offer_url: str) -> str | None:
    """Flag bulk/display listings or unrelated category pages against the target product name."""
    target = product_name.strip()
    if not target:
        return None

    url_for_bulk = offer_url.replace("-", " ").replace("_", " ")
    normalized_url = url_for_bulk.replace("/", " ")
    target_wants_bulk = bool(_BULK_VARIANT_RE.search(target))
    if not target_wants_bulk:
        if _BULK_VARIANT_RE.search(offer_title) or _BULK_VARIANT_RE.search(url_for_bulk):
            return "variant_mismatch:display_or_bundle"

    target_tokens = {t.lower() for t in _MATCH_TOKEN_RE.findall(target) if t.lower() not in _MATCH_STOPWORDS}
    if len(target_tokens) >= 3:
        title_clean = offer_title.strip()
        title_tokens = {
            t.lower() for t in _MATCH_TOKEN_RE.findall(title_clean) if t.lower() not in _MATCH_STOPWORDS
        }
        # Reject unrelated product titles even if the URL slug matches (e.g. wrong JSON-LD node).
        if len(title_tokens) >= 3 and "." not in title_clean.split(" ")[0]:
            title_overlap = len(target_tokens & title_tokens)
            if (title_overlap / len(target_tokens)) < 0.30:
                return "product_mismatch"

        haystack_tokens = {
            t.lower()
            for t in _MATCH_TOKEN_RE.findall(f"{offer_title} {normalized_url}")
        }
        overlap = len(target_tokens & haystack_tokens)
        if (overlap / len(target_tokens)) < 0.35:
            return "product_mismatch"

    return None


def _map_condition(value: str | None) -> str:
    if not value:
        return "new"
    lowered = value.lower()
    if "refurb" in lowered or "ricondiz" in lowered:
        return "refurbished"
    if "used" in lowered or "usat" in lowered:
        return "used"
    return "new"


def _map_availability(value: str | None) -> bool:
    if not value:
        return True
    lowered = value.lower()
    if any(tok in lowered for tok in ("outofstock", "soldout", "discontinued", "preorder")):
        return False
    return True


def _iter_json_ld_nodes(data: Any) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    if isinstance(data, dict):
        if isinstance(data.get("@graph"), list):
            for item in data["@graph"]:
                nodes.extend(_iter_json_ld_nodes(item))
        else:
            nodes.append(data)
    elif isinstance(data, list):
        for item in data:
            nodes.extend(_iter_json_ld_nodes(item))
    return nodes


def _extract_shipping_from_offer(offer_node: dict[str, Any]) -> tuple[Decimal, str | None, int | None, bool]:
    details = offer_node.get("shippingDetails")
    if isinstance(details, list):
        details = details[0] if details else None
    if not isinstance(details, dict):
        return ZERO, None, None, False

    shipping_cost = ZERO
    shipping_known = False
    ship_cur = None
    rate = details.get("shippingRate")
    if isinstance(rate, dict):
        parsed = parse_price_decimal(rate.get("value"))
        if parsed is not None:
            shipping_cost = parsed
            shipping_known = True
        ship_cur = rate.get("currency")

    delivery_days = None
    deliv = details.get("deliveryTime")
    if isinstance(deliv, dict):
        transit = deliv.get("transitTime")
        if isinstance(transit, dict):
            max_val = transit.get("maxValue") or transit.get("minValue")
            if max_val is not None:
                try:
                    delivery_days = int(max_val)
                except (ValueError, TypeError):
                    delivery_days = None
    return shipping_cost, ship_cur, delivery_days, shipping_known


def _extract_gtin_from_node(node: dict[str, Any]) -> str | None:
    for key in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin", "mpn"):
        val = node.get(key)
        if val is None:
            continue
        if isinstance(val, list):
            val = val[0] if val else None
        cleaned = validate_gtin(str(val)) if val is not None else None
        if cleaned:
            return cleaned
    return None


def extract_json_ld_offer(html: str, url: str, domain: str, fallback_currency: str = "EUR") -> RawOfferData | None:
    """Parse Schema.org Product JSON-LD blocks into RawOfferData."""
    soup = BeautifulSoup(html, "html.parser")
    scripts = soup.find_all("script", type=lambda t: t and "ld+json" in t.lower())

    for script in scripts:
        raw_text = script.string or script.get_text()
        if not raw_text or not raw_text.strip():
            continue
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            continue

        for node in _iter_json_ld_nodes(payload):
            node_type = node.get("@type", "")
            types = node_type if isinstance(node_type, list) else [node_type]
            if not any(str(t).lower().endswith("product") for t in types):
                continue

            offers_field = node.get("offers")
            offer_list = offers_field if isinstance(offers_field, list) else [offers_field] if offers_field else []
            for off in offer_list:
                if not isinstance(off, dict):
                    continue
                raw_price = off.get("price") or off.get("lowPrice")
                price = parse_price_decimal(raw_price)
                if price is None or price <= ZERO:
                    continue
                currency = detect_currency(off.get("priceCurrency"), domain, fallback_currency)
                shipping, _ship_cur, delivery_days, shipping_known = _extract_shipping_from_offer(off)
                avail = _map_availability(str(off.get("availability", "")))
                condition = _map_condition(str(off.get("itemCondition", "") or node.get("itemCondition", "")))
                title = str(node.get("name") or "").strip()
                desc = str(node.get("description") or "").strip()
                page_text_sample = soup.get_text(" ", strip=True)[:6000]
                is_deposit = bool(_DEPOSIT_RE.search(f"{title} {desc} {page_text_sample}"))
                gtin = _extract_gtin_from_node(node) or _extract_gtin_from_node(off)
                hint_ship, hint_ship_known, threshold = extract_shipping_hint(page_text_sample)
                if not shipping_known and hint_ship_known and hint_ship is not None:
                    shipping = hint_ship
                    shipping_known = True
                return RawOfferData(
                    url=url,
                    domain=domain,
                    title=title[:400],
                    unit_price=price,
                    currency=currency,
                    shipping_cost=shipping,
                    shipping_known=shipping_known,
                    free_shipping_threshold=threshold,
                    in_stock=avail,
                    condition=condition,
                    delivery_days=delivery_days,
                    is_deposit=is_deposit,
                    gtin=gtin,
                    promo_hints=extract_promo_hints(html, domain),
                    extraction_method="json_ld",
                    store_notes="partial_deposit_detected" if is_deposit else "",
                )
    return None


def extract_meta_or_dom_offer(html: str, url: str, domain: str, fallback_currency: str = "EUR") -> RawOfferData | None:
    """Universal OpenGraph/meta and itemprop fallback parser."""
    soup = BeautifulSoup(html, "html.parser")

    def _meta(*names: str) -> str | None:
        for name in names:
            tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
            if tag and tag.get("content"):
                return str(tag["content"]).strip()
        return None

    price_from_dom = False
    raw_price = (
        _meta("product:price:amount", "og:price:amount", "twitter:data1")
        or (soup.find(attrs={"itemprop": "price"}).get("content") if soup.find(attrs={"itemprop": "price"}) else None)
    )
    if not raw_price:
        item_price = soup.find(attrs={"itemprop": "price"})
        if item_price:
            raw_price = item_price.get_text(strip=True)
            price_from_dom = True

    # Scoped storefront DOM selectors (Amazon buy-box / common shop templates)
    if not raw_price:
        for sel in (
            "#corePriceDisplay_desktop_feature_div .a-offscreen",
            "#corePrice_feature_div .a-offscreen",
            "#apex_desktop .a-price .a-offscreen",
            "#centerCol .a-price .a-offscreen",
            "#ppd .a-price .a-offscreen",
            "[data-testid='price']",
            ".product-price",
        ):
            el = soup.select_one(sel)
            if el:
                candidate = el.get("content") or el.get_text(strip=True)
                if candidate and parse_price_decimal(candidate):
                    raw_price = str(candidate).strip()
                    price_from_dom = True
                    break

    price = parse_price_decimal(raw_price)
    if price is None or price <= ZERO:
        return None

    # Prefer the currency symbol/code inside a matched DOM buy-box element over generic meta tags.
    dom_currency = detect_currency(raw_price, "", "") if (price_from_dom and raw_price) else ""
    raw_currency = (
        dom_currency
        or _meta("product:price:currency", "og:price:currency")
        or (soup.find(attrs={"itemprop": "priceCurrency"}).get("content") if soup.find(attrs={"itemprop": "priceCurrency"}) else None)
        or raw_price
    )
    currency = detect_currency(raw_currency, domain, fallback_currency)
    title = _meta("og:title", "twitter:title") or (soup.title.get_text(strip=True) if soup.title else domain)

    avail_el = soup.select_one("#availability")
    avail_text = avail_el.get_text(" ", strip=True).lower() if avail_el else ""
    in_stock = not any(
        tok in avail_text
        for tok in ("non disponibile", "currently unavailable", "out of stock", "ausverkauft", "rupture de stock", "agotado")
    )

    hints = detect_store_hints(html, domain)
    page_text_sample = soup.get_text(" ", strip=True)[:6000]
    is_deposit = bool(_DEPOSIT_RE.search(f"{title} {page_text_sample}"))
    ship_cost, ship_known, threshold = extract_shipping_hint(page_text_sample)
    if threshold is None:
        threshold = hints.get("free_shipping_threshold")
    return RawOfferData(
        url=url,
        domain=domain,
        title=title[:400],
        unit_price=price,
        currency=currency,
        shipping_cost=ship_cost if ship_cost is not None else ZERO,
        shipping_known=ship_known,
        free_shipping_threshold=threshold,
        in_stock=in_stock,
        payment_methods=hints.get("payment_methods", []),
        vat_included=hints.get("vat_included"),
        is_deposit=is_deposit,
        promo_hints=extract_promo_hints(html, domain),
        extraction_method="meta_template",
        store_notes="partial_deposit_detected" if is_deposit else hints.get("notes", ""),
    )


def detect_store_hints(html: str, domain: str) -> dict[str, Any]:
    """Extract conservative merchant hints (PayPal, VAT notices, free shipping threshold)."""
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    lowered = text.lower()
    methods: list[str] = []
    if "paypal" in lowered:
        methods.append("paypal")
    if "apple pay" in lowered:
        methods.append("apple_pay")
    if "klarna" in lowered:
        methods.append("klarna")

    vat_included: bool | None = None
    if _IOSS_RE.search(text):
        vat_included = True
    elif _VAT_EXCLUDED_RE.search(text):
        vat_included = False
    elif _VAT_INCLUDED_RE.search(text):
        vat_included = True

    threshold: Decimal | None = None
    match = _FREE_SHIP_RE.search(text)
    if match:
        threshold = parse_price_decimal(match.group(1))

    notes_parts: list[str] = []
    if threshold is not None:
        notes_parts.append(f"free shipping detected at {threshold}")
    if vat_included is False:
        notes_parts.append("prices may exclude VAT")

    return {
        "payment_methods": methods,
        "vat_included": vat_included,
        "free_shipping_threshold": threshold,
        "notes": "; ".join(notes_parts),
    }


async def dismiss_cookie_banners(page: Any) -> None:
    for selector in COOKIE_ACCEPT_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.is_visible(timeout=500):
                await locator.click(timeout=1500)
                await page.wait_for_timeout(300)
                return
        except Exception:
            continue


async def apply_destination_localization(page: Any, postal_code: str, country_code: str) -> None:
    """Best-effort postal code and country injection on storefront pages."""
    if country_code:
        for selector in COUNTRY_SELECT_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=400):
                    await loc.select_option(country_code.upper(), timeout=1500)
                    await page.wait_for_timeout(400)
                    break
            except Exception:
                continue

    if postal_code:
        for selector in POSTAL_INPUT_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=400):
                    await loc.fill(postal_code, timeout=1500)
                    await loc.press("Enter")
                    await page.wait_for_timeout(500)
                    break
            except Exception:
                continue


async def apply_localization_and_taxes(
    raw: RawOfferData,
    *,
    session: Session,
    currency_service: CurrencyService,
    target_currency: str,
    dest_country: str,
    store_rule: StoreKnowledge | None = None,
) -> dict[str, Any]:
    """Convert raw prices and estimate VAT/customs deterministically in Decimal."""
    rate = await currency_service.get_rate(session, raw.currency, target_currency)
    unit_price = quantize_money(raw.unit_price or ZERO)
    converted_unit = convert_amount(unit_price, rate)
    converted_shipping = convert_amount(raw.shipping_cost, rate)

    origin = (
        raw.ships_from_country
        or (store_rule.ships_from_country if store_rule else None)
        or infer_origin_country(raw.domain, raw.currency)
    )
    norm_origin = normalize_country(origin)
    norm_dest = normalize_country(dest_country)
    cross_customs = bool(
        norm_origin
        and norm_dest
        and norm_origin != norm_dest
        and not (is_eu_area(norm_origin) and is_eu_area(norm_dest))
    )
    # On cross-border non-EU orders, assume VAT is NOT pre-paid unless the store rule
    # or an explicit IOSS notice confirms it.
    if store_rule is not None and store_rule.ships_from_country:
        vat_included = store_rule.vat_included
    elif raw.vat_included is not None and (not cross_customs or "ioss" in raw.store_notes.lower()):
        vat_included = raw.vat_included
    elif cross_customs:
        vat_included = False
    else:
        vat_included = store_rule.vat_included if store_rule is not None else True

    eur_rate = (
        Decimal("1")
        if target_currency.upper() == "EUR"
        else await currency_service.get_rate(session, target_currency, "EUR")
    )
    goods_eur = convert_amount(converted_unit, eur_rate)
    ship_eur = convert_amount(converted_shipping, eur_rate)
    charges = estimate_import_charges(
        goods_value_eur=goods_eur,
        shipping_value_eur=ship_eur,
        origin_country=origin,
        dest_country=dest_country,
        vat_included=vat_included,
    )
    target_from_eur = (
        Decimal("1")
        if target_currency.upper() == "EUR"
        else await currency_service.get_rate(session, "EUR", target_currency)
    )
    est_vat = convert_amount(charges.estimated_vat, target_from_eur)
    est_duty = convert_amount(charges.estimated_duty, target_from_eur)

    return {
        "unit_price": unit_price,
        "converted_unit_price": converted_unit,
        "shipping_cost": quantize_money(raw.shipping_cost),
        "converted_shipping_cost": converted_shipping,
        "estimated_vat": est_vat,
        "estimated_duty": est_duty,
        "origin_country": origin,
        "customs_note": charges.customs_note,
    }
