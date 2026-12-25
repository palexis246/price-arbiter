from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from urllib.parse import urlparse

import httpx
from sqlmodel import Session, select

from config import Settings
from engine.currency import infer_origin_country, is_eu_area
from models import Offer, Product, UserPreferences, utcnow
from scrapers.anti_ban import UnsafeURLError, extract_domain, validate_remote_url
from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError
from scrapers.store_templates import detect_variant_mismatch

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
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, str]]:
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            endpoint = f"{self.settings.searxng_url.rstrip('/')}/search"
            params: dict[str, str] = {
                "q": query,
                "format": "json",
                "categories": "general",
            }
            if pageno > 1:
                params["pageno"] = str(pageno)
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
            logger.warning("SearXNG query failed (%s, p%d): %s", query, pageno, exc)
            return []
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
    ) -> list[dict[str, str]]:
        api_key = self.settings.brave_search_api_key.strip()
        if not api_key:
            return []
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await http.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={
                    "X-Subscription-Token": api_key,
                    "Accept": "application/json",
                },
                params={
                    "q": query,
                    "count": min(20, max(1, limit)),
                    "offset": max(0, pageno - 1),
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            results = (payload.get("web") or {}).get("results") or []
            cleaned: list[dict[str, str]] = []
            for item in results[:limit]:
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                cleaned.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or "").strip()[:300],
                        "snippet": str(item.get("description") or "").strip()[:400],
                    }
                )
            return cleaned
        except Exception as exc:
            logger.warning("Brave Search query failed (%s, p%d): %s", query, pageno, exc)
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
    ) -> list[dict[str, str]]:
        api_key = self.settings.serper_api_key.strip()
        if not api_key:
            return []
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await http.post(
                "https://google.serper.dev/search",
                headers={
                    "X-API-KEY": api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "q": query,
                    "num": min(20, max(1, limit)),
                    "page": max(1, pageno),
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("organic") or []
            cleaned: list[dict[str, str]] = []
            for item in results[:limit]:
                url = str(item.get("link") or "").strip()
                if not url:
                    continue
                cleaned.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or "").strip()[:300],
                        "snippet": str(item.get("snippet") or "").strip()[:400],
                    }
                )
            return cleaned
        except Exception as exc:
            logger.warning("Serper query failed (%s, p%d): %s", query, pageno, exc)
            return []
        finally:
            if owns_client:
                await http.aclose()

    async def search_web(
        self,
        query: str,
        *,
        limit: int = 12,
        pageno: int = 1,
        client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, str]]:
        mode = self.settings.search_provider
        has_brave = bool(self.settings.brave_search_api_key.strip())
        has_serper = bool(self.settings.serper_api_key.strip())

        def _dedupe(batches: list[list[dict[str, str]]]) -> list[dict[str, str]]:
            seen: set[str] = set()
            merged: list[dict[str, str]] = []
            for batch in batches:
                for item in batch:
                    url = item.get("url", "")
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    merged.append(item)
                    if len(merged) >= limit:
                        return merged
            return merged

        if mode == "searxng":
            return await self.search_searxng(query, limit=limit, pageno=pageno, client=client)
        if mode == "brave":
            return await self.search_brave(query, limit=limit, pageno=pageno, client=client)
        if mode == "serper":
            return await self.search_serper(query, limit=limit, pageno=pageno, client=client)
        if mode == "hybrid":
            tasks = [self.search_searxng(query, limit=limit, pageno=pageno, client=client)]
            if has_brave:
                tasks.append(self.search_brave(query, limit=limit, pageno=pageno, client=client))
            if has_serper:
                tasks.append(self.search_serper(query, limit=limit, pageno=pageno, client=client))
            batches = await asyncio.gather(*tasks)
            return _dedupe(list(batches))

        # mode == "auto": prefer configured official APIs, fall back to SearXNG if empty/unset.
        official_tasks = []
        if has_brave:
            official_tasks.append(self.search_brave(query, limit=limit, pageno=pageno, client=client))
        if has_serper:
            official_tasks.append(self.search_serper(query, limit=limit, pageno=pageno, client=client))
        if official_tasks:
            batches = await asyncio.gather(*official_tasks)
            merged = _dedupe(list(batches))
            if merged:
                return merged
        return await self.search_searxng(query, limit=limit, pageno=pageno, client=client)

    def build_queries(self, product: Product, country_code: str) -> list[str]:
        base = _clean_query_text(product.name)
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

        # Concise core query without filler words catches deep listings buried past page 1.
        compact_words = [w for w in base.split() if w.lower() not in _QUERY_FILLER_WORDS]
        if len(compact_words) >= 3 and len(compact_words) < len(base.split()):
            short_base = " ".join(compact_words)
            queries.append(f"{short_base} buy price")
            if is_eu_area(cc):
                queries.append(f"{short_base} kaufen")

        return list(dict.fromkeys(queries))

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

    async def discover_offers(
        self,
        session: Session,
        product: Product,
        preferences: UserPreferences,
        *,
        max_offers: int = 35,
        max_drilldowns: int = 15,
        client: httpx.AsyncClient | None = None,
    ) -> list[Offer]:
        country = product.country_code_override or preferences.country_code or self.settings.default_country_code
        queries = self.build_queries(product, country)
        blocked_domains = preferences.blocked_domains or []

        search_tasks: list[tuple[str, int]] = [(q, 1) for q in queries]
        # Fetch page 2 for top primary queries (including EU market languages) to reach deep product URLs.
        for q in queries[:4]:
            search_tasks.append((q, 2))

        sem = asyncio.Semaphore(4)

        async def _run_search(query: str, pageno: int) -> list[dict[str, str]]:
            async with sem:
                return await self.search_web(query, limit=30, pageno=pageno, client=client)

        round1_batches = await asyncio.gather(*(_run_search(q, pg) for q, pg in search_tasks))

        seen_urls: set[str] = set()
        candidates: list[dict[str, str]] = []
        drilldown_domains: dict[str, dict[str, Any]] = {}
        best_slug_by_domain: dict[str, float] = {}

        def _ingest_item(item: dict[str, str], *, track_drilldown: bool) -> None:
            raw_url = item["url"]
            parsed = urlparse(raw_url)
            canonical = (
                f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                if parsed.query and "ref" in parsed.query.lower()
                else raw_url
            )
            domain = extract_domain(canonical)
            if not domain or is_excluded_host(domain):
                return
            if any(
                (b := extract_domain(bd)) and (domain == b or domain.endswith(f".{b}"))
                for bd in blocked_domains
            ):
                return
            if canonical.lower().endswith(".pdf"):
                return

            match_score = _deterministic_match_score(product, item)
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

            # Skip obvious display/bulk bundle URLs before filling matcher or offer slots.
            if detect_variant_mismatch(product.name, item.get("title", ""), canonical) == "variant_mismatch:display_or_bundle":
                return

            slug_score = _url_slug_score(product, canonical)
            best_slug_by_domain[domain] = max(best_slug_by_domain.get(domain, 0.0), slug_score)
            if track_drilldown and slug_score < 0.65 and match_score >= 0.30:
                prev = drilldown_domains.get(domain)
                if prev is None or match_score > prev["score"]:
                    drilldown_domains[domain] = {
                        "url": canonical,
                        "title": item.get("title", ""),
                        "score": match_score,
                    }

            if canonical in seen_urls:
                return
            seen_urls.add(canonical)
            entry = dict(item)
            entry["url"] = canonical
            candidates.append(entry)

        for batch in round1_batches:
            for item in batch:
                _ingest_item(item, track_drilldown=True)

        # Round 2: drill down via site:<domain> for retail domains that only surfaced category/shallow pages.
        pending_domains = [
            (dom, meta)
            for dom, meta in drilldown_domains.items()
            if best_slug_by_domain.get(dom, 0.0) < 0.70
        ]
        pending_domains.sort(
            key=lambda pair: pair[1]["score"] + self._region_bonus(pair[0], country),
            reverse=True,
        )
        if pending_domains and max_drilldowns > 0:
            drill_tasks: list[tuple[str, str]] = []
            for dom, meta in pending_domains[:max_drilldowns]:
                core_q = _build_drilldown_query(product.name, meta["title"], meta["url"])
                if core_q:
                    drill_tasks.append((dom, f"site:{dom} {core_q}"))
            if drill_tasks:
                round2_batches = await asyncio.gather(
                    *(_run_search(dq, 1) for _dom, dq in drill_tasks)
                )
                for batch in round2_batches:
                    for item in batch:
                        _ingest_item(item, track_drilldown=False)

        if not candidates:
            return []

        # Prioritize deep product slugs and destination-area markets before capping matcher input.
        candidates.sort(
            key=lambda item: (
                _url_slug_score(product, item["url"]) * 0.5
                + _deterministic_match_score(product, item) * 0.3
                + self._region_bonus(extract_domain(item["url"]), country)
            ),
            reverse=True,
        )

        matched_urls: list[str] = []
        if self.llm_client.enabled:
            try:
                matches = await self.llm_client.match_product_entities(
                    session,
                    product_name=product.name,
                    identifier=product.identifier,
                    candidates=candidates[:120],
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
