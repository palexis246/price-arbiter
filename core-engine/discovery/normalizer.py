from __future__ import annotations

import logging
import re

from sqlmodel import Session

from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError

logger = logging.getLogger(__name__)

_NOISE_EDGE_WORDS: frozenset[str] = frozenset(
    {
        "buy",
        "price",
        "prices",
        "cheap",
        "cheapest",
        "best",
        "deal",
        "deals",
        "order",
        "preorder",
        "pre-order",
        "preordine",
        "preventa",
        "prezzo",
        "acquista",
        "compra",
        "comprar",
        "precio",
        "kaufen",
        "preis",
        "acheter",
        "prix",
        "kopen",
        "prijs",
        "online",
        "shop",
        "store",
    }
)

_MINOR_WORDS: frozenset[str] = frozenset(
    {"of", "the", "and", "for", "with", "de", "la", "in", "on", "to", "a", "an"}
)

_CANONICAL_TOKENS: dict[str, str] = {
    "yugioh": "Yu-Gi-Oh!",
    "yugioh!": "Yu-Gi-Oh!",
    "yu-gi-oh": "Yu-Gi-Oh!",
    "yu-gi-oh!": "Yu-Gi-Oh!",
    "tcg": "TCG",
    "ocg": "OCG",
    "hero": "HERO",
    "usb": "USB",
    "usb-c": "USB-C",
    "hdmi": "HDMI",
    "nvme": "NVMe",
    "ssd": "SSD",
    "hdd": "HDD",
    "oled": "OLED",
    "qled": "QLED",
    "led": "LED",
    "lcd": "LCD",
    "ips": "IPS",
    "hdr": "HDR",
    "4k": "4K",
    "8k": "8K",
    "rtx": "RTX",
    "gtx": "GTX",
    "gpu": "GPU",
    "cpu": "CPU",
    "ram": "RAM",
    "anc": "ANC",
    "gps": "GPS",
    "wifi": "Wi-Fi",
    "wi-fi": "Wi-Fi",
    "bt": "BT",
    "pro": "Pro",
    "max": "Max",
    "plus": "Plus",
    "se": "SE",
    "xl": "XL",
    "xxl": "XXL",
    "rgb": "RGB",
    "dpi": "DPI",
    "fps": "FPS",
    "hz": "Hz",
    "mah": "mAh",
    "gb": "GB",
    "tb": "TB",
    "mb": "MB",
    "wh": "WH",
    "tv": "TV",
    "pc": "PC",
    "ps5": "PS5",
    "ps4": "PS4",
    "xbox": "Xbox",
    "iphone": "iPhone",
    "ipad": "iPad",
    "macbook": "MacBook",
    "airpods": "AirPods",
    "sony": "Sony",
    "nintendo": "Nintendo",
    "konami": "Konami",
}

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
_DASH_REPLACE_RE = re.compile(r"[\u2010-\u2015]")
_SMART_QUOTE_RE = re.compile(r"[\u2018\u2019\u201c\u201d]")
_NUMERIC_GTIN_RE = re.compile(r"^\d{8}(?:\d{4,6})?$")
_ALNUM_MPN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
_MPN_STOPWORDS: frozenset[str] = frozenset({"none", "null", "unknown", "true", "false", "empty", "default"})


def _smart_case_token(token: str, index: int) -> str:
    stripped_core = token.strip("()[]{},;:")
    prefix = token[: len(token) - len(token.lstrip("()[]{},;:"))]
    suffix = token[len(token.rstrip("()[]{},;:")) :]
    if not stripped_core:
        return token

    lower = stripped_core.lower()
    if lower in _CANONICAL_TOKENS:
        return f"{prefix}{_CANONICAL_TOKENS[lower]}{suffix}"

    if index > 0 and lower in _MINOR_WORDS:
        return f"{prefix}{lower}{suffix}"

    # Preserve model codes containing digits or deliberate uppercase segments (e.g. WH-1000XM5, B0HRRV1J8B).
    if any(ch.isdigit() for ch in stripped_core) and any(ch.isalpha() for ch in stripped_core):
        return f"{prefix}{stripped_core.upper()}{suffix}"

    if "-" in stripped_core:
        parts = stripped_core.split("-")
        cased_parts = [
            _CANONICAL_TOKENS.get(p.lower(), p.upper() if (any(c.isdigit() for c in p) and any(c.isalpha() for c in p)) else p.capitalize())
            for p in parts
        ]
        return f"{prefix}{'-'.join(cased_parts)}{suffix}"

    if stripped_core.isupper() and len(stripped_core) <= 4:
        return f"{prefix}{stripped_core}{suffix}"

    return f"{prefix}{stripped_core.capitalize()}{suffix}"


def deterministic_normalize_name(raw: str) -> str:
    """Clean and canonicalize a raw user product query deterministically."""
    cleaned = _DASH_REPLACE_RE.sub("-", raw.strip())
    cleaned = _SMART_QUOTE_RE.sub("'", cleaned)
    cleaned = _SPACE_RE.sub(" ", cleaned).strip(" -:|,;")
    if not cleaned:
        return raw.strip()

    tokens = cleaned.split(" ")
    while len(tokens) > 2 and tokens[0].lower().strip(":,;") in _NOISE_EDGE_WORDS:
        tokens.pop(0)
    while len(tokens) > 2 and tokens[-1].lower().strip(":,;") in _NOISE_EDGE_WORDS:
        tokens.pop()

    # Collapse consecutive duplicate words (case-insensitive).
    deduped: list[str] = []
    for tok in tokens:
        if deduped and deduped[-1].lower() == tok.lower():
            continue
        deduped.append(tok)

    result = " ".join(_smart_case_token(tok, idx) for idx, tok in enumerate(deduped))
    return result.strip()[:300] or raw.strip()[:300]


def _has_valid_gtin_checksum(digits: str) -> bool:
    if len(digits) not in {8, 12, 13, 14} or not digits.isdigit():
        return False
    check = int(digits[-1])
    total = 0
    for idx, ch in enumerate(reversed(digits[:-1])):
        weight = 3 if idx % 2 == 0 else 1
        total += int(ch) * weight
    expected = (10 - (total % 10)) % 10
    return check == expected


def validate_gtin(raw: str | None) -> str | None:
    """Validate an EAN/UPC/GTIN (checksum-verified) or clean alphanumeric MPN."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    digits_only = re.sub(r"[\s-]+", "", text)
    if digits_only.isdigit():
        if _NUMERIC_GTIN_RE.match(digits_only) and _has_valid_gtin_checksum(digits_only):
            return digits_only
        return None
    if _ALNUM_MPN_RE.match(text) and text.lower() not in _MPN_STOPWORDS and any(ch.isdigit() for ch in text):
        return text
    return None


def validate_numeric_gtin(raw: str | None) -> str | None:
    """Return only checksum-valid numeric GTIN-8/12/13/14 codes (never MPN strings)."""
    if not raw:
        return None
    digits_only = re.sub(r"[\s-]+", "", str(raw).strip())
    if _NUMERIC_GTIN_RE.match(digits_only) and _has_valid_gtin_checksum(digits_only):
        return digits_only
    return None


def looks_like_gtin_text(raw: str | None) -> str | None:
    if not raw:
        return None
    m = re.fullmatch(r"\s*(\d{8}(?:\d{4,6})?)\s*", str(raw))
    return validate_numeric_gtin(m.group(1)) if m else None


_TITLE_SUFFIX_RE = re.compile(r"\s+(?:[-|:]|\u00b7)\s+[^-|:]{2,60}$")


def clean_store_title(title: str) -> str:
    """Strip common shop-name tails from merchant titles without cutting model codes."""
    cleaned = _SPACE_RE.sub(" ", (title or "").strip())
    for _ in range(2):
        m = re.match(r"^(.*\S)\s+:\s+Amazon\.[^:]{2,8}.*$", cleaned, re.IGNORECASE)
        if m:
            cleaned = m.group(1).strip()
            continue
        m2 = re.match(r"^(.*\S)\s+(?:[-|]|\u00b7)\s+(?:Amazon\.[^\s]{2,10}|eBay|.*\bShop\b.*)$", cleaned, re.IGNORECASE)
        if m2 and len(m2.group(1)) >= 8:
            cleaned = m2.group(1).strip()
            continue
        break
    return cleaned[:300]


def title_from_url_slug(url: str) -> str:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(url or "")
    segments = [unquote(s) for s in (parsed.path or "").split("/") if s and s not in {"dp", "gp", "product", "products", "itm", "en", "it", "de", "fr", "es"}]
    chosen = ""
    for seg in reversed(segments):
        if re.fullmatch(r"[A-Z0-9]{10}|\d{5,15}", seg, re.IGNORECASE):
            continue
        chosen = seg
        break
    if not chosen:
        return ""
    chosen = re.sub(r"\.(?:html?|php|aspx?)$", "", chosen, flags=re.IGNORECASE)
    words = re.sub(r"[-_+]+", " ", chosen).strip()
    return deterministic_normalize_name(words) if len(words) >= 3 else ""


def _is_faithful_rename(raw_name: str, candidate: str) -> bool:
    if looks_like_gtin_text(raw_name):
        return len(candidate.strip()) >= 4 and any(ch.isalpha() for ch in candidate)
    raw_tokens = {t.lower() for t in _TOKEN_RE.findall(raw_name)}
    cand_tokens = {t.lower() for t in _TOKEN_RE.findall(candidate)}
    if not raw_tokens or not cand_tokens:
        return False
    overlap = len(raw_tokens & cand_tokens)
    return (overlap / len(raw_tokens)) >= 0.4


def canonical_title_from_samples(sample_titles: list[str] | None) -> str | None:
    """Deterministic consensus title from matched merchant listings (median-length, clean)."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in sample_titles or []:
        c = clean_store_title(raw)
        alpha_tokens = [t for t in _TOKEN_RE.findall(c) if any(ch.isalpha() for ch in t)]
        if c and len(alpha_tokens) >= 2 and c.lower() not in seen and not looks_like_gtin_text(c):
            seen.add(c.lower())
            cleaned.append(c[:220])
    if not cleaned:
        return None
    cleaned.sort(key=lambda s: (len(s), len(s.split())))
    return cleaned[len(cleaned) // 2]


async def normalize_product_name(
    session: Session,
    llm_client: LLMClient,
    raw_name: str,
    *,
    identifier: str | None = None,
    sample_titles: list[str] | None = None,
) -> tuple[str, str | None, str | None]:
    """Normalize a product name using LLM when enabled, falling back safely to rules."""
    raw_gtin = looks_like_gtin_text(raw_name)
    fallback_name = f"EAN {raw_gtin}" if raw_gtin else deterministic_normalize_name(raw_name)
    clean_identifier = (
        raw_gtin
        or validate_gtin(identifier)
        or (identifier.strip() if identifier and identifier.strip() else None)
    )
    if raw_gtin and sample_titles:
        consensus = canonical_title_from_samples(sample_titles)
        if consensus:
            fallback_name = consensus
    if not llm_client.enabled:
        return fallback_name, clean_identifier, None

    try:
        data = await llm_client.normalize_product(
            session,
            raw_name=raw_name,
            identifier=clean_identifier,
            sample_titles=sample_titles,
        )
        raw_canonical = str(data.get("canonical_name") or "").strip()
        raw_canonical = _DASH_REPLACE_RE.sub("-", raw_canonical)
        raw_canonical = _SPACE_RE.sub(" ", raw_canonical)[:250]

        if 2 <= len(raw_canonical) <= 250 and _is_faithful_rename(raw_name, raw_canonical):
            final_name = raw_canonical
        else:
            final_name = fallback_name

        suggested_id = validate_gtin(data.get("identifier"))
        final_id = clean_identifier or suggested_id

        raw_cat = data.get("category")
        category = str(raw_cat).strip()[:120] if isinstance(raw_cat, str) and raw_cat.strip() else None
        return final_name, final_id, category
    except TokenBudgetExceededError:
        logger.warning("Token budget reached; using deterministic product normalization")
    except Exception as exc:
        logger.warning("LLM product normalization failed (%s); using deterministic fallback", exc)
    return fallback_name, clean_identifier, None
