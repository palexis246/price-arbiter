from __future__ import annotations

import json
from types import SimpleNamespace

from sqlmodel import Session

from config import Settings
from database import index_knowledge_chunk, sanitize_fts5_query, search_product_knowledge
from discovery.dossier_builder import DossierBuilder
from models import Product
from scrapers.fallback_llm import LLMClient


class _FakeCompletions:
    def __init__(self, content: str) -> None:
        self._content = content
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        usage = SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=80,
            total_tokens=200,
            prompt_tokens_details=SimpleNamespace(cached_tokens=60),
        )
        message = SimpleNamespace(content=self._content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


class _FakeOpenAI:
    def __init__(self, content: str) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(content))


def test_fts5_indexing_and_query_sanitization(session: Session):
    product = Product(name="Sony WH-1000XM5", identifier="4548736132610")
    session.add(product)
    session.commit()
    session.refresh(product)
    assert product.id is not None

    index_knowledge_chunk(
        session,
        product_id=product.id,
        source_type="pdf_datasheet",
        title="Official Datasheet",
        source_url="https://manufacturer.example/spec.pdf",
        content="Battery life up to 30 hours with ANC enabled. Weight 250g. USB-C fast charging.",
    )
    index_knowledge_chunk(
        session,
        product_id=product.id,
        source_type="review",
        title="Audio Lab Review",
        source_url="https://review.example/xm5",
        content="Known issue: hinge creak reported on early units; microphone call quality is excellent.",
    )
    session.commit()

    # Special FTS5 syntax chars must not crash MATCH
    assert sanitize_fts5_query('battery-life "AND" (USB-C)?') != ""
    hits = search_product_knowledge(session, product.id, 'battery-life "AND" (USB-C)?')
    assert len(hits) >= 1
    assert hits[0]["title"] == "Official Datasheet"

    issue_hits = search_product_knowledge(session, product.id, "hinge creak")
    assert len(issue_hits) == 1
    assert issue_hits[0]["source_type"] == "review"


async def test_dossier_builder_with_mocked_llm_and_ask(session: Session, test_settings: Settings):
    product = Product(name="ThinkPad Dock G4")
    session.add(product)
    session.commit()
    session.refresh(product)

    fake_json = json.dumps(
        {
            "summary": "Thunderbolt 4 dock with 100W power delivery.",
            "key_specs": {"Power Delivery": "100W", "Ports": "2x DP, 1x HDMI"},
            "pros": ["Single-cable setup", "Reliable Ethernet"],
            "cons_and_known_issues": ["Fan noise under dual 4K load"],
            "buying_verdict": "Strong workstation dock if firmware is updated.",
        }
    )
    llm_client = LLMClient(test_settings, client=_FakeOpenAI(fake_json))
    builder = DossierBuilder(test_settings, llm_client=llm_client)

    dossier = await builder.build_dossier(
        session,
        product,
        documents=[
            {
                "source_type": "pdf_datasheet",
                "title": "Dock Datasheet",
                "url": "https://example.com/dock.pdf",
                "content": "Supports up to 100W power delivery and dual 4K displays via DisplayPort.",
            }
        ],
    )
    assert dossier.chunks_indexed >= 1
    assert dossier.token_count == 200
    assert dossier.key_specs["Power Delivery"] == "100W"
    assert "Fan noise" in dossier.cons_and_known_issues[0]

    ask_client = LLMClient(test_settings, client=_FakeOpenAI("It supports 100W power delivery [Dock Datasheet]."))
    ask_builder = DossierBuilder(test_settings, llm_client=ask_client)
    resp = await ask_builder.ask(session, product, "What is the power delivery?")
    assert resp.used_llm is True
    assert "100W" in resp.answer
    assert len(resp.sources) == 1


async def test_dossier_builder_deterministic_without_llm(session: Session, test_settings: Settings):
    product = Product(name="Mechanical Keyboard")
    session.add(product)
    session.commit()
    session.refresh(product)

    builder = DossierBuilder(test_settings)
    dossier = await builder.build_dossier(
        session,
        product,
        documents=[
            {
                "source_type": "review",
                "title": "Key Review",
                "url": "https://example.com/kb",
                "content": "Hot-swappable switches with PBT keycaps and wireless Bluetooth 5.1.",
            }
        ],
    )
    assert dossier.generated_by_model == "deterministic-index"
    assert dossier.chunks_indexed == 1

    ask_resp = await builder.ask(session, product, "Bluetooth switches")
    assert ask_resp.used_llm is False
    assert "Key Review" in ask_resp.answer
