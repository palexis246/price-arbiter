from __future__ import annotations

import json
import logging
import re
from typing import Any

from bs4 import BeautifulSoup, Comment
from openai import AsyncOpenAI
from sqlmodel import Session

from config import Settings
from models import DailyTokenUsage, DossierSchema, StoreKnowledge, utcnow

logger = logging.getLogger(__name__)

# Static system prompts kept identical across calls to maximize provider prompt caching.
NORMALIZE_PRODUCT_SYSTEM_PROMPT = (
    "You normalize noisy product search queries into clean canonical retail product names. "
    "Given raw_name, optional identifier, and optional sample_titles from verified retail pages, "
    "return ONLY a JSON object with keys: "
    "canonical_name (string, clean capitalization and exact product/edition name without store names, "
    "prices, 'buy', 'pre-order', or regional promo labels), "
    "identifier (string|null, only if an exact EAN/UPC/GTIN/MPN is present in the input or consistent "
    "across sample_titles; never invent one), "
    "category (string|null, concise 1-3 word category). "
    "Never change the product edition or invent features that are not in the input."
)

ENTITY_MATCH_SYSTEM_PROMPT = (
    "You are a strict product entity-matching filter. "
    "Given a target product (name and optional EAN/UPC/MPN) and a JSON list of search results, "
    "return ONLY a JSON object with key 'matches': an array of objects containing "
    "{'url': string, 'confidence': number 0..1, 'reason': short string}. "
    "Include only retail listing pages selling the exact target product. "
    "Exclude accessories, spare parts, cables, cases, different storage/model variants, "
    "reviews, forums, and PDFs. Never invent URLs or compute prices."
)

HTML_EXTRACTION_SYSTEM_PROMPT = (
    "You are a structured product-offer extractor. "
    "Read the cleaned storefront HTML snippet and optional store policy context, "
    "and return ONLY a JSON object with these keys: "
    "title (string|null), unit_price (string|null, raw numeric value only), "
    "original_price (string|null), currency (ISO-4217 3-letter code or null), "
    "shipping_cost (string|null, raw numeric value only), "
    "free_shipping_threshold (string|null), in_stock (boolean|null), "
    "on_sale (boolean|null), condition ('new'|'refurbished'|'used'|null), "
    "ships_from_country (ISO-2 code or null), courier (string|null), "
    "delivery_days (integer|null), payment_methods (array of lowercase strings), "
    "store_notes (string|null). "
    "Extract only values explicitly present in the HTML. Never convert currencies, "
    "never add shipping to price, never estimate taxes, and never fabricate missing data."
)

DOSSIER_SYSTEM_PROMPT = (
    "You are a technical product analyst building a factual reference dossier from "
    "manufacturer datasheets, manuals, and independent reviews. "
    "Return ONLY a JSON object with keys: "
    "summary (string, concise 2-4 sentences), "
    "key_specs (object mapping specification names to concise values with units), "
    "pros (array of short factual strings), "
    "cons_and_known_issues (array of short factual strings covering real flaws, limits, or user complaints), "
    "buying_verdict (string, balanced guidance on who should buy or skip). "
    "Stick strictly to facts supported by the provided excerpts. Do not perform price calculations."
)

ASK_SYSTEM_PROMPT = (
    "You answer technical questions about a tracked product strictly using the provided "
    "indexed source excerpts (datasheets, manuals, reviews). Cite source titles inline when "
    "possible. If the excerpts do not contain the answer, say so clearly. "
    "Never calculate prices, discounts, shipping thresholds, or exchange rates."
)


class TokenBudgetExceededError(RuntimeError):
    """Raised when the configured daily LLM token budget has been reached."""


def _today_key() -> str:
    return utcnow().strftime("%Y-%m-%d")


def get_or_create_daily_usage(session: Session, usage_date: str | None = None) -> DailyTokenUsage:
    key = usage_date or _today_key()
    row = session.get(DailyTokenUsage, key)
    if row is None:
        row = DailyTokenUsage(usage_date=key)
        session.add(row)
        session.commit()
        session.refresh(row)
    return row


def has_token_budget(session: Session, settings: Settings, *, estimated_tokens: int = 0) -> bool:
    if settings.daily_token_budget <= 0:
        return True
    usage = get_or_create_daily_usage(session)
    return (usage.total_tokens + max(0, estimated_tokens)) < settings.daily_token_budget


def record_blocked_call(session: Session) -> None:
    usage = get_or_create_daily_usage(session)
    usage.blocked_count += 1
    usage.updated_at = utcnow()
    session.add(usage)
    session.commit()


def record_token_usage(
    session: Session,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    total_tokens: int | None = None,
) -> DailyTokenUsage:
    usage = get_or_create_daily_usage(session)
    usage.prompt_tokens += max(0, prompt_tokens)
    usage.completion_tokens += max(0, completion_tokens)
    usage.cached_tokens += max(0, cached_tokens)
    delta_total = total_tokens if total_tokens is not None else (prompt_tokens + completion_tokens)
    usage.total_tokens += max(0, delta_total)
    usage.request_count += 1
    usage.updated_at = utcnow()
    session.add(usage)
    session.commit()
    session.refresh(usage)
    return usage


def clean_html_for_llm(raw_html: str, *, max_chars: int = 8_000) -> str:
    """Strip scripts, styles, SVGs, comments, and noise while keeping product text."""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup.find_all(["script", "style", "svg", "noscript", "iframe", "canvas", "link", "meta"]):
        tag.decompose()
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    text = soup.get_text(separator="\n")
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    compact = "\n".join(line for line in lines if line)
    if len(compact) > max_chars:
        return compact[:max_chars]
    return compact


def _extract_usage_counts(response: Any) -> tuple[int, int, int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0, 0, 0
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or (prompt + completion))
    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached = int(getattr(details, "cached_tokens", 0) or 0)
    return prompt, completion, cached, total


def _parse_json_object(content: str) -> dict[str, Any]:
    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from LLM response")
    return data


class LLMClient:
    """OpenAI-compatible LLM client with static prompt caching and daily budget guard."""

    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        self.settings = settings
        self._client = client

    @property
    def enabled(self) -> bool:
        return self._client is not None or self.settings.llm_enabled

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            kwargs: dict[str, Any] = {
                "api_key": self.settings.llm_api_key,
                "timeout": self.settings.llm_timeout_seconds,
            }
            if self.settings.llm_base_url.strip():
                kwargs["base_url"] = self.settings.llm_base_url.strip()
            self._client = AsyncOpenAI(**kwargs)
        return self._client

    async def _chat(
        self,
        session: Session,
        *,
        system_prompt: str,
        user_content: str,
        json_mode: bool = True,
        fast_mode: bool = True,
        max_tokens: int = 1200,
    ) -> tuple[str, int]:
        if not self.enabled:
            raise RuntimeError("LLM API key or model is not configured")

        if not has_token_budget(session, self.settings):
            record_blocked_call(session)
            logger.warning(
                "Daily LLM token budget (%d) exhausted; skipping call",
                self.settings.daily_token_budget,
            )
            raise TokenBudgetExceededError("Daily LLM token budget reached")

        kwargs: dict[str, Any] = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.0 if json_mode else 0.2,
            "max_tokens": max_tokens,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if fast_mode:
            kwargs["extra_body"] = {"reasoning_effort": "none"}

        client = self._get_client()
        response = await client.chat.completions.create(**kwargs)
        prompt_t, comp_t, cached_t, total_t = _extract_usage_counts(response)
        record_token_usage(
            session,
            prompt_tokens=prompt_t,
            completion_tokens=comp_t,
            cached_tokens=cached_t,
            total_tokens=total_t,
        )
        content = response.choices[0].message.content or ""
        return content, total_t

    async def normalize_product(
        self,
        session: Session,
        *,
        raw_name: str,
        identifier: str | None = None,
        sample_titles: list[str] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "raw_name": raw_name,
            "identifier": identifier or "",
            "sample_titles": (sample_titles or [])[:8],
        }
        raw, _ = await self._chat(
            session,
            system_prompt=NORMALIZE_PRODUCT_SYSTEM_PROMPT,
            user_content=json.dumps(payload, ensure_ascii=False),
            json_mode=True,
            fast_mode=True,
            max_tokens=300,
        )
        return _parse_json_object(raw)

    async def match_product_entities(
        self,
        session: Session,
        *,
        product_name: str,
        identifier: str | None,
        candidates: list[dict[str, str]],
    ) -> list[dict[str, Any]]:
        payload = {
            "target_product": {
                "name": product_name,
                "identifier": identifier or "",
            },
            "candidates": candidates,
        }
        raw, _ = await self._chat(
            session,
            system_prompt=ENTITY_MATCH_SYSTEM_PROMPT,
            user_content=json.dumps(payload, ensure_ascii=False),
            json_mode=True,
            fast_mode=True,
            max_tokens=1500,
        )
        parsed = _parse_json_object(raw)
        matches = parsed.get("matches", [])
        return matches if isinstance(matches, list) else []

    async def extract_offer_from_html(
        self,
        session: Session,
        *,
        url: str,
        raw_html: str,
        store_rule: StoreKnowledge | None = None,
        postal_code: str = "",
        country_code: str = "",
    ) -> dict[str, Any]:
        cleaned = clean_html_for_llm(raw_html)
        context = {
            "url": url,
            "destination": {"postal_code": postal_code, "country_code": country_code},
            "store_policy": (
                {
                    "coupons_stackable_with_sales": store_rule.coupons_stackable_with_sales,
                    "free_shipping_applies_pre_discount": store_rule.free_shipping_applies_pre_discount,
                    "ships_from_country": store_rule.ships_from_country,
                    "vat_included": store_rule.vat_included,
                    "notes": store_rule.notes,
                }
                if store_rule
                else None
            ),
            "page_text": cleaned,
        }
        raw, _ = await self._chat(
            session,
            system_prompt=HTML_EXTRACTION_SYSTEM_PROMPT,
            user_content=json.dumps(context, ensure_ascii=False),
            json_mode=True,
            fast_mode=True,
            max_tokens=900,
        )
        return _parse_json_object(raw)

    async def synthesize_dossier(
        self,
        session: Session,
        *,
        product_name: str,
        identifier: str | None,
        corpus: str,
    ) -> tuple[DossierSchema, int]:
        user_msg = (
            f"Product: {product_name}\n"
            f"Identifier: {identifier or 'n/a'}\n\n"
            f"Source material:\n{corpus}"
        )
        raw, total_tokens = await self._chat(
            session,
            system_prompt=DOSSIER_SYSTEM_PROMPT,
            user_content=user_msg,
            json_mode=True,
            fast_mode=False,
            max_tokens=2500,
        )
        parsed = _parse_json_object(raw)
        return DossierSchema.model_validate(parsed), total_tokens

    async def answer_from_context(
        self,
        session: Session,
        *,
        product_name: str,
        question: str,
        chunks: list[dict[str, Any]],
    ) -> str:
        formatted_sources = "\n\n".join(
            f"[{i + 1}] {c.get('title', 'source')} ({c.get('source_type', 'doc')}): {c.get('snippet', '')}"
            for i, c in enumerate(chunks)
        )
        user_msg = (
            f"Product: {product_name}\n"
            f"Question: {question}\n\n"
            f"Indexed excerpts:\n{formatted_sources}"
        )
        raw, _ = await self._chat(
            session,
            system_prompt=ASK_SYSTEM_PROMPT,
            user_content=user_msg,
            json_mode=False,
            fast_mode=True,
            max_tokens=700,
        )
        return raw.strip()
