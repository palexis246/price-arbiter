from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlmodel import Session, select

from config import Settings
from discovery.normalizer import validate_gtin, validate_numeric_gtin
from discovery.shop_catalog import ShopCatalogClient
from discovery.storefront_api import StorefrontSearchClient
from engine.currency import infer_origin_country, is_eu_area
from engine.url_utils import (
    EXCLUDED_HOST_SUFFIXES,
    build_comparison_shortcuts,
    canonicalize_url,
    is_comparison_host,
    is_excluded_host,
    is_non_product_url,
    is_valid_product_candidate_url,
    unwrap_redirect_url,
)
from models import Offer, Product, UserPreferences, utcnow
from scrapers.anti_ban import UnsafeURLError, extract_domain, validate_remote_url
from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError
from scrapers.store_templates import detect_variant_mismatch

logger = logging.getLogger(__name__)

__all__ = [
    "EXCLUDED_HOST_SUFFIXES",
    "GlobalFinder",
    "is_excluded_host",
    "is_non_product_url",
]

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)
_MODEL_CODE_RE = re.compile(r"\b[A-Za-z]{1,6}-?\d{2,}[A-Za-z0-9-]*\b")

# Verified against SearXNG /config shortcuts. Engine selection uses bang tokens (GET 'engines' is ignored).
SEARXNG_ENGINE_SHORTCUTS: dict[str, str] = {
    "google cse": "goc",
    "google": "go",
    "yahoo": "yh",
    "yandex": "yd",
    "duckduckgo": "ddg",
    "bing": "bi",
    "qwant": "qw",
    "mwmbl": "mwm",
    "brave": "br",
    "duckduckgo web": "ddgw",
    "seznam": "szn",
    "yep": "yep",
}

_LOCALE_HOME_RE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/?)?$", re.IGNORECASE)
_NON_PRODUCT_PATH_RE = re.compile(
    r"(?:/collections?(?:/|$)|/categories?(?:/|$)|/product-category/|/price-guides/|"
    r"/c/[^/]+|/search(?:\b|/)|/s\?k=|/sch/|/browse/|/blogs?(?:/|$)|/news(?:/|$)|"
    r"/discover/|/price-list|/sitemap|/tag/|/release[-_]kalender|/release[-_]calendar|"
    r"/mazzi/?$|/prodotti/\d+/\d+/[a-z0-9-]+/?$)",
    re.IGNORECASE,
)
_PUNCT_STRIP_RE = re.compile(r"[!:()\[\]{},;\"'/]+")
_SPACE_COLLAPSE_RE = re.compile(r"\s+")
_QUERY_FILLER_WORDS: frozenset[str] = frozenset(
    {"edition", "version", "all", "the", "and", "for", "with", "of", "buy", "price"}
)


def _clean_query_text(name: str) -> str:
    cleaned = _PUNCT_STRIP_RE.sub(" ", name)
    return _SPACE_COLLAPSE_RE.sub(" ", cleaned).strip()


def _stem_token(tok: str) -> str:
    low = tok.lower()
    if len(low) > 3 and low.endswith("s"):
        return low[:-1]
    return low


def _build_drilldown_query(product_name: str, cat_title: str, cat_url: str) -> str:
    """Subtract generic category tokens from product name to isolate distinctive model words."""
    cat_tokens = {
        _stem_token(t)
        for t in _TOKEN_RE.findall(f"{cat_title} {urlparse(cat_url).path}")
    }
    raw_words = [
        w.strip("-_")
        for w in _clean_query_text(product_name).replace("-", " ").split()
        if len(w.strip("-_")) >= 2
    ]
    distinctive: list[str] = []
    seen: set[str] = set()
    for w in raw_words:
        stem = _stem_token(w)
        if stem in seen or stem in _QUERY_FILLER_WORDS:
            continue
        if stem in cat_tokens:
            continue
        seen.add(stem)
        distinctive.append(w)

    if not distinctive:
        distinctive = [
            w for w in raw_words if w.lower() not in _QUERY_FILLER_WORDS
        ][-3:] or raw_words[-3:]
    return " ".join(distinctive[:4])


def _is_candidate_url_valid(url: str, blocked_domains: list[str]) -> bool:
    return is_valid_product_candidate_url(url, blocked_domains)


def _url_slug_score(product: Product, url: str) -> float:
    target_tokens = {
        t.lower()
        for t in _TOKEN_RE.findall(product.name.replace("-", " "))
        if t.lower() not in _QUERY_FILLER_WORDS
    }
    if not target_tokens:
        return 0.0
    path = urlparse(url).path.lower().replace("-", " ").replace("_", " ")
    hits = sum(1 for tok in target_tokens if tok in path)
    return hits / len(target_tokens)


def _deterministic_match_score(product: Product, item: dict[str, Any]) -> float:
    target_tokens = set(_TOKEN_RE.findall(product.name.lower()))
    if product.identifier:
        target_tokens.update(_TOKEN_RE.findall(product.identifier.lower()))
    if not target_tokens:
        return 0.0
    haystack = f"{item.get('title', '')} {item.get('snippet', '')} {item.get('url', '')}".lower()
    hits = sum(1 for tok in target_tokens if tok in haystack)
    return hits / len(target_tokens)


def _valid_http_result_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in {"http", "https"} and bool(p.hostname) and not url.startswith("http:///")


_COUNTRY_LANG_TAG: dict[str, str] = {
    "IT": "it-IT", "DE": "de-DE", "AT": "de-AT", "FR": "fr-FR", "ES": "es-ES",
    "NL": "nl-NL", "PL": "pl-PL", "PT": "pt-PT", "GB": "en-GB", "UK": "en-GB",
    "IE": "en-IE", "US": "en-US", "CH": "de-CH", "BE": "fr-BE", "SE": "sv-SE",
}


class GlobalFinder:
    """Autonomous multi-market discovery: SearXNG bangs + official search/shopping APIs + storefront JSON."""

    def __init__(
        self,
        settings: Settings,
        llm_client: LLMClient | None = None,
        *,
        storefront_client: StorefrontSearchClient | None = None,
        shop_catalog_client: ShopCatalogClient | None = None,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client or LLMClient(settings)
        self.storefront_client = storefront_client or StorefrontSearchClient()
        self.shop_catalog_client = shop_catalog_client or ShopCatalogClient(settings.shop_catalog_url)
        self._unresponsive_engines: dict[str, str] = {}
        self._engine_hit_counts: dict[str, int] = {}

    def _searxng_engine_names(self) -> list[str]:
        raw = [e.strip() for e in self.settings.searxng_engines.split(",") if e.strip()]
        return raw or ["yahoo", "yandex"]

    def _searxng_bang_query(self, query: str, engine_name: str) -> str:
        name = engine_name.strip().lower()
        shortcut = SEARXNG_ENGINE_SHORTCUTS.get(name)
        if not shortcut or not query.strip():
            return query.strip()
        # Trailing bang keeps 'site:...' prefixes intact for parsers and mocks, and SearXNG honors it.
        if f"!{shortcut}" in query.lower():
            return query.strip()
        return f"{query.strip()} !{shortcut}"

    async def search_searxng(
        self,
        query: str,
        *,
        limit: int = 12,
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
        engine: str | None = None,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        engine_names = [engine] if engine else self._searxng_engine_names()
        sem = asyncio.Semaphore(3)

        async def _one_eng(eng_name: str) -> list[dict[str, Any]]:
            q_str = self._searxng_bang_query(query, eng_name)
            async with sem:
                try:
                    endpoint = f"{self.settings.searxng_url.rstrip('/')}/search"
                    params: dict[str, str] = {
                        "q": q_str,
                        "format": "json",
                        "categories": "general",
                    }
                    if pageno > 1:
                        params["pageno"] = str(pageno)
                    if language:
                        params["language"] = language
                    resp = await http.get(endpoint, params=params)
                    resp.raise_for_status()
                    payload = resp.json()
                    for uname, reason in (payload.get("unresponsive_engines") or []):
                        self._unresponsive_engines[str(uname)] = str(reason)[:80]
                    cleaned: list[dict[str, Any]] = []
                    for item in payload.get("results", []) or []:
                        url = str(item.get("url") or "").strip()
                        if not _valid_http_result_url(url):
                            continue
                        real_engine = str(item.get("engine") or eng_name).strip()
                        cleaned.append(
                            {
                                "url": url,
                                "title": str(item.get("title") or "").strip()[:300],
                                "snippet": str(item.get("content") or "").strip()[:400],
                                "engine": real_engine,
                                "source": f"searxng:{real_engine}",
                            }
                        )
                        self._engine_hit_counts[real_engine] = self._engine_hit_counts.get(real_engine, 0) + 1
                    return cleaned
                except Exception as exc:
                    self._unresponsive_engines[eng_name] = type(exc).__name__
                    logger.warning("SearXNG engine %s failed on p%d (%s)", eng_name, pageno, type(exc).__name__)
                    return []

        try:
            batches = await asyncio.gather(*(_one_eng(e) for e in engine_names))
            return self._dedupe_items(batches, limit)
        finally:
            if owns_client:
                await http.aclose()

    async def search_brave(
        self,
        query: str,
        *,
        limit: int = 12,
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
        country_code: str | None = None,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        api_key = self.settings.brave_search_api_key.strip()
        if not api_key:
            return []
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            params: dict[str, Any] = {
                "q": query,
                "count": min(20, max(1, limit)),
                "offset": max(0, pageno - 1),
            }
            if country_code:
                cc = country_code.strip().upper()
                params["country"] = "GB" if cc == "UK" else cc
            if language:
                params["search_lang"] = language.split("-")[0].lower()
            resp = await http.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={
                    "X-Subscription-Token": api_key,
                    "Accept": "application/json",
                },
                params=params,
            )
            resp.raise_for_status()
            payload = resp.json()
            results = (payload.get("web") or {}).get("results") or []
            cleaned: list[dict[str, Any]] = []
            for item in results:
                url = str(item.get("url") or "").strip()
                if not _valid_http_result_url(url):
                    continue
                cleaned.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or "").strip()[:300],
                        "snippet": str(item.get("description") or "").strip()[:400],
                        "engine": "brave",
                        "source": "brave_api",
                    }
                )
            return cleaned[:limit]
        except Exception as exc:
            logger.warning("Brave Search API failed on p%d (%s)", pageno, type(exc).__name__)
            return []
        finally:
            if owns_client:
                await http.aclose()

    async def search_serper(
        self,
        query: str,
        *,
        limit: int = 12,
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
        country_code: str | None = None,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        api_key = self.settings.serper_api_key.strip()
        if not api_key:
            return []
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            body: dict[str, Any] = {
                "q": query,
                "num": min(20, max(1, limit)),
                "page": max(1, pageno),
            }
            if country_code:
                body["gl"] = country_code.strip().lower()
            if language:
                body["hl"] = language.split("-")[0].lower()
            resp = await http.post(
                "https://google.serper.dev/search",
                headers={
                    "X-API-KEY": api_key,
                    "Content-Type": "application/json",
                },
                json=body,
            )
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("organic") or []
            cleaned: list[dict[str, Any]] = []
            for item in results:
                url = str(item.get("link") or "").strip()
                if not _valid_http_result_url(url):
                    continue
                cleaned.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or "").strip()[:300],
                        "snippet": str(item.get("snippet") or "").strip()[:400],
                        "engine": "serper",
                        "source": "serper_web",
                    }
                )
            return cleaned[:limit]
        except Exception as exc:
            logger.warning("Serper search failed on p%d (%s)", pageno, type(exc).__name__)
            return []
        finally:
            if owns_client:
                await http.aclose()

    async def search_serper_shopping(
        self,
        query: str,
        *,
        limit: int = 40,
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
        country_code: str | None = None,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        """Official Google Shopping results via Serper /shopping (direct merchant offers)."""
        api_key = self.settings.serper_api_key.strip()
        if not api_key or not self.settings.serper_shopping:
            return []
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            body: dict[str, Any] = {"q": query, "num": min(100, max(1, limit)), "page": max(1, pageno)}
            if country_code:
                body["gl"] = country_code.strip().lower()
            if language:
                body["hl"] = language.split("-")[0].lower()
            resp = await http.post(
                "https://google.serper.dev/shopping",
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json=body,
            )
            resp.raise_for_status()
            payload = resp.json()
            cleaned: list[dict[str, Any]] = []
            for item in payload.get("shopping") or []:
                url = str(item.get("link") or "").strip()
                if not _valid_http_result_url(url):
                    continue
                price_txt = str(item.get("price") or "").strip()
                merchant = str(item.get("source") or "").strip()
                delivery = str(item.get("delivery") or "").strip()
                snippet_parts = [p for p in (price_txt, merchant, delivery) if p]
                cleaned.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or "").strip()[:300],
                        "snippet": " | ".join(snippet_parts)[:400],
                        "engine": "serper_shopping",
                        "source": "serper_shopping",
                        "merchant_hint": merchant[:200],
                    }
                )
            return cleaned[:limit]
        except Exception as exc:
            logger.warning("Serper shopping failed on p%d (%s)", pageno, type(exc).__name__)
            return []
        finally:
            if owns_client:
                await http.aclose()

    @staticmethod
    def _dedupe_items(batches: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        sources_by_key: dict[str, set[str]] = {}
        for batch in batches:
            for item in batch:
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                key = canonicalize_url(unwrap_redirect_url(url)) or url
                if key not in seen:
                    seen[key] = dict(item)
                    order.append(key)
                    sources_by_key[key] = set()
                src = item.get("source")
                if src:
                    sources_by_key[key].add(str(src))
                if len(order) >= max(limit * 4, limit) and all(k in sources_by_key for k in order[:limit]):
                    # Continue scanning remaining batches only to enrich sources? Cap work sensibly.
                    pass
        out: list[dict[str, Any]] = []
        for key in order[:limit]:
            item = seen[key]
            srcs = sorted(sources_by_key.get(key) or set())
            if srcs:
                item["sources"] = srcs
            out.append(item)
        return out

    async def search_web(
        self,
        query: str,
        *,
        limit: int = 12,
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
        country_code: str | None = None,
        language: str | None = None,
        merge_all: bool = False,
    ) -> list[dict[str, Any]]:
        mode = self.settings.search_provider
        has_brave = bool(self.settings.brave_search_api_key.strip())
        has_serper = bool(self.settings.serper_api_key.strip())

        if merge_all:
            # Discovery mode: query all active sources so coverage matches manual multi-engine research.
            tasks: list[Any] = []
            if mode != "brave" and mode != "serper":
                tasks.append(self.search_searxng(query, limit=limit, pageno=pageno, client=client, language=language))
            if mode != "searxng" and mode != "serper" and has_brave:
                tasks.append(self.search_brave(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language))
            if mode != "searxng" and mode != "brave" and has_serper:
                tasks.append(self.search_serper(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language))
            batches = await asyncio.gather(*tasks) if tasks else []
            return self._dedupe_items(list(batches), limit)

        if mode == "searxng":
            return await self.search_searxng(query, limit=limit, pageno=pageno, client=client, language=language)
        if mode == "brave":
            return await self.search_brave(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language)
        if mode == "serper":
            return await self.search_serper(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language)
        if mode == "hybrid":
            tasks = [self.search_searxng(query, limit=limit, pageno=pageno, client=client, language=language)]
            if has_brave:
                tasks.append(self.search_brave(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language))
            if has_serper:
                tasks.append(self.search_serper(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language))
            batches = await asyncio.gather(*tasks)
            return self._dedupe_items(list(batches), limit)

        # mode == "auto" default (dossier/non-discovery): official APIs first, SearXNG fallback if empty.
        official_tasks = []
        if has_brave:
            official_tasks.append(self.search_brave(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language))
        if has_serper:
            official_tasks.append(self.search_serper(query, limit=limit, pageno=pageno, client=client, country_code=country_code, language=language))
        if official_tasks:
            batches = await asyncio.gather(*official_tasks)
            merged = self._dedupe_items(list(batches), limit)
            if merged:
                return merged
        return await self.search_searxng(query, limit=limit, pageno=pageno, client=client, language=language)

    def build_queries(self, product: Product, country_code: str) -> list[str]:
        base = _clean_query_text(product.name)
        cc = country_code.strip().upper()
        queries: list[str] = []

        ident = (product.identifier or "").strip()
        gtin_ident = validate_numeric_gtin(ident)
        if gtin_ident:
            # Exact barcode queries without extra words mirror manual EAN searches.
            queries.extend([gtin_ident, f"{gtin_ident} prezzo", f"{gtin_ident} buy price"])
        elif ident:
            clean_ident = validate_gtin(ident) or ident
            queries.extend([f'"{clean_ident}"', clean_ident])

        queries.append(f"{base} buy price")

        local_templates = {
            "IT": f"{base} prezzo acquista",
            "DE": f"{base} kaufen preis",
            "AT": f"{base} kaufen preis",
            "FR": f"{base} acheter prix",
            "ES": f"{base} comprar precio",
            "NL": f"{base} kopen prijs",
            "PL": f"{base} cena kupić",
            "PT": f"{base} comprar preço",
            "GB": f"{base} buy price UK",
            "US": f"{base} buy price",
        }
        if cc in local_templates:
            queries.append(local_templates[cc])

        if is_eu_area(cc):
            for code in ("DE", "FR", "ES"):
                if code != cc:
                    queries.append(local_templates[code])

        compact_words = [w for w in base.split() if w.lower() not in _QUERY_FILLER_WORDS]
        if len(compact_words) >= 3 and len(compact_words) < len(base.split()):
            short_base = " ".join(compact_words)
            queries.append(f"{short_base} buy price")
            if is_eu_area(cc):
                queries.append(f"{short_base} kaufen")

        model_codes = list(dict.fromkeys(m.group(0) for m in _MODEL_CODE_RE.finditer(base)))[:2]
        for mc in model_codes:
            if gtin_ident and gtin_ident in mc:
                continue
            queries.append(f"{mc} buy price")

        return list(dict.fromkeys(q for q in queries if q and q.strip()))

    @staticmethod
    def _region_bonus(domain: str, dest_country: str) -> float:
        origin = infer_origin_country(domain)
        if not origin:
            return 0.0
        dest = dest_country.strip().upper()
        if origin == dest:
            return 0.25
        if is_eu_area(dest) and is_eu_area(origin):
            return 0.20
        return 0.0

    @staticmethod
    def _lang_for_country(cc: str) -> str:
        return _COUNTRY_LANG_TAG.get(cc.strip().upper(), "en")

    async def discover_offers(
        self,
        session: Session,
        product: Product,
        preferences: UserPreferences,
        *,
        max_offers: int = 45,
        max_drilldowns: int = 15,
        client: httpx.AsyncClient | None = None,
        run_drilldowns: bool = True,
        deep: bool = False,
    ) -> list[Offer]:
        assert product.id is not None
        self._unresponsive_engines = {}
        self._engine_hit_counts = {}
        country = product.country_code_override or preferences.country_code or self.settings.default_country_code
        dest_lang = self._lang_for_country(country)
        queries = self.build_queries(product, country)
        blocked_domains = preferences.blocked_domains or []
        is_initial = product.last_scraped_at is None and product.last_discovery_at is None

        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            seen_canonical: set[str] = set()
            candidates: list[dict[str, Any]] = []
            candidate_sources: dict[str, set[str]] = {}
            comparison_hits: list[dict[str, str]] = []
            comparison_seen: set[str] = set()
            drilldown_domains: dict[str, dict[str, Any]] = {}
            best_slug_by_domain: dict[str, float] = {}
            domain_scores: dict[str, float] = {}

            def _ingest_item(item: dict[str, Any], *, track_drilldown: bool, extra_source: str | None = None) -> None:
                raw_url = str(item.get("url") or "").strip()
                unwrapped = unwrap_redirect_url(raw_url)
                canonical = canonicalize_url(unwrapped) or unwrapped
                if not _valid_http_result_url(canonical):
                    return
                domain = extract_domain(canonical)
                if not domain or is_excluded_host(domain):
                    if domain and is_comparison_host(domain) and canonical not in comparison_seen and len(comparison_hits) < 8:
                        match_sc = _deterministic_match_score(product, item)
                        gtin_hit = bool(product.identifier and product.identifier in f"{item.get('title', '')} {canonical}")
                        if match_sc >= 0.25 or gtin_hit:
                            comparison_seen.add(canonical)
                            comparison_hits.append({"url": canonical, "title": item.get("title", "")[:200], "domain": domain})
                    return

                if any(
                    (b := extract_domain(bd)) and (domain == b or domain.endswith(f".{b}"))
                    for bd in blocked_domains
                ):
                    return

                match_score = _deterministic_match_score(product, item)
                slug_score = _url_slug_score(product, canonical)
                best_slug_by_domain[domain] = max(best_slug_by_domain.get(domain, 0.0), slug_score)
                dom_score = match_score * 0.7 + slug_score * 0.3 + self._region_bonus(domain, country)
                domain_scores[domain] = max(domain_scores.get(domain, 0.0), dom_score)

                if not _is_candidate_url_valid(canonical, blocked_domains):
                    if track_drilldown and match_score >= 0.30:
                        prev = drilldown_domains.get(domain)
                        if prev is None or match_score > prev["score"]:
                            drilldown_domains[domain] = {
                                "url": canonical,
                                "title": item.get("title", ""),
                                "score": match_score,
                            }
                    return

                flag = detect_variant_mismatch(
                    product.name,
                    item.get("title", ""),
                    canonical,
                    product_identifier=product.identifier,
                )
                if flag in {
                    "variant_mismatch:display_or_bundle",
                    "variant_mismatch:gtin_mismatch",
                    "variant_mismatch:asin_mismatch",
                    "variant_mismatch:accessory_for_product",
                }:
                    return

                # Feed drill-down hints from shallow slug pages on promising retail domains.
                if track_drilldown and slug_score < 0.65 and match_score >= 0.30:
                    prev = drilldown_domains.get(domain)
                    if prev is None or match_score > prev["score"]:
                        drilldown_domains[domain] = {
                            "url": canonical,
                            "title": item.get("title", ""),
                            "score": match_score,
                        }

                src_label = extra_source or str(item.get("source") or item.get("engine") or "search")
                if canonical in seen_canonical:
                    candidate_sources.setdefault(canonical, set()).add(src_label)
                    for s in item.get("sources") or []:
                        candidate_sources[canonical].add(str(s))
                    return
                seen_canonical.add(canonical)
                entry = dict(item)
                entry["url"] = canonical
                candidates.append(entry)
                srcs = {src_label}
                for s in item.get("sources") or []:
                    srcs.add(str(s))
                candidate_sources[canonical] = srcs

            sem = asyncio.Semaphore(2)

            async def _run_web(query: str, pageno: int, lang: str | None) -> list[dict[str, Any]]:
                async with sem:
                    return await self.search_web(
                        query,
                        limit=30,
                        pageno=pageno,
                        client=http,
                        country_code=country,
                        language=lang,
                        merge_all=True,
                    )

            # Wave 1: exact GTIN / local destination query / core buy query (highest signal, cheapest).
            base_clean = _clean_query_text(product.name)
            local_first = queries[0]
            wave1_specs: list[tuple[str, int, str]] = []
            gtin_val = validate_numeric_gtin(product.identifier)
            if gtin_val:
                wave1_specs.append((gtin_val, 1, dest_lang))
            local_templates_hint = {
                "IT": f"{base_clean} prezzo acquista",
                "DE": f"{base_clean} kaufen preis",
                "AT": f"{base_clean} kaufen preis",
                "FR": f"{base_clean} acheter prix",
                "ES": f"{base_clean} comprar precio",
                "NL": f"{base_clean} kopen prijs",
            }
            local_q = local_templates_hint.get(country, f"{base_clean} buy price")
            wave1_specs.extend([(local_q, 1, dest_lang), (f"{base_clean} buy price", 1, dest_lang)])

            seen_specs: set[tuple[str, int]] = set()

            async def _execute_wave(specs: list[tuple[str, int, str]], *, include_shopping_queries: list[str] | None = None) -> None:
                filtered: list[tuple[str, int, str]] = []
                for q, pg, lg in specs:
                    key = (q.lower(), pg)
                    if key in seen_specs or len(filtered) >= (28 if deep else 16):
                        continue
                    seen_specs.add(key)
                    filtered.append((q, pg, lg))
                web_batches = await asyncio.gather(*(_run_web(q, pg, lg) for q, pg, lg in filtered))
                for batch in web_batches:
                    for item in batch:
                        _ingest_item(item, track_drilldown=True)

                if include_shopping_queries:
                    shop_tasks = [
                        self.search_serper_shopping(
                            sq,
                            limit=40,
                            client=http,
                            country_code=country,
                            language=lg,
                        )
                        for sq, lg in include_shopping_queries[:3]
                    ]
                    if shop_tasks:
                        shop_batches = await asyncio.gather(*shop_tasks)
                        for sb in shop_batches:
                            for item in sb:
                                _ingest_item(item, track_drilldown=True, extra_source="serper:shopping")

            shop_seeds: list[tuple[str, str]] = (
                [(gtin_val, dest_lang), (local_q, dest_lang)] if gtin_val else [(local_q, dest_lang), (f"{base_clean} buy price", dest_lang)]
            )
            await _execute_wave(wave1_specs, include_shopping_queries=shop_seeds)

            # Wave 2: broader multi-market coverage on initial/deep discovery or low recall.
            min_domains_target = 18 if (is_initial or deep) else 10
            distinct_cand_domains = {extract_domain(c["url"]) for c in candidates}
            if len(distinct_cand_domains) < min_domains_target or deep or is_initial:
                wave2: list[tuple[str, int, str]] = []
                for q in queries:
                    lang = dest_lang
                    low = q.lower()
                    if "kaufen" in low:
                        lang = "de-DE"
                    elif "acheter" in low:
                        lang = "fr-FR"
                    elif "comprar" in low:
                        lang = "es-ES"
                    wave2.append((q, 1, lang))
                for q in queries[:4]:
                    wave2.append((q, 2, dest_lang))
                await _execute_wave(wave2)

            # Round 2: generic site:<domain> drill-down on promising retail domains.
            if run_drilldowns and max_drilldowns > 0:
                pending_domains = [
                    (dom, meta)
                    for dom, meta in drilldown_domains.items()
                    if best_slug_by_domain.get(dom, 0.0) < 0.70
                ]
                pending_domains.sort(
                    key=lambda pair: pair[1]["score"] + self._region_bonus(pair[0], country),
                    reverse=True,
                )
                cap = max_drilldowns if (is_initial or deep) else min(max_drilldowns, 8)
                drill_specs: list[tuple[str, int, str]] = []
                for dom, meta in pending_domains[:cap]:
                    core_q = _build_drilldown_query(product.name, meta["title"], meta["url"])
                    if core_q:
                        drill_specs.append((f"site:{dom} {core_q}", 1, dest_lang))
                if drill_specs:
                    await _execute_wave(drill_specs)

            # Public storefront JSON search (Shopify Suggest / WooCommerce Store API) on discovered retail domains.
            storefront_hits = 0
            if self.settings.enable_storefront_discovery and domain_scores:
                skip_plat_probe = {"amazon.com", "amazon.it", "amazon.de", "amazon.co.uk", "ebay.com", "ebay.it"}
                ranked_domains = sorted(
                    (
                        (dom, sc)
                        for dom, sc in domain_scores.items()
                        if dom not in skip_plat_probe
                        and not is_excluded_host(dom)
                        and not dom.endswith((".gov", ".edu", ".org"))
                        and not any(extract_domain(b) == dom or dom.endswith(f".{extract_domain(b)}") for b in blocked_domains if extract_domain(b))
                    ),
                    key=lambda pair: pair[1],
                    reverse=True,
                )[: max(0, min(self.settings.storefront_max_domains, 40))]
                store_q = gtin_val or _build_drilldown_query(product.name, base_clean, "https://x.example") or base_clean[:80]
                # Query by core title words for better catalog recall than EAN alone on platforms without EAN search.
                core_words = " ".join([w for w in base_clean.split() if w.lower() not in _QUERY_FILLER_WORDS][:5])
                if len(core_words) >= 4:
                    store_q = core_words

                async def _probe_store(dom: str) -> tuple[str | None, list[dict[str, str]]]:
                    try:
                        return await self.storefront_client.discover_domain(dom, store_q, client=http, limit=8)
                    except Exception:
                        return None, []

                if ranked_domains:
                    # Batch probes in groups of 8 to avoid thundering herd.
                    for start in range(0, len(ranked_domains), 8):
                        chunk = ranked_domains[start:start + 8]
                        results = await asyncio.gather(*(_probe_store(dom) for dom, _sc in chunk))
                        for (dom, _sc), (plat, items) in zip(chunk, results):
                            if not plat:
                                continue
                            for it in items:
                                before_n = len(candidates)
                                _ingest_item(it, track_drilldown=False, extra_source=f"storefront:{plat}")
                                if len(candidates) > before_n:
                                    storefront_hits += 1

            # Official Shopify Shop MCP catalog search across millions of independent shops (keyless).
            # Treated strictly as candidate URLs: fuzzy non-matches are filtered by token overlap + page GTIN.
            shop_catalog_hits = 0
            if self.settings.enable_shop_catalog_discovery and (is_initial or deep or len(candidates) < 30):
                catalog_queries = [f"{base_clean}"[:120]]
                if gtin_val:
                    catalog_queries.append(gtin_val)

                async def _run_catalog(cq: str) -> list[dict[str, Any]]:
                    try:
                        return await self.shop_catalog_client.search(
                            cq,
                            country_code=country,
                            currency=(product.currency or preferences.target_currency or "EUR"),
                            product_name=product.name,
                            product_identifier=product.identifier,
                            limit=25,
                            client=http,
                        )
                    except Exception:
                        return []

                catalog_batches = await asyncio.gather(*(_run_catalog(cq) for cq in catalog_queries))
                for batch in catalog_batches:
                    for item in batch:
                        # Strict token overlap required so fuzzy catalog queries never inject unrelated items.
                        if _deterministic_match_score(product, item) < 0.40:
                            continue
                        before_n = len(candidates)
                        _ingest_item(item, track_drilldown=False, extra_source="shop_catalog")
                        if len(candidates) > before_n:
                            shop_catalog_hits += 1

            total_raw_candidates = len(candidates)
            if not candidates:
                self._save_discovery_summary(
                    product,
                    country=country,
                    comparison_hits=comparison_hits,
                    queries_count=len(seen_specs),
                    raw_candidates=0,
                    selected_count=0,
                    storefront_hits=0,
                    shop_catalog_hits=shop_catalog_hits,
                )
                session.add(product)
                session.commit()
                return []

            # Rank candidates: GTIN exact mentions, storefront/Shopping structured hits, slug & market affinity.
            def _rank_score(item: dict[str, Any]) -> float:
                url = item["url"]
                slug = _url_slug_score(product, url)
                det = _deterministic_match_score(product, item)
                reg = self._region_bonus(extract_domain(url), country)
                srcs = candidate_sources.get(url, set())
                gtin_bonus = 1.0 if (gtin_val and (gtin_val in f"{item.get('title', '')} {url}")) else 0.0
                struct_bonus = 0.45 if any(s.startswith("storefront:") or s == "shop_catalog" for s in srcs) else 0.0
                shop_bonus = 0.25 if any("shopping" in s for s in srcs) else 0.0
                return slug * 0.45 + det * 0.35 + reg + gtin_bonus + struct_bonus + shop_bonus

            candidates.sort(key=_rank_score, reverse=True)

            llm_urls: list[str] = []
            if self.llm_client.enabled:
                try:
                    llm_input = [
                        {"url": c["url"], "title": c.get("title", ""), "snippet": c.get("snippet", "")}
                        for c in candidates[:120]
                    ]
                    matches = await self.llm_client.match_product_entities(
                        session,
                        product_name=product.name,
                        identifier=product.identifier,
                        candidates=llm_input,
                    )
                    for m in matches:
                        url = str(m.get("url") or "").strip()
                        conf = float(m.get("confidence", 0.0) or 0.0)
                        if url in seen_canonical and conf >= 0.65:
                            llm_urls.append(url)
                except TokenBudgetExceededError:
                    logger.warning("Token budget exhausted; using deterministic entity matching")
                except Exception as exc:
                    logger.warning("LLM entity matching failed (%s); using deterministic matching", type(exc).__name__)

            deterministic_urls: list[str] = []
            for item in candidates:
                url = item["url"]
                det = _deterministic_match_score(product, item)
                srcs = candidate_sources.get(url, set())
                exact_gtin = bool(gtin_val and gtin_val in f"{item.get('title', '')} {item.get('snippet', '')} {url}")
                has_struct = any(s.startswith("storefront:") or "shopping" in s for s in srcs)
                if exact_gtin or det >= 0.40 or (has_struct and det >= 0.20):
                    deterministic_urls.append(url)

            # Union of LLM high-confidence matches and deterministic high-signal matches, ranked consistently.
            matched_set = set(llm_urls) | set(deterministic_urls)
            ordered_matched = [item for item in candidates if item["url"] in matched_set]

            # Round-robin across distinct retail domains so scraping budget covers all shops first.
            by_url_item = {item["url"]: item for item in ordered_matched}
            first_per_domain: list[str] = []
            extra_urls: list[str] = []
            seen_domains: set[str] = set()
            domain_counts: dict[str, int] = {}
            for item in ordered_matched:
                url = item["url"]
                dom = extract_domain(url)
                domain_counts[dom] = domain_counts.get(dom, 0) + 1
                if dom not in seen_domains:
                    seen_domains.add(dom)
                    first_per_domain.append(url)
                elif domain_counts[dom] <= 2:
                    extra_urls.append(url)
            matched_urls = (first_per_domain + extra_urls)[:max_offers]
            _ = by_url_item

            existing_offers = {
                off.url: off
                for off in session.exec(select(Offer).where(Offer.product_id == product.id)).all()
            }
            existing_by_canon: dict[str, Offer] = {}
            for off in existing_offers.values():
                c = canonicalize_url(off.url) or off.url
                existing_by_canon.setdefault(c, off)

            created_or_kept: list[Offer] = []
            seen_result_ids: set[str] = set()
            for url in matched_urls[:max_offers]:
                existing = existing_offers.get(url) or existing_by_canon.get(url)
                if existing is not None:
                    key = existing.url
                    if key not in seen_result_ids:
                        seen_result_ids.add(key)
                        created_or_kept.append(existing)
                    continue
                item = next((c for c in candidates if c["url"] == url), None)
                if item is None:
                    continue
                src_list = sorted(candidate_sources.get(url) or {"search"})
                source_str = ",".join(src_list)[:120]
                title_clean = (item.get("title") or extract_domain(url)).strip()[:400]
                offer = Offer(
                    product_id=product.id,
                    url=url,
                    domain=extract_domain(url),
                    title=title_clean,
                    currency=product.currency,
                    extraction_method="discovery",
                    discovery_source=source_str,
                )
                session.add(offer)
                existing_offers[url] = offer
                existing_by_canon[url] = offer
                created_or_kept.append(offer)

            self._save_discovery_summary(
                product,
                country=country,
                comparison_hits=comparison_hits,
                queries_count=len(seen_specs),
                raw_candidates=total_raw_candidates,
                selected_count=len(created_or_kept),
                storefront_hits=storefront_hits,
                shop_catalog_hits=shop_catalog_hits,
            )
            product.last_discovery_at = utcnow()
            product.updated_at = utcnow()
            session.add(product)
            session.commit()
            for off in created_or_kept:
                session.refresh(off)
            return created_or_kept
        finally:
            if owns_client:
                await http.aclose()

    def _save_discovery_summary(
        self,
        product: Product,
        *,
        country: str,
        comparison_hits: list[dict[str, str]],
        queries_count: int,
        raw_candidates: int,
        selected_count: int,
        storefront_hits: int,
        shop_catalog_hits: int = 0,
    ) -> None:
        shortcuts = build_comparison_shortcuts(product.name, product.identifier, country)
        # Max 2 direct comparison product pages first (preferring country TLD match), then evergreen shortcuts.
        tld = country.lower()
        ordered_hits = sorted(comparison_hits, key=lambda h: (0 if h["domain"].endswith(f".{tld}") else 1, h["domain"]))
        direct_links: list[dict[str, str]] = []
        seen_brands: set[str] = set()
        for h in ordered_hits:
            brand = h["domain"].split(".")[0].lower()
            if brand in seen_brands or len(direct_links) >= 2:
                continue
            seen_brands.add(brand)
            direct_links.append({"label": f"{brand} (exact page)", "kind": "comparison", "url": h["url"]})
        for sc in shortcuts:
            if len(direct_links) >= 8:
                break
            if sc["label"].lower() in seen_brands and sc["kind"] == "comparison":
                continue
            direct_links.append(sc)

        providers = list(self.settings.active_search_providers)
        if self.settings.enable_shop_catalog_discovery:
            providers.append("shop_catalog")
        if self.settings.enable_storefront_discovery:
            providers.append("storefront_json")

        summary = {
            "finished_at": utcnow().isoformat(),
            "providers": providers,
            "engines_hit_counts": dict(sorted(self._engine_hit_counts.items())),
            "unresponsive_engines": dict(sorted(self._unresponsive_engines.items())),
            "shop_catalog_error": self.shop_catalog_client.last_error,
            "queries_run": queries_count,
            "candidate_urls_found": raw_candidates,
            "offers_selected": selected_count,
            "storefront_api_matches": storefront_hits,
            "shop_catalog_matches": shop_catalog_hits,
            "comparison_links": direct_links[:8],
        }
        # Assign new dict reference so SQLAlchemy detects JSON mutation.
        product.last_discovery_summary = summary
