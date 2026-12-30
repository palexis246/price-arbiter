from __future__ import annotations

import base64
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from scrapers.anti_ban import UnsafeURLError, extract_domain, validate_remote_url

EXCLUDED_HOST_SUFFIXES: tuple[str, ...] = (
    "wikipedia.org",
    "youtube.com",
    "youtu.be",
    "reddit.com",
    "pinterest.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "quora.com",
    "fandom.com",
    "yugipedia.com",
    "cardcluster.com",
    "tcgrate.com",
    "tcgindex.io",
    "cardstand.app",
    "yugioh-card.com",
    "tcgping.com",
    "tcgprices.app",
    "idealo.it",
    "idealo.de",
    "idealo.fr",
    "idealo.es",
    "idealo.co.uk",
    "idealo.at",
    "idealo.com",
    "trovaprezzi.it",
    "kelkoo.it",
    "kelkoo.de",
    "kelkoo.co.uk",
    "kelkoo.fr",
    "pricespy.co.uk",
    "pricerunner.com",
    "pricegrabber.com",
    "shopzilla.com",
    "geizhals.de",
    "geizhals.at",
    "geizhals.eu",
    "billiger.de",
    "guenstiger.de",
    "skinflint.co.uk",
    "heureka.cz",
    "heureka.sk",
)

COMPARISON_HOST_SUFFIXES: tuple[str, ...] = (
    "idealo.it",
    "idealo.de",
    "idealo.fr",
    "idealo.es",
    "idealo.co.uk",
    "idealo.at",
    "idealo.com",
    "trovaprezzi.it",
    "kelkoo.it",
    "kelkoo.de",
    "kelkoo.co.uk",
    "kelkoo.fr",
    "pricespy.co.uk",
    "pricerunner.com",
    "pricegrabber.com",
    "geizhals.de",
    "geizhals.at",
    "geizhals.eu",
    "billiger.de",
    "guenstiger.de",
    "skinflint.co.uk",
    "heureka.cz",
    "heureka.sk",
)

_LOCALE_HOME_RE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/?)?$", re.IGNORECASE)
_NON_PRODUCT_PATH_RE = re.compile(
    r"(?:/collections?(?:/|$)|/categories?(?:/|$)|/product-category/|/price-guides/|"
    r"/c/[^/]+|/search(?:\b|/)|/s\?k=|/sch/|/browse/|/blogs?(?:/|$)|/news(?:/|$)|"
    r"/discover/|/price-list|/sitemap|/tag/|/release[-_]kalender|/release[-_]calendar|/specifications?(?:/|$)|"
    r"/mazzi/?$|/prodotti/\d+/\d+/[a-z0-9-]+/?$)",
    re.IGNORECASE,
)
_ROOT_PLURAL_CATEGORY_RE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?([a-z][a-z-]{3,})s/?$", re.IGNORECASE)
_NON_PLURAL_SINGULAR_ENDINGS = frozenset({"series", "news", "status", "lens", "analysis", "glass", "ss"})

_TRACKING_KEYS = frozenset(
    {
        "gclid", "gbraid", "wbraid", "fbclid", "msclkid", "ttclid", "twclid", "dclid",
        "mc_cid", "mc_eid", "ref_", "referrer", "affid", "aff_id",
        "aff_track", "aff_sub", "ascsubtag", "linkcode", "linkid", "creative", "creativeasin",
        "camp", "tag", "partner", "partnerid", "mktid", "mkevt", "mkpid", "mkrid", "campid",
        "toolid", "customid", "siteid", "clickid", "irclickid", "irgwc",
        "awc", "sscid", "ranmid", "raneaid", "scid", "ad_id",
        "click_id", "subid", "sub_id", "placement", "utm", "qid",
        "sr", "sprefix", "crid", "dib", "dib_tag", "pd_rd_i", "pd_rd_r", "pd_rd_w", "pd_rd_wg",
        "pf_rd_p", "pf_rd_r", "pf_rd_i", "pf_rd_m", "pf_rd_s", "pf_rd_t", "th", "psc", "_gsid",
    }
)
_TRACKING_PREFIXES = ("utm_", "mc_", "pk_", "piwik_", "hsa_", "ga_", "_ga")


def _domain_matches_any(domain: str, suffixes: tuple[str, ...]) -> bool:
    d = extract_domain(domain)
    return bool(d) and any(d == s or d.endswith(f".{s}") for s in suffixes)


def is_excluded_host(domain: str) -> bool:
    return _domain_matches_any(domain, EXCLUDED_HOST_SUFFIXES)


def is_comparison_host(domain: str) -> bool:
    return _domain_matches_any(domain, COMPARISON_HOST_SUFFIXES)


def is_non_product_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return True
    if not parsed.hostname:
        return True
    path = parsed.path or "/"
    if _LOCALE_HOME_RE.match(path):
        return True
    full_path = f"{path}?{parsed.query}" if parsed.query else path
    if _NON_PRODUCT_PATH_RE.search(full_path):
        return True
    m = _ROOT_PLURAL_CATEGORY_RE.match(path)
    if m:
        word = m.group(1).lower()
        if not word.endswith("ss") and word not in _NON_PLURAL_SINGULAR_ENDINGS:
            # Avoid rejecting product model slugs ending in digits or short alphanumeric codes.
            last = path.strip("/").split("/")[-1]
            if "-" in last or len(last) >= 5:
                return True
    return False


def _is_tracking_param(key: str) -> bool:
    low = key.lower()
    # Short params like ref/pid/cid frequently encode SKU or category on real storefronts.
    if low in {"ref", "pid", "cid", "src", "source", "sk", "sa"}:
        return False
    if low in _TRACKING_KEYS:
        return True
    return any(low.startswith(p) for p in _TRACKING_PREFIXES)


def canonicalize_url(url: str) -> str:
    """Remove tracking noise while preserving functional variant/query parameters."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return raw
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return raw

    scheme = "https" if parsed.scheme == "http" else parsed.scheme
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/{2,}", "/", parsed.path or "/")

    # Canonicalize Amazon product URLs by ASIN and strip search/ref noise.
    asin_match = re.search(r"/(?:dp|gp/product|gp/aw/d|product)/([A-Z0-9]{10})(?:/|$)", path, re.IGNORECASE)
    if asin_match and ("amazon." in host or "amzn." in host):
        return urlunparse((scheme, host, f"/dp/{asin_match.group(1).upper()}", "", "", ""))

    # Canonicalize eBay item URLs while keeping multi-variation selector if present.
    ebay_match = re.search(r"/itm/(?:[^/?#]+/)?(\d{9,15})(?:/|$)", path)
    if ebay_match and host.startswith("ebay."):
        kept_var = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() in {"var", "varid"}]
        query = urlencode(kept_var)
        return urlunparse((scheme, host, f"/itm/{ebay_match.group(1)}", "", query, ""))

    clean_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not _is_tracking_param(k) and len(k) <= 40 and len(v) <= 300
    ]
    clean_path = path.rstrip("/") or "/"
    return urlunparse((scheme, host, clean_path, "", urlencode(clean_q, doseq=True), ""))


_REDIRECT_HOST_HINTS = (
    "google.", "bing.com", "awin1.com", "tradedoubler.com", "linksynergy.com", "cj.com",
    "dpbolvw.net", "anrdoezrs.net", "tkqlhce.com", "rover.ebay", "avantlink.com", "shareasale.com",
)
_REDIRECT_PATH_RE = re.compile(r"/(?:url|redirect|redir|out|click|goto|cread|ck|linkout|away)(?:/|$|\?)", re.IGNORECASE)
_REDIRECT_PARAM_KEYS = ("url", "u", "q", "link", "target", "dest", "destination", "ued", "redirect_url", "redirect", "rurl", "adurl")


def unwrap_redirect_url(url: str, *, max_depth: int = 3) -> str:
    """Unwrap common HTTP redirect wrappers using only their query payload (no network fetch)."""
    current = (url or "").strip()
    for _ in range(max(0, max_depth)):
        try:
            parsed = urlparse(current)
        except ValueError:
            break
        host = (parsed.hostname or "").lower()
        is_redirectish = any(h in host for h in _REDIRECT_HOST_HINTS) or bool(_REDIRECT_PATH_RE.search(parsed.path))
        if not is_redirectish:
            break
        params = dict(parse_qsl(parsed.query, keep_blank_values=False))
        nxt = None
        for key in _REDIRECT_PARAM_KEYS:
            val = params.get(key)
            if val and val.startswith(("http://", "https://")):
                nxt = val
                break
        if nxt is None and host.endswith("bing.com") and isinstance(params.get("u"), str):
            raw_u = params["u"]
            if raw_u.startswith("a1"):
                raw_u = raw_u[2:]
            try:
                padded = raw_u + "=" * (-len(raw_u) % 4)
                decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
                if decoded.startswith(("http://", "https://")):
                    nxt = decoded
            except Exception:
                nxt = None
        if not nxt or nxt == current:
            break
        try:
            validate_remote_url(nxt, resolve_dns=False)
        except UnsafeURLError:
            break
        current = nxt
    return current


def extract_asin(url: str) -> str | None:
    m = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:/|$)", url or "", re.IGNORECASE)
    return m.group(1).upper() if m else None


DOMAIN_COUNTRY_HINTS: tuple[tuple[str, str], ...] = (
    (".co.uk", "GB"), (".uk", "GB"), (".it", "IT"), (".de", "DE"), (".at", "AT"),
    (".fr", "FR"), (".es", "ES"), (".nl", "NL"), (".be", "BE"), (".pl", "PL"),
    (".pt", "PT"), (".ch", "CH"), (".se", "SE"), (".dk", "DK"), (".no", "NO"),
    (".fi", "FI"), (".cz", "CZ"), (".ie", "IE"), (".jp", "JP"), (".co.jp", "JP"),
    (".ca", "CA"), (".com.au", "AU"), (".com.mx", "MX"),
)


def domain_country_hint(domain: str | None) -> str | None:
    if not domain:
        return None
    d = extract_domain(domain)
    for suffix, cc in DOMAIN_COUNTRY_HINTS:
        if d.endswith(suffix):
            return cc
    return None


_COUNTRY_LOCALE: dict[str, tuple[str, str, str]] = {
    "IT": ("it-IT", "it-IT,it;q=0.9,en;q=0.8", "Europe/Rome"),
    "DE": ("de-DE", "de-DE,de;q=0.9,en;q=0.7", "Europe/Berlin"),
    "AT": ("de-AT", "de-AT,de;q=0.9,en;q=0.7", "Europe/Vienna"),
    "CH": ("de-CH", "de-CH,de;q=0.9,it;q=0.7,en;q=0.6", "Europe/Zurich"),
    "FR": ("fr-FR", "fr-FR,fr;q=0.9,en;q=0.8", "Europe/Paris"),
    "BE": ("nl-BE", "nl-BE,nl;q=0.9,fr;q=0.7,en;q=0.6", "Europe/Brussels"),
    "ES": ("es-ES", "es-ES,es;q=0.9,en;q=0.7", "Europe/Madrid"),
    "NL": ("nl-NL", "nl-NL,nl;q=0.9,en;q=0.8", "Europe/Amsterdam"),
    "PL": ("pl-PL", "pl-PL,pl;q=0.9,en;q=0.7", "Europe/Warsaw"),
    "PT": ("pt-PT", "pt-PT,pt;q=0.9,en;q=0.7", "Europe/Lisbon"),
    "GB": ("en-GB", "en-GB,en;q=0.9", "Europe/London"),
    "IE": ("en-IE", "en-IE,en;q=0.9", "Europe/Dublin"),
    "SE": ("sv-SE", "sv-SE,sv;q=0.9,en;q=0.7", "Europe/Stockholm"),
    "DK": ("da-DK", "da-DK,da;q=0.9,en;q=0.7", "Europe/Copenhagen"),
    "NO": ("nb-NO", "nb-NO,nb;q=0.9,en;q=0.7", "Europe/Oslo"),
    "FI": ("fi-FI", "fi-FI,fi;q=0.9,en;q=0.7", "Europe/Helsinki"),
    "CZ": ("cs-CZ", "cs-CZ,cs;q=0.9,en;q=0.7", "Europe/Prague"),
    "US": ("en-US", "en-US,en;q=0.9", "America/New_York"),
    "CA": ("en-CA", "en-CA,en;q=0.9,fr;q=0.6", "America/Toronto"),
    "AU": ("en-AU", "en-AU,en;q=0.9", "Australia/Sydney"),
    "JP": ("ja-JP", "ja-JP,ja;q=0.9,en;q=0.7", "Asia/Tokyo"),
    "MX": ("es-MX", "es-MX,es;q=0.9,en;q=0.6", "America/Mexico_City"),
}

LANG_TO_COUNTRY: dict[str, str] = {
    "it": "IT", "de": "DE", "fr": "FR", "es": "ES", "nl": "NL", "pl": "PL",
    "pt": "PT", "en": "US", "en-gb": "GB", "en-us": "US", "ja": "JP", "sv": "SE",
    "da": "DK", "nb": "NO", "fi": "FI", "cs": "CZ",
}


def locale_for_market(country_code: str | None, domain: str | None = None) -> tuple[str, str, str]:
    """Pick locale, Accept-Language and timezone consistent with destination and shop TLD."""
    dest = (country_code or "").strip().upper()
    hint = domain_country_hint(domain)
    # Shop TLD country drives display language/currency; destination still governs delivery fields.
    chosen = hint or dest or "IT"
    return _COUNTRY_LOCALE.get(chosen, _COUNTRY_LOCALE["IT"])


def postal_compatible_with_domain(postal_code: str | None, country_code: str | None, domain: str | None) -> bool:
    """Avoid entering an Italian CAP into a UK-only ZIP field (and similar format mismatches)."""
    if not postal_code:
        return False
    hint = domain_country_hint(domain)
    dest = (country_code or "").strip().upper()
    if hint and hint != dest and hint in {"GB", "US", "CA", "AU", "JP", "NL", "PL"}:
        return False
    return True


def is_valid_product_candidate_url(url: str, blocked_domains: list[str] | None = None) -> bool:
    unwrapped = unwrap_redirect_url(url)
    canonical = canonicalize_url(unwrapped)
    try:
        validate_remote_url(canonical, resolve_dns=False)
    except UnsafeURLError:
        return False
    parsed = urlparse(canonical)
    if parsed.path.lower().endswith((".pdf", ".jpg", ".png", ".zip")):
        return False
    domain = extract_domain(canonical)
    if not domain or is_excluded_host(domain):
        return False
    if is_non_product_url(canonical):
        return False
    for blocked in blocked_domains or []:
        b = extract_domain(blocked)
        if b and (domain == b or domain.endswith(f".{b}")):
            return False
    return True


def build_comparison_shortcuts(product_name: str, identifier: str | None = None, country_code: str = "IT") -> list[dict[str, str]]:
    """Direct human-browsable shopping/comparison searches opened in the user's own browser."""
    from urllib.parse import quote

    q = (identifier or "").strip() or (product_name or "").strip()
    qq = quote(q)
    cc = (country_code or "IT").strip().upper()
    items: list[dict[str, str]] = [
        {"label": "Google Shopping", "kind": "shopping", "url": f"https://www.google.com/search?tbm=shop&q={qq}"},
        {"label": "Amazon", "kind": "marketplace", "url": f"https://www.amazon.{ 'co.uk' if cc == 'GB' else 'de' if cc == 'DE' else 'fr' if cc == 'FR' else 'es' if cc == 'ES' else 'com' if cc == 'US' else 'it'}/s?k={qq}"},
        {"label": "eBay", "kind": "marketplace", "url": f"https://www.ebay.{ 'co.uk' if cc == 'GB' else 'de' if cc == 'DE' else 'com'}/sch/i.html?_nkw={qq}"},
    ]
    if cc in {"IT", "EU", ""} or is_eu_country(cc):
        slug_src = re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-")
        slug_q = quote(slug_src or q)
        items.append({"label": "Trovaprezzi", "kind": "comparison", "url": f"https://www.trovaprezzi.it/prezzo_{slug_q}.aspx"})
        items.append({"label": "Idealo", "kind": "comparison", "url": f"https://www.idealo.it/prezzi/MainSearchProductCategory.html?q={qq}"})
    if cc in {"DE", "AT", "CH", "IT", "FR", "ES", "NL"}:
        items.append({"label": "Geizhals", "kind": "comparison", "url": f"https://geizhals.de/?fs={qq}"})
    return items


def is_eu_country(cc: str) -> bool:
    from engine.currency import is_eu_area

    return is_eu_area(cc)

