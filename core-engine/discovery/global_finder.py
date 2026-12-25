from __future__ import annotations

import logging
import re
from typing import Any

from urllib.parse import urlparse

import httpx
from sqlmodel import Session, select

from config import Settings
from engine.currency import is_eu_area
from models import Offer, Product, UserPreferences, utcnow
from scrapers.anti_ban import UnsafeURLError, extract_domain, validate_remote_url
from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError

logger = logging.getLogger(__name__)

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
)

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)


_NON_PRODUCT_PATH_RE = re.compile(
    r"(?:/collections/|/categories?/|/category/|/product-category/|/price-guides/|"
    r"/c/[^/]+|/search\b|/s\?k=|/blogs?/|/news/|/discover/|/price-list|"
    r"/mazzi/?$|/prodotti/\d+/\d+/[a-z0-9-]+/?$)",
    re.IGNORECASE,
)


def is_excluded_host(domain: str) -> bool:
    d = extract_domain(domain)
    return bool(d) and any(d == bad or d.endswith(f".{bad}") for bad in EXCLUDED_HOST_SUFFIXES)

_LOCALE_HOME_RE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/?)?$", re.IGNORECASE)


def is_non_product_url(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path or "/"
    if _LOCALE_HOME_RE.match(path):
        return True
    full_path = f"{path}?{parsed.query}" if parsed.query else path
    return bool(_NON_PRODUCT_PATH_RE.search(full_path))


def _is_candidate_url_valid(url: str, blocked_domains: list[str]) -> bool:
    try:
        validate_remote_url(url, resolve_dns=False)
    except UnsafeURLError:
        return False

    lower_url = url.lower()
    if lower_url.endswith(".pdf"):
        return False
    if is_non_product_url(url):
        return False

    domain = extract_domain(url)
    if not domain or is_excluded_host(domain):
        return False
    for blocked in blocked_domains:
        b = extract_domain(blocked)
        if b and (domain == b or domain.endswith(f".{b}")):
            return False
    return True


def _deterministic_match_score(product: Product, item: dict[str, str]) -> float:
    target_tokens = set(_TOKEN_RE.findall(product.name.lower()))
    if product.identifier:
        target_tokens.update(_TOKEN_RE.findall(product.identifier.lower()))
    if not target_tokens:
        return 0.0
    haystack = f"{item.get('title', '')} {item.get('snippet', '')} {item.get('url', '')}".lower()
    hits = sum(1 for tok in target_tokens if tok in haystack)
    return hits / len(target_tokens)


class GlobalFinder:
    """Autonomous multi-market product discovery using SearXNG + fast entity matching."""

    def __init__(self, settings: Settings, llm_client: LLMClient | None = None) -> None:
        self.settings = settings
        self.llm_client = llm_client or LLMClient(settings)

    async def search_searxng(
        self,
        query: str,
        *,
        limit: int = 12,
        client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, str]]:
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            endpoint = f"{self.settings.searxng_url.rstrip('/')}/search"
            params: dict[str, str] = {"q": query, "format": "json", "categories": "general"}
            if self.settings.searxng_engines.strip():
                params["engines"] = self.settings.searxng_engines.strip()
            resp = await http.get(endpoint, params=params)
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results", [])
            cleaned: list[dict[str, str]] = []
            for item in results[:limit]:
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                cleaned.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or "").strip()[:300],
                        "snippet": str(item.get("content") or "").strip()[:400],
                    }
                )
            return cleaned
        except Exception as exc:
            logger.warning("SearXNG query failed (%s): %s", query, exc)
            return []
        finally:
            if owns_client:
                await http.aclose()

    def build_queries(self, product: Product, country_code: str) -> list[str]:
        base = product.name.strip()
        cc = country_code.strip().upper()
        queries: list[str] = [f"{base} buy price"]
        if product.identifier:
            queries.append(f"{product.identifier} {base}")

        local_templates = {
            "IT": f"{base} prezzo acquista",
            "DE": f"{base} kaufen preis",
            "AT": f"{base} kaufen preis",
            "FR": f"{base} acheter prix",
            "ES": f"{base} comprar precio",
            "NL": f"{base} kopen prijs",
        }
        if cc in local_templates:
            queries.append(local_templates[cc])

        # Search major EU single-market languages automatically when destination is in the EU.
        if is_eu_area(cc):
            for code in ("DE", "FR", "ES"):
                if code != cc:
                    queries.append(local_templates[code])

        return list(dict.fromkeys(queries))

    async def discover_offers(
        self,
        session: Session,
        product: Product,
        preferences: UserPreferences,
        *,
        max_offers: int = 25,
        client: httpx.AsyncClient | None = None,
    ) -> list[Offer]:
        country = product.country_code_override or preferences.country_code or self.settings.default_country_code
        queries = self.build_queries(product, country)

        seen_urls: set[str] = set()
        candidates: list[dict[str, str]] = []
        for q in queries:
            items = await self.search_searxng(q, limit=30, client=client)
            for item in items:
                raw_url = item["url"]
                # Normalize tracking query parameters so identical pages are deduplicated.
                parsed = urlparse(raw_url)
                canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.query and "ref" in parsed.query.lower() else raw_url
                if canonical in seen_urls:
                    continue
                if not _is_candidate_url_valid(canonical, preferences.blocked_domains or []):
                    continue
                seen_urls.add(canonical)
                entry = dict(item)
                entry["url"] = canonical
                candidates.append(entry)

        if not candidates:
            return []

        # Prioritize candidates matching more product tokens before capping the matcher input.
        candidates.sort(key=lambda item: _deterministic_match_score(product, item), reverse=True)

        matched_urls: list[str] = []
        if self.llm_client.enabled:
            try:
                matches = await self.llm_client.match_product_entities(
                    session,
                    product_name=product.name,
                    identifier=product.identifier,
                    candidates=candidates[:60],
                )
                for m in matches:
                    url = str(m.get("url") or "").strip()
                    conf = float(m.get("confidence", 0.0) or 0.0)
                    if url in seen_urls and conf >= 0.65:
                        matched_urls.append(url)
            except TokenBudgetExceededError:
                logger.warning("Token budget exhausted; using deterministic entity matching")
            except Exception as exc:
                logger.warning("LLM entity matching failed (%s); falling back to heuristic matching", exc)

        if not matched_urls:
            scored = sorted(
                ((_deterministic_match_score(product, item), item["url"]) for item in candidates),
                key=lambda x: x[0],
                reverse=True,
            )
            matched_urls = [url for score, url in scored if score >= 0.4][:max_offers]

        meta_by_url = {c["url"]: c for c in candidates}
        assert product.id is not None
        existing_offers = {
            off.url: off
            for off in session.exec(select(Offer).where(Offer.product_id == product.id)).all()
        }

        created_or_kept: list[Offer] = []
        for url in matched_urls[:max_offers]:
            if url in existing_offers:
                created_or_kept.append(existing_offers[url])
                continue
            item = meta_by_url[url]
            offer = Offer(
                product_id=product.id,
                url=url,
                domain=extract_domain(url),
                title=item["title"] or extract_domain(url),
                currency=product.currency,
                extraction_method="discovery",
            )
            session.add(offer)
            created_or_kept.append(offer)

        product.last_discovery_at = utcnow()
        product.updated_at = utcnow()
        session.add(product)
        session.commit()
        for off in created_or_kept:
            session.refresh(off)
        return created_or_kept
