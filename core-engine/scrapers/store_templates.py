from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup
from sqlmodel import Session

from discovery.normalizer import validate_gtin, validate_numeric_gtin
from engine.currency import (
    CurrencyService,
    convert_amount,
    estimate_import_charges,
    infer_origin_country,
    is_eu_area,
    normalize_country,
)
from engine.url_utils import canonicalize_url, extract_asin, postal_compatible_with_domain
from models import ZERO, StoreKnowledge, quantize_money

logger = logging.getLogger(__name__)

# Ordered unambiguous symbols checked before ISO-3 word-boundary codes.
CURRENCY_SYMBOL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("€", "EUR"),
    ("£", "GBP"),
    ("¥", "JPY"),
    ("CA$", "CAD"),
    ("C$", "CAD"),
    ("AU$", "AUD"),
    ("A$", "AUD"),
    ("NZ$", "NZD"),
    ("HK$", "HKD"),
    ("S$", "SGD"),
    ("R$", "BRL"),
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
    r"oltre|d[èe]s|à\s+partir|desde|vanaf|boven|€|\$|£|\d|&|and\s+returns))",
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
    r"\bcdu\b|counter[\s_-]*display|\bcase\s+of\s+(?:[2-9]|\d{2,})\b|"
    r"\b(?:box|pack|set|lot)\s+of\s+(?:[2-9]|\d{2,})\b|\b[2-9]\s*[- ]pack\b|"
    r"\b\d{1,2}\s*x\s*(?:decks?|mazos?|mazzi|packs?|pcs|pieces)\b|"
    r"\bbundle\b|(?:[2-9]|[1-9]\d)\s*(?:decks?|mazos?|mazzi|ct)\b|\(\s*(?:[2-9]|[1-9]\d)\s*\)",
    re.IGNORECASE,
)

_ACCESSORY_WORDS_RE = re.compile(
    r"\b(?:case|cover|custodia|h[uü]lle|etui|sleeve|pouch|stand|supporto|mount|holder|"
    r"replacement|ersatz|ricambio|earpads?|ear\s+pads?|ear\s+cushions?|ear\s+tips?|cushions?|"
    r"screen\s+protector|charger|cargador|cable|cavo|kabel|adapter|adattatore|strap|cinturino)\b",
    re.IGNORECASE,
)
_ACCESSORY_FOR_RE = re.compile(
    r"\b(?:case|cover|custodia|h[uü]lle|etui|sleeve|stand|mount|holder|replacement|ersatz|"
    r"ear\s+pads?|earpads?|cushions?|cable|cavo|kabel|charger|cargador|adapter)\b.{0,45}?"
    r"\b(?:for|per|f[uü]r|pour|para)\b",
    re.IGNORECASE,
)
_NON_PRODUCT_TITLE_RE = re.compile(
    r"(?:\bcard\s+list\b|\brelease[-\s]kalender\b|\brelease\s+calendar\b|\bbuying\s+guide\b|"
    r"\bconfronta\s+prezzi\b|\bprice\s+comparison\b|\bpreise\s+vergleichen\b)",
    re.IGNORECASE,
)
_CAPACITY_RE = re.compile(r"\b(\d{1,3}(?:\.\d+)?)\s*(GB|TB)\b", re.IGNORECASE)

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
    mpn: str | None = None
    shipping_currency: str | None = None
    is_aggregate_offer: bool = False
    seller: str | None = None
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


def _stem_match_token(tok: str) -> str:
    low = tok.lower()
    if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
        return low[:-1]
    return low


def _edition_tags(text: str) -> set[str]:
    t = (text or "").lower()
    tags: set[str] = set()
    if re.search(r"all[-\s]foil|entirely\s+foil|completely\s+foil|interamente\s+foil|entierement\s+foil|enti[eè]rement\s+foil", t):
        tags.add("all_foil")
    if re.search(r"\bstandard\s+edition\b|\bedizione\s+standard\b|\bedition\s+standard\b|\bstandardausgabe\b", t):
        tags.add("standard")
    if re.search(r"\bcollector'?s\s+edition\b|\bcollector\s+edition\b|\bedition\s+collector\b", t):
        tags.add("collector")
    if re.search(r"\bdeluxe\s+edition\b|\bedizione\s+deluxe\b|\bdeluxe[-\s]ausgabe\b", t):
        tags.add("deluxe")
    if re.search(r"\bultimate\s+edition\b|\bedizione\s+ultimate\b", t):
        tags.add("ultimate")
    if re.search(r"\bgame\s+of\s+the\s+year\b|\bgoty\b", t):
        tags.add("goty")
    return tags


def _capacities(text: str) -> set[str]:
    out: set[str] = set()
    for m in _CAPACITY_RE.finditer(text or ""):
        val = Decimal(m.group(1)).normalize()
        out.add(f"{format(val, 'f')}{m.group(2).upper()}")
    return out


def detect_variant_mismatch(
    product_name: str,
    offer_title: str,
    offer_url: str,
    *,
    product_identifier: str | None = None,
    offer_gtin: str | None = None,
    offer_mpn: str | None = None,
) -> str | None:
    """Flag bulk/display, wrong GTIN/edition/capacity/language, accessories or non-product pages."""
    target = product_name.strip()
    if not target:
        return None

    id_gtin = validate_numeric_gtin(product_identifier)
    o_gtin = validate_numeric_gtin(offer_gtin)
    gtin_exact = bool(id_gtin and o_gtin and id_gtin == o_gtin)
    if id_gtin and o_gtin and id_gtin != o_gtin:
        return "variant_mismatch:gtin_mismatch"

    if product_identifier and not id_gtin:
        asin_url = extract_asin(offer_url)
        id_upper = product_identifier.strip().upper()
        if asin_url and re.fullmatch(r"B0[A-Z0-9]{8}", id_upper) and asin_url != id_upper:
            return "variant_mismatch:asin_mismatch"
        if offer_mpn:
            norm_id = re.sub(r"[^a-z0-9]", "", id_upper.lower())
            norm_mpn = re.sub(r"[^a-z0-9]", "", str(offer_mpn).lower())
            if norm_id and norm_mpn and len(norm_id) >= 4 and norm_id != norm_mpn:
                return "variant_mismatch:mpn_mismatch"

    url_for_bulk = offer_url.replace("-", " ").replace("_", " ")
    normalized_url = url_for_bulk.replace("/", " ")
    target_wants_bulk = bool(_BULK_VARIANT_RE.search(target))
    if not target_wants_bulk:
        if _BULK_VARIANT_RE.search(offer_title) or _BULK_VARIANT_RE.search(url_for_bulk):
            return "variant_mismatch:display_or_bundle"

    if gtin_exact:
        return None

    if _NON_PRODUCT_TITLE_RE.search(offer_title or ""):
        return "product_mismatch"

    # Accessories sold "for X" are not the main product X itself.
    target_accessory = _ACCESSORY_WORDS_RE.search(target)
    if not target_accessory and _ACCESSORY_FOR_RE.search(offer_title or ""):
        return "variant_mismatch:accessory_for_product"

    # Explicit edition family conflicts (e.g. Standard Edition offered for All-Foil Edition).
    t_ed = _edition_tags(target)
    o_ed = _edition_tags(offer_title or "")
    if t_ed and o_ed and not (t_ed & o_ed):
        return "variant_mismatch:edition_mismatch"

    # Explicit storage/memory capacity conflicts in title (e.g. 128GB vs 256GB).
    t_cap = _capacities(target)
    o_cap = _capacities(offer_title or "")
    if t_cap and o_cap and not (t_cap & o_cap):
        return "variant_mismatch:capacity_mismatch"

    # Explicit single-language product edition conflicts.
    t_lang = detect_offer_language(target, "") or ""
    o_lang = detect_offer_language(offer_title or "", "") or ""
    if t_lang and "/" not in t_lang and o_lang and "/" not in o_lang and t_lang != o_lang:
        return "variant_mismatch:language_mismatch"

    target_tokens = {
        _stem_match_token(t)
        for t in _MATCH_TOKEN_RE.findall(target.lower())
        if t.lower() not in _MATCH_STOPWORDS
    }
    if len(target_tokens) >= 3:
        title_clean = offer_title.strip()
        title_tokens = {
            _stem_match_token(t)
            for t in _MATCH_TOKEN_RE.findall(title_clean.lower())
            if t.lower() not in _MATCH_STOPWORDS
        }
        if len(title_tokens) >= 3:
            title_overlap = len(target_tokens & title_tokens)
            if (title_overlap / len(target_tokens)) < 0.30:
                return "product_mismatch"

        haystack_tokens = {
            _stem_match_token(t)
            for t in _MATCH_TOKEN_RE.findall(f"{offer_title} {normalized_url}".lower())
        }
        overlap = len(target_tokens & haystack_tokens)
        if (overlap / len(target_tokens)) < 0.40:
            return "product_mismatch"

    return None


def _map_condition(value: str | None) -> str:
    if not value:
        return "new"
    lowered = value.lower()
    if "refurb" in lowered or "ricondiz" in lowered:
        return "refurbished"
    if "used" in lowered or "usat" in lowered or "secondhand" in lowered:
        return "used"
    if "openbox" in lowered or "open_box" in lowered:
        return "open_box"
    return "new"


def _map_availability(value: str | None) -> bool:
    if not value:
        return True
    lowered = value.lower()
    # Preorders and backorders are purchasable listings, not out-of-stock items.
    if any(tok in lowered for tok in ("outofstock", "out_of_stock", "soldout", "sold_out", "discontinued")):
        return False
    return True


def _iter_json_ld_nodes(data: Any) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    if isinstance(data, dict):
        nodes.append(data)
        if isinstance(data.get("@graph"), list):
            for item in data["@graph"]:
                nodes.extend(_iter_json_ld_nodes(item))
        main_entity = data.get("mainEntity")
        if isinstance(main_entity, (dict, list)):
            nodes.extend(_iter_json_ld_nodes(main_entity))
        variants = data.get("hasVariant")
        if isinstance(variants, (dict, list)):
            nodes.extend(_iter_json_ld_nodes(variants))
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
    for key in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin"):
        val = node.get(key)
        if val is None:
            continue
        if isinstance(val, list):
            val = val[0] if val else None
        cleaned = validate_numeric_gtin(str(val)) if val is not None else None
        if cleaned:
            return cleaned
    return None


def _extract_mpn_from_node(node: dict[str, Any]) -> str | None:
    val = node.get("mpn")
    if isinstance(val, list):
        val = val[0] if val else None
    if val is None:
        return None
    text = str(val).strip()
    if 2 <= len(text) <= 64 and re.fullmatch(r"[A-Za-z0-9._ -]+", text) and any(ch.isalnum() for ch in text):
        return text
    return None


def _extract_page_gtin_mpn(soup: BeautifulSoup, html_text: str) -> tuple[str | None, str | None]:
    gtin: str | None = None
    for attrs in (
        {"property": "product:gtin"},
        {"property": "product:gtin14"},
        {"property": "product:ean"},
        {"name": "gtin"},
        {"name": "GTIN"},
        {"name": "ean"},
    ):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            gtin = validate_numeric_gtin(str(tag["content"]))
            if gtin:
                break
    if not gtin:
        for prop in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin"):
            el = soup.find(attrs={"itemprop": prop})
            if el:
                val = el.get("content") or el.get_text(strip=True)
                gtin = validate_numeric_gtin(str(val))
                if gtin:
                    break
    if not gtin:
        text = soup.get_text(" ", strip=True)[:20_000]
        for m in re.finditer(r"\b(?:EAN(?:-13)?|GTIN(?:-13)?|UPC|ISBN-13)\s*[:#]?\s*([0-9][0-9\s-]{6,17}[0-9])", text, re.IGNORECASE):
            cand = validate_numeric_gtin(m.group(1))
            if cand:
                gtin = cand
                break

    mpn: str | None = None
    el = soup.find(attrs={"itemprop": "mpn"}) or soup.find("meta", attrs={"property": "product:mpn"}) or soup.find("meta", attrs={"name": "mpn"})
    if el:
        raw_mpn = el.get("content") or el.get_text(strip=True)
        mpn = _extract_mpn_from_node({"mpn": raw_mpn}) if raw_mpn else None
    return gtin, mpn


def _extract_list_price(off: dict[str, Any], price: Decimal) -> Decimal | None:
    direct = parse_price_decimal(off.get("originalPrice") or off.get("listPrice") or off.get("highPrice"))
    if direct is not None and direct > price:
        return direct
    specs = off.get("priceSpecification")
    spec_list = specs if isinstance(specs, list) else [specs] if isinstance(specs, dict) else []
    for sp in spec_list:
        if not isinstance(sp, dict):
            continue
        ptype = str(sp.get("priceType") or "").lower()
        if any(k in ptype for k in ("listprice", "msrp", "retailprice", "strikethrough", "original")):
            cand = parse_price_decimal(sp.get("price"))
            if cand is not None and cand > price:
                return cand
    return None


def _expand_offer_entries(
    offers_field: Any,
    default_currency: str | None = None,
    from_aggregate: bool = False,
) -> list[tuple[dict[str, Any], str | None, bool]]:
    if isinstance(offers_field, list):
        out: list[tuple[dict[str, Any], str | None, bool]] = []
        for item in offers_field:
            out.extend(_expand_offer_entries(item, default_currency, from_aggregate))
        return out
    if not isinstance(offers_field, dict):
        return []
    cur = offers_field.get("priceCurrency") or default_currency
    otype = offers_field.get("@type", "")
    types = otype if isinstance(otype, list) else [otype]
    is_agg_type = any("aggregateoffer" in str(t).lower() for t in types)
    if is_agg_type:
        nested = offers_field.get("offers")
        if nested:
            return _expand_offer_entries(nested, cur, True)
        return [(offers_field, cur, True)]
    return [(offers_field, cur, from_aggregate)]


def _seller_name(off: dict[str, Any]) -> str | None:
    seller = off.get("seller")
    if isinstance(seller, dict):
        name = str(seller.get("name") or "").strip()
        return name[:200] if name else None
    if isinstance(seller, str) and seller.strip():
        return seller.strip()[:200]
    return None


def _path_key(url_value: str | None) -> str:
    if not url_value:
        return ""
    from urllib.parse import urlparse

    try:
        p = urlparse(url_value)
        return (p.path or "").rstrip("/").lower()
    except ValueError:
        return ""


def _build_raw_from_json_offer(
    *,
    node: dict[str, Any],
    off: dict[str, Any],
    default_cur: str | None,
    is_agg: bool,
    url: str,
    domain: str,
    fallback_currency: str,
    page_text_sample: str,
    html: str,
    fallback_gtin: str | None,
    fallback_mpn: str | None,
    promo_hints: list[dict[str, Any]] | None = None,
) -> RawOfferData | None:
    raw_price = off.get("price")
    if raw_price is None and is_agg:
        raw_price = off.get("lowPrice")
    if raw_price is None:
        raw_price = off.get("lowPrice")
    price = parse_price_decimal(raw_price)
    if price is None or price <= ZERO:
        return None
    currency = detect_currency(off.get("priceCurrency") or default_cur, domain, fallback_currency)
    shipping, ship_cur, delivery_days, shipping_known = _extract_shipping_from_offer(off)
    avail = _map_availability(str(off.get("availability", "")))
    condition = _map_condition(str(off.get("itemCondition", "") or node.get("itemCondition", "")))
    title = str(node.get("name") or "").strip()
    desc = str(node.get("description") or "").strip()
    is_deposit = bool(_DEPOSIT_RE.search(f"{title} {desc} {page_text_sample}"))
    original_price = _extract_list_price(off, price)
    gtin = _extract_gtin_from_node(node) or _extract_gtin_from_node(off) or fallback_gtin
    mpn = _extract_mpn_from_node(node) or _extract_mpn_from_node(off) or fallback_mpn
    threshold: Decimal | None = None
    if not shipping_known:
        hint_ship, hint_ship_known, threshold = extract_shipping_hint(page_text_sample)
        if hint_ship_known and hint_ship is not None:
            shipping = hint_ship
            shipping_known = True
            ship_cur = None
    notes: list[str] = []
    if is_deposit:
        notes.append("partial_deposit_detected")
    if is_agg:
        notes.append("marketplace_aggregate_offer")
    return RawOfferData(
        url=url,
        domain=domain,
        title=title[:400],
        unit_price=price,
        original_price=original_price,
        currency=currency,
        shipping_cost=shipping,
        shipping_known=shipping_known,
        free_shipping_threshold=threshold,
        in_stock=avail,
        condition=condition,
        delivery_days=delivery_days,
        is_deposit=is_deposit,
        gtin=gtin,
        mpn=mpn,
        shipping_currency=(ship_cur or currency) if shipping_known else None,
        is_aggregate_offer=is_agg,
        seller=_seller_name(off),
        promo_hints=promo_hints if promo_hints is not None else extract_promo_hints(html, domain),
        extraction_method="json_ld",
        store_notes="; ".join(notes),
    )


def extract_json_ld_offer(html: str, url: str, domain: str, fallback_currency: str = "EUR") -> RawOfferData | None:
    """Parse best matching Schema.org Product node/offer instead of first arbitrary block."""
    soup = BeautifulSoup(html, "html.parser")
    scripts = soup.find_all("script", type=lambda t: t and "ld+json" in t.lower())
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    page_title_tokens = {t.lower() for t in _MATCH_TOKEN_RE.findall(page_title) if t.lower() not in _MATCH_STOPWORDS}

    canonical_urls = {_path_key(url)}
    can_tag = soup.find("link", rel=lambda v: v and "canonical" in (v if isinstance(v, list) else [v]))
    if can_tag and can_tag.get("href"):
        canonical_urls.add(_path_key(str(can_tag["href"])))
    og_url = soup.find("meta", attrs={"property": "og:url"})
    if og_url and og_url.get("content"):
        canonical_urls.add(_path_key(str(og_url["content"])))
    canonical_urls.discard("")
    canonical_full = {canonicalize_url(u) for u in ([url] + ([str(can_tag["href"])] if can_tag and can_tag.get("href") else []))}

    page_text_sample = soup.get_text(" ", strip=True)[:6000]
    fallback_gtin, fallback_mpn = _extract_page_gtin_mpn(soup, html)
    promo_hints = extract_promo_hints(html, domain)

    scored_nodes: list[tuple[float, int, dict[str, Any], list[tuple[dict[str, Any], str | None, bool]]]] = []
    seen_nodes: set[int] = set()
    node_seq = 0
    for script in scripts:
        raw_text = script.string or script.get_text()
        if not raw_text or not raw_text.strip():
            continue
        try:
            payload = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _iter_json_ld_nodes(payload):
            if id(node) in seen_nodes:
                continue
            seen_nodes.add(id(node))
            node_type = node.get("@type", "")
            types = node_type if isinstance(node_type, list) else [node_type]
            if not any(str(t).lower().endswith("product") for t in types):
                continue
            entries = _expand_offer_entries(node.get("offers"))
            valid_entries: list[tuple[dict[str, Any], str | None, bool]] = []
            for off, dcur, is_agg in entries:
                p = parse_price_decimal(off.get("price") or off.get("lowPrice"))
                if p is not None and p > ZERO:
                    valid_entries.append((off, dcur, is_agg))
            if not valid_entries:
                continue
            node_seq += 1
            n_path = _path_key(str(node.get("url") or node.get("@id") or ""))
            url_hit = bool(n_path and n_path in canonical_urls)
            n_urls = [node.get("url"), node.get("@id")]
            if any(u and canonicalize_url(str(u)) in canonical_full for u in n_urls):
                url_hit = True
            n_title_tokens = {t.lower() for t in _MATCH_TOKEN_RE.findall(str(node.get("name") or "").lower()) if t.lower() not in _MATCH_STOPWORDS}
            t_sim = (len(page_title_tokens & n_title_tokens) / len(page_title_tokens)) if page_title_tokens and n_title_tokens else 0.0
            gtin_here = _extract_gtin_from_node(node) or _extract_gtin_from_node(valid_entries[0][0]) or fallback_gtin
            has_direct = any(not is_agg for _, _, is_agg in valid_entries)
            score = (20.0 if url_hit else 0.0) + (t_sim * 8.0) + (3.0 if gtin_here else 0.0) + (4.0 if has_direct else 0.0)
            scored_nodes.append((score, -node_seq, node, valid_entries))

    scored_nodes.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _score, _neg_idx, node, valid_entries in scored_nodes:
        page_path = _path_key(url)

        def _offer_sort_key(entry: tuple[dict[str, Any], str | None, bool]) -> tuple[int, int, int]:
            off, _dc, is_agg = entry
            off_path = _path_key(str(off.get("url") or ""))
            url_match = 1 if (off_path and off_path == page_path) else 0
            in_stock_rank = 1 if _map_availability(str(off.get("availability", ""))) else 0
            direct_rank = 1 if not is_agg else 0
            return (url_match, in_stock_rank, direct_rank)

        ordered = sorted(valid_entries, key=_offer_sort_key, reverse=True)
        for off, dcur, is_agg in ordered:
            built = _build_raw_from_json_offer(
                node=node,
                off=off,
                default_cur=dcur,
                is_agg=is_agg,
                url=url,
                domain=domain,
                fallback_currency=fallback_currency,
                page_text_sample=page_text_sample,
                html=html,
                fallback_gtin=fallback_gtin,
                fallback_mpn=fallback_mpn,
                promo_hints=promo_hints,
            )
            if built is not None:
                return built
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
    raw_price = _meta("product:price:amount", "og:price:amount")

    # Scoped storefront DOM buy-box selectors (Amazon buy-box / common shop templates).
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

    if not raw_price:
        prod_scope = soup.find(attrs={"itemtype": lambda v: v and "product" in str(v).lower()})
        item_price = (prod_scope.find(attrs={"itemprop": "price"}) if prod_scope else None) or soup.find(attrs={"itemprop": "price"})
        if item_price:
            raw_price = item_price.get("content") or item_price.get_text(strip=True)
            price_from_dom = True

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

    original_price = parse_price_decimal(_meta("product:original_price:amount"))
    if original_price is not None and original_price <= price:
        original_price = None
    if original_price is None and price_from_dom:
        list_el = soup.select_one("#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen, #ppd .a-text-price .a-offscreen, .list-price, .regular-price")
        if list_el:
            cand_list = parse_price_decimal(list_el.get_text(strip=True))
            if cand_list is not None and cand_list > price:
                original_price = cand_list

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
    gtin, mpn = _extract_page_gtin_mpn(soup, html)

    seller: str | None = None
    merchant_el = soup.select_one("#merchant-info, [data-feature-name='merchantInfo'], #tabular-buybox .tabular-buybox-text")
    merchant_text = merchant_el.get_text(" ", strip=True) if merchant_el else ""
    sm = re.search(r"(?:sold\s+by|venduto\s+da|verkauft\s+von|vendu\s+par|vendido\s+por)\s*:?\s*([^\n]{2,60})", merchant_text, re.IGNORECASE)
    if sm:
        seller = sm.group(1).strip(" .,:;")[:200]

    notes = []
    if is_deposit:
        notes.append("partial_deposit_detected")
    if hints.get("notes"):
        notes.append(hints["notes"])
    return RawOfferData(
        url=url,
        domain=domain,
        title=title[:400],
        unit_price=price,
        original_price=original_price,
        currency=currency,
        shipping_cost=ship_cost if ship_cost is not None else ZERO,
        shipping_known=ship_known,
        free_shipping_threshold=threshold,
        in_stock=in_stock,
        payment_methods=hints.get("payment_methods", []),
        vat_included=hints.get("vat_included"),
        is_deposit=is_deposit,
        gtin=gtin,
        mpn=mpn,
        shipping_currency=currency if ship_known else None,
        seller=seller,
        promo_hints=extract_promo_hints(html, domain),
        extraction_method="meta_template",
        store_notes="; ".join(notes),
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


async def apply_destination_localization(
    page: Any,
    postal_code: str,
    country_code: str,
    domain: str | None = None,
) -> None:
    """Best-effort postal code and country injection on storefront pages."""
    current_domain = domain or ""
    try:
        current_domain = urlparse(page.url).hostname or current_domain
    except Exception:
        pass

    if country_code:
        for selector in COUNTRY_SELECT_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=250):
                    await loc.select_option(country_code.upper(), timeout=1200)
                    await page.wait_for_timeout(300)
                    break
            except Exception:
                continue

    if postal_code and postal_compatible_with_domain(postal_code, country_code, current_domain):
        for selector in POSTAL_INPUT_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=250):
                    await loc.fill(postal_code, timeout=1500)
                    await loc.press("Enter")
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=5000)
                    except Exception:
                        pass
                    for confirm_sel in ("#GLUXZipConfirm input", ".a-popover-footer input[type='submit']"):
                        try:
                            btn = page.locator(confirm_sel).first
                            if await btn.is_visible(timeout=300):
                                await btn.click(timeout=1500)
                                break
                        except Exception:
                            continue
                    try:
                        await page.wait_for_load_state("networkidle", timeout=4000)
                    except Exception:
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
    ship_cur = (raw.shipping_currency or raw.currency).upper()
    ship_rate = rate if ship_cur == raw.currency.upper() else await currency_service.get_rate(session, ship_cur, target_currency)
    unit_price = quantize_money(raw.unit_price or ZERO)
    converted_unit = convert_amount(unit_price, rate)
    converted_shipping = convert_amount(raw.shipping_cost, ship_rate)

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
        hs_lines=1,
    )
    target_from_eur = (
        Decimal("1")
        if target_currency.upper() == "EUR"
        else await currency_service.get_rate(session, "EUR", target_currency)
    )
    est_vat = convert_amount(charges.estimated_vat, target_from_eur)
    est_duty = convert_amount(charges.estimated_duty, target_from_eur)
    est_uhf = convert_amount(charges.handling_fee, target_from_eur)

    return {
        "unit_price": unit_price,
        "converted_unit_price": converted_unit,
        "shipping_cost": quantize_money(raw.shipping_cost),
        "converted_shipping_cost": converted_shipping,
        "estimated_vat": est_vat,
        "estimated_duty": est_duty,
        "estimated_handling_fee": est_uhf,
        "vat_included": vat_included,
        "origin_country": origin,
        "customs_note": charges.customs_note,
        "customs_incomplete": charges.customs_incomplete,
    }
