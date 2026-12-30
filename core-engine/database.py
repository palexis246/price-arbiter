from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, event, text
from sqlalchemy.pool import NullPool, StaticPool
from sqlalchemy.types import String, TypeDecorator
from sqlmodel import Session, SQLModel, create_engine

from decimal import Decimal, InvalidOperation

logger = logging.getLogger(__name__)

# Idempotent additive schema migrations for existing SQLite databases.
SQLITE_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("products", "original_query", "VARCHAR(300)"),
    ("offers", "shipping_known", "BOOLEAN NOT NULL DEFAULT 0"),
    ("offers", "gtin", "VARCHAR(64)"),
    ("offers", "promo_hints", "TEXT NOT NULL DEFAULT '[]'"),
    ("offers", "variant_flag", "VARCHAR(64)"),
    ("user_preferences", "preferred_languages", "TEXT NOT NULL DEFAULT '[]'"),
    ("products", "target_price", "VARCHAR(64)"),
    ("products", "monitoring_paused", "BOOLEAN NOT NULL DEFAULT 0"),
    ("products", "check_interval_minutes", "INTEGER"),
    ("products", "next_scrape_at", "DATETIME"),
    ("products", "last_discovery_summary", "TEXT NOT NULL DEFAULT '{}'"),
    ("offers", "mpn", "VARCHAR(64)"),
    ("offers", "free_shipping_threshold_currency", "VARCHAR(8)"),
    ("offers", "price_last_verified_at", "DATETIME"),
    ("offers", "discovery_source", "VARCHAR(120) NOT NULL DEFAULT 'discovery'"),
    ("offers", "is_aggregate_offer", "BOOLEAN NOT NULL DEFAULT 0"),
    ("offers", "estimated_handling_fee", "VARCHAR(64) NOT NULL DEFAULT '0.00'"),
    ("offers", "vat_included", "BOOLEAN"),
    ("offers", "etag", "VARCHAR(128)"),
    ("offers", "last_modified_header", "VARCHAR(120)"),
    ("offers", "needs_browser", "BOOLEAN NOT NULL DEFAULT 0"),
    ("offers", "shipping_destination_supported", "BOOLEAN"),
)

SQLITE_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_products_next_scrape_at ON products (next_scrape_at)",
    "CREATE INDEX IF NOT EXISTS ix_offers_price_last_verified_at ON offers (price_last_verified_at)",
)


class DecimalString(TypeDecorator):
    """Stores exact Decimal values as TEXT in SQLite to avoid binary float drift."""

    impl = String(64)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, Decimal):
            dec = value
        elif isinstance(value, (int, str)):
            dec = Decimal(str(value).strip())
        else:
            raise TypeError(f"Expected Decimal, int, or str for DecimalString, got {type(value).__name__}")
        if not dec.is_finite():
            raise ValueError(f"Non-finite Decimal value is not allowed: {dec}")
        return format(dec, "f")

    def process_result_value(self, value: Any, dialect: Any) -> Decimal | None:
        if value is None:
            return None
        try:
            return Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"Corrupted DecimalString value in DB: {value!r}") from exc


FTS_TABLE_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS ProductKnowledgeFTS USING fts5(
    product_id UNINDEXED,
    source_type,
    title,
    source_url UNINDEXED,
    content,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def create_sqlite_engine(database_path: str | Path) -> Engine:
    path_str = str(database_path)
    is_memory = path_str == ":memory:"

    if is_memory:
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    else:
        db_file = Path(path_str)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            f"sqlite:///{db_file.resolve()}",
            connect_args={"check_same_thread": False, "timeout": 30.0},
            poolclass=NullPool,
        )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn: Any, _connection_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=30000;")
        if not is_memory:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
        cursor.close()

    return engine


def ensure_schema_migrations(engine: Engine) -> list[str]:
    """Apply additive column migrations safely on existing SQLite files."""
    added: list[str] = []
    with engine.begin() as conn:
        table_columns: dict[str, set[str]] = {}
        for table_name, col_name, col_def in SQLITE_MIGRATIONS:
            if table_name not in table_columns:
                rows = conn.execute(text(f"PRAGMA table_info({table_name})")).all()
                table_columns[table_name] = {str(r[1]) for r in rows}
            if not table_columns[table_name]:
                continue
            if col_name not in table_columns[table_name]:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"))
                table_columns[table_name].add(col_name)
                added.append(f"{table_name}.{col_name}")
                if table_name == "offers" and col_name == "vat_included":
                    # Legacy rows: positive estimated VAT meant VAT was not prepaid; zero VAT meant included or intra-EU.
                    conn.execute(text("UPDATE offers SET vat_included = CASE WHEN CAST(estimated_vat AS REAL) > 0 THEN 0 ELSE 1 END WHERE vat_included IS NULL"))
        repaired = repair_legacy_vat_flags(conn) if table_columns.get("offers") else 0
    if added:
        logger.info("Applied SQLite schema migrations: %s", ", ".join(added))
    if repaired:
        logger.info("Repaired legacy vat_included flags on %d offers", repaired)
    return added


_EU_COUNTRY_SQL = "('EU','AT','BE','BG','HR','CY','CZ','DK','EE','FI','FR','DE','GR','HU','IE','IT','LV','LT','LU','MT','NL','PL','PT','RO','SK','SI','ES','SE')"


def repair_legacy_vat_flags(conn: Any) -> int:
    """Repair legacy vat_included flags set incorrectly by SQLite TEXT-vs-number comparison.

    Only touches rows where VAT was effectively zero and origin is unknown or EU/EEA.
    Non-EU rows and rows with explicit import VAT estimates are left unchanged.
    """
    result = conn.execute(
        text(
            "UPDATE offers SET vat_included = 1 "
            "WHERE vat_included = 0 "
            "AND UPPER(TRIM(COALESCE(ships_from_country, ''))) IN ('', " + _EU_COUNTRY_SQL[1:-1] + ") "
            "AND CAST(COALESCE(estimated_vat, '0') AS REAL) <= 0"
        )
    )
    return int(result.rowcount or 0)


def init_db(engine: Engine) -> None:
    import models  # noqa: F401  -- ensures SQLModel metadata is registered

    SQLModel.metadata.create_all(engine)
    ensure_schema_migrations(engine)
    with engine.begin() as conn:
        conn.execute(text(FTS_TABLE_SQL))
        for ddl in SQLITE_INDEXES:
            conn.execute(text(ddl))


def sanitize_fts5_query(raw_query: str, operator: str = "AND") -> str:
    """Convert arbitrary user input into a safe FTS5 MATCH expression."""
    tokens = [t.lower() for t in _TOKEN_RE.findall(raw_query) if len(t) >= 2 or t.isdigit()]
    if not tokens:
        return ""
    deduped = list(dict.fromkeys(tokens))[:16]
    quoted = [f'"{tok}"' for tok in deduped]
    joiner = " OR " if operator.upper() == "OR" else " "
    return joiner.join(quoted)


def clear_product_knowledge(session: Session, product_id: int) -> None:
    session.exec(
        text("DELETE FROM ProductKnowledgeFTS WHERE product_id = :pid"),
        params={"pid": str(product_id)},
    )


def index_knowledge_chunk(
    session: Session,
    *,
    product_id: int,
    source_type: str,
    title: str,
    source_url: str,
    content: str,
) -> None:
    cleaned = content.strip()
    if not cleaned:
        return
    session.exec(
        text(
            "INSERT INTO ProductKnowledgeFTS (product_id, source_type, title, source_url, content) "
            "VALUES (:pid, :stype, :title, :url, :content)"
        ),
        params={
            "pid": str(product_id),
            "stype": source_type.strip(),
            "title": title.strip()[:300],
            "url": source_url.strip()[:1000],
            "content": cleaned,
        },
    )


def search_product_knowledge(
    session: Session,
    product_id: int,
    query: str,
    limit: int = 8,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 30))
    and_expr = sanitize_fts5_query(query, operator="AND")
    if not and_expr:
        return []

    sql = text(
        """
        SELECT
            source_type,
            title,
            source_url,
            snippet(ProductKnowledgeFTS, 4, '[', ']', ' ... ', 28) AS snippet,
            bm25(ProductKnowledgeFTS) AS score
        FROM ProductKnowledgeFTS
        WHERE product_id = :pid AND ProductKnowledgeFTS MATCH :expr
        ORDER BY score ASC
        LIMIT :lim
        """
    )

    rows = session.exec(
        sql,
        params={"pid": str(product_id), "expr": and_expr, "lim": safe_limit},
    ).all()

    if not rows:
        or_expr = sanitize_fts5_query(query, operator="OR")
        if or_expr != and_expr:
            rows = session.exec(
                sql,
                params={"pid": str(product_id), "expr": or_expr, "lim": safe_limit},
            ).all()

    return [
        {
            "source_type": row[0],
            "title": row[1],
            "source_url": row[2],
            "snippet": row[3],
            "score": round(float(row[4]), 4) if row[4] is not None else 0.0,
        }
        for row in rows
    ]
