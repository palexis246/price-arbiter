from __future__ import annotations

import asyncio
import io
import logging
import re
from typing import Any

import httpx
from pypdf import PdfReader
import trafilatura
from sqlmodel import Session, select

from config import Settings
from database import clear_product_knowledge, index_knowledge_chunk, search_product_knowledge
from discovery.global_finder import GlobalFinder
from models import AskResponse, DossierSchema, Product, ProductDossier, utcnow
from scrapers.anti_ban import RobotsPolicy, UnsafeURLError, validate_remote_url
from scrapers.fallback_llm import LLMClient, TokenBudgetExceededError

logger = logging.getLogger(__name__)


def chunk_text(text: str, *, chunk_size: int = 1800, overlap: int = 200) -> list[str]:
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    chunks: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(length, start + chunk_size)
        chunks.append(cleaned[start:end])
        if end >= length:
            break
        start = max(start + 1, end - overlap)
    return chunks


def extract_pdf_text(pdf_bytes: bytes, *, max_pages: int = 80) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages_text: list[str] = []
    for idx, page in enumerate(reader.pages):
        if idx >= max_pages:
            break
        text = page.extract_text() or ""
        if text.strip():
            pages_text.append(text.strip())
    return "\n\n".join(pages_text)


def extract_article_text(html: str) -> str:
    extracted = trafilatura.extract(
        html,
        include_comments=False,
        include_tables=True,
        no_fallback=False,
    )
    return (extracted or "").strip()


_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HANDLE_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{3,30}\b")
_TDM_OPTOUT_META_RE = re.compile(
    r'<meta[^>]+name=["\'](?:robots|googlebot)["\'][^>]+content=["\'][^"\']*(?:noai|noimageai|nosnippet)',
    re.IGNORECASE,
)


def strip_personal_data(text: str) -> str:
    """Remove author emails and social handles before FTS indexing and LLM prompts (GDPR data minimisation)."""
    cleaned = _EMAIL_RE.sub("[contact removed]", text or "")
    cleaned = _HANDLE_RE.sub("[user]", cleaned)
    return cleaned


def html_allows_text_mining(html_bytes: bytes, headers: dict[str, str] | None = None) -> bool:
    hdr_robots = ""
    if headers:
        hdr_robots = str(headers.get("x-robots-tag") or headers.get("X-Robots-Tag") or "").lower()
    if any(tok in hdr_robots for tok in ("noai", "noimageai")):
        return False
    sample = html_bytes[:60_000].decode("utf-8", errors="ignore")
    return not bool(_TDM_OPTOUT_META_RE.search(sample))


async def _download_bounded(
    url: str,
    *,
    max_bytes: int,
    client: httpx.AsyncClient,
) -> tuple[bytes, str]:
    from urllib.parse import urljoin

    cur = url
    for _hop in range(6):
        safe_url = await asyncio.to_thread(validate_remote_url, cur, resolve_dns=True)
        async with client.stream("GET", safe_url, follow_redirects=False) as resp:
            if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                cur = urljoin(safe_url, resp.headers["location"])
                continue
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").lower()
            chunks: list[bytes] = []
            total = 0
            async for part in resp.aiter_bytes():
                total += len(part)
                if total > max_bytes:
                    raise ValueError(f"Remote resource exceeds {max_bytes} byte limit")
                chunks.append(part)
            return b"".join(chunks), content_type
    raise ValueError("Too many redirects while downloading source")


class DossierBuilder:
    """Collects datasheets (PDF) and reviews, indexes into SQLite FTS5, synthesizes dossier."""

    def __init__(
        self,
        settings: Settings,
        finder: GlobalFinder | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client or LLMClient(settings)
        self.finder = finder or GlobalFinder(settings, llm_client=self.llm_client)
        self.robots_policy = RobotsPolicy()

    async def build_dossier(
        self,
        session: Session,
        product: Product,
        *,
        documents: list[dict[str, str]] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> ProductDossier:
        """Build or refresh a ProductDossier.

        When `documents` is supplied (dicts with source_type, title, url, content),
        remote fetching is skipped so tests and offline workflows can index directly.
        """
        assert product.id is not None
        collected: list[dict[str, str]] = []

        if documents is not None:
            collected = documents
        else:
            collected = await self._fetch_sources(product, client=client)

        clear_product_knowledge(session, product.id)
        chunks_indexed = 0
        sources_meta: list[dict[str, str]] = []
        corpus_sections: list[str] = []

        for doc in collected:
            text = strip_personal_data(doc.get("content", "")).strip()
            if not text:
                continue
            title = doc.get("title", "Source")
            stype = doc.get("source_type", "review")
            url = doc.get("url", "")
            sources_meta.append({"title": title, "source_type": stype, "url": url})
            corpus_sections.append(f"## [{stype.upper()}] {title}\nURL: {url}\n{text}")
            for chunk in chunk_text(text):
                index_knowledge_chunk(
                    session,
                    product_id=product.id,
                    source_type=stype,
                    title=title,
                    source_url=url,
                    content=chunk,
                )
                chunks_indexed += 1

        session.commit()

        corpus = "\n\n".join(corpus_sections)
        # Bound corpus size to leave generous headroom (~4 chars/token safety margin)
        if len(corpus) > 400_000:
            corpus = corpus[:400_000]

        model_used = "deterministic-index"
        token_count = 0
        dossier_data = DossierSchema(
            summary=(
                f"Indexed {chunks_indexed} excerpts from {len(sources_meta)} sources for {product.name}."
                if chunks_indexed
                else f"No datasheets or reviews were retrieved yet for {product.name}."
            ),
            buying_verdict="Use the search box below to query indexed technical specs directly.",
        )

        if corpus and self.llm_client.enabled:
            try:
                dossier_data, token_count = await self.llm_client.synthesize_dossier(
                    session,
                    product_name=product.name,
                    identifier=product.identifier,
                    corpus=corpus,
                )
                model_used = self.settings.llm_model
            except TokenBudgetExceededError:
                logger.warning("Daily token budget exceeded during dossier build for product %d", product.id)
                model_used = "budget-capped-index"
            except Exception as exc:
                logger.warning("Dossier synthesis failed for product %d: %s", product.id, exc)
                model_used = "fallback-index"

        existing = session.exec(
            select(ProductDossier).where(ProductDossier.product_id == product.id)
        ).first()
        now = utcnow()
        if existing is None:
            existing = ProductDossier(product_id=product.id)

        existing.summary = dossier_data.summary
        existing.key_specs = dossier_data.key_specs
        existing.pros = dossier_data.pros
        existing.cons_and_known_issues = dossier_data.cons_and_known_issues
        existing.buying_verdict = dossier_data.buying_verdict
        existing.sources = sources_meta
        existing.chunks_indexed = chunks_indexed
        existing.generated_by_model = model_used
        existing.token_count = token_count
        existing.updated_at = now
        session.add(existing)
        session.commit()
        session.refresh(existing)
        return existing

    async def _fetch_sources(
        self,
        product: Product,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, str]]:
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=20.0,
            headers={"User-Agent": "Mozilla/5.0 (compatible; PriceArbiter/1.0)"},
        )
        collected: list[dict[str, str]] = []
        try:
            pdf_results = await self.finder.search_web(
                f"{product.name} filetype:pdf datasheet OR manual",
                limit=4,
                client=http,
            )
            for item in pdf_results[:2]:
                url = item["url"]
                try:
                    allowed, _ = await self.robots_policy.check(url, enabled=self.settings.respect_robots_txt)
                    if not allowed:
                        continue
                    raw_bytes, ctype = await _download_bounded(
                        url,
                        max_bytes=self.settings.max_pdf_bytes,
                        client=http,
                    )
                    if "pdf" in ctype or url.lower().endswith(".pdf") or raw_bytes[:4] == b"%PDF":
                        text = await asyncio.to_thread(
                            extract_pdf_text, raw_bytes, max_pages=self.settings.max_pdf_pages
                        )
                        if text:
                            collected.append(
                                {
                                    "source_type": "pdf_datasheet",
                                    "title": item["title"] or url,
                                    "url": url,
                                    "content": text,
                                }
                            )
                except (UnsafeURLError, ValueError, Exception) as exc:
                    logger.debug("Skipped PDF source %s: %s", url, exc)

            review_results = await self.finder.search_web(
                f"{product.name} independent review long term issues",
                limit=5,
                client=http,
            )
            for item in review_results[:3]:
                url = item["url"]
                if url.lower().endswith(".pdf"):
                    continue
                try:
                    allowed, _ = await self.robots_policy.check(url, enabled=self.settings.respect_robots_txt)
                    if not allowed:
                        continue
                    raw_bytes, ctype = await _download_bounded(
                        url,
                        max_bytes=self.settings.max_html_bytes,
                        client=http,
                    )
                    if "html" not in ctype and "text" not in ctype:
                        continue
                    if not html_allows_text_mining(raw_bytes):
                        continue
                    text = await asyncio.to_thread(
                        extract_article_text, raw_bytes.decode("utf-8", errors="ignore")
                    )
                    if text:
                        collected.append(
                            {
                                "source_type": "review",
                                "title": item["title"] or url,
                                "url": url,
                                "content": text,
                            }
                        )
                except (UnsafeURLError, ValueError, Exception) as exc:
                    logger.debug("Skipped review source %s: %s", url, exc)
        finally:
            if owns_client:
                await http.aclose()
        return collected

    async def ask(
        self,
        session: Session,
        product: Product,
        question: str,
        *,
        limit: int = 6,
    ) -> AskResponse:
        assert product.id is not None
        hits = search_product_knowledge(session, product.id, question, limit=limit)
        if not hits:
            return AskResponse(
                product_id=product.id,
                question=question,
                answer="No matching excerpts found in the local product index.",
                sources=[],
                used_llm=False,
            )

        if self.llm_client.enabled:
            try:
                answer = await self.llm_client.answer_from_context(
                    session,
                    product_name=product.name,
                    question=question,
                    chunks=hits,
                )
                return AskResponse(
                    product_id=product.id,
                    question=question,
                    answer=answer,
                    sources=hits,
                    used_llm=True,
                )
            except TokenBudgetExceededError:
                logger.warning("Token budget reached; returning raw FTS5 snippets")
            except Exception as exc:
                logger.warning("LLM answer failed (%s); returning raw FTS5 snippets", exc)

        fallback_lines = [f"- {h['title']}: {h['snippet']}" for h in hits[:3]]
        return AskResponse(
            product_id=product.id,
            question=question,
            answer="Top matching excerpts:\n" + "\n".join(fallback_lines),
            sources=hits,
            used_llm=False,
        )
