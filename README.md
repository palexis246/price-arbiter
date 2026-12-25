# Price Arbiter

Self-hosted price tracking and product research engine that computes real **landed cost** (item price + shipping to any postal code + estimated VAT/customs duty − eligible coupons) using pure `Decimal` arithmetic.

Give it a product name or an EAN/UPC/MPN. It discovers retail listings through a self-hosted SearXNG container, scrapes offers with a cascading parser over Browserless Chromium, evaluates coupon and multi-unit permutations deterministically, indexes PDF datasheets and independent reviews into SQLite FTS5, and alerts only when a price beats the observed 30-day moving average.

## Why "Price Arbiter"?

Tacitus (*Annals* 16.18) dubbed Gaius Petronius Rome's *elegantiae arbiter* (often quoted as *arbiter elegantiae*): Nero considered nothing truly refined unless Petronius had signed off on it. **Price Arbiter** borrows that job description for your wallet. No "40% off" sticker counts as a deal until pure `Decimal` math signs off on shipping, taxes, coupons, and the real 30-day average.

## Screenshots

![Price Arbiter Dashboard Overview](docs/images/dashboard-overview.png)

![Price Arbiter Product Detail Charts](docs/images/product-detail-charts.png)

## Where Price Arbiter Shines (and Where It Doesn't)

Price Arbiter is not meant to replace multi-year marketplace trackers like Keepa, Idealo, or Geizhals on Amazon or major price-comparison catalogs that have official feeds. It is built for the cases those tools miss:

- **Independent and niche shops** (trading cards, audio, PC hardware, hobby supplies) that do not appear in commercial comparison feeds.
- **Cross-border landed cost** across EU and non-EU stores, factoring in currency conversion, conservative import VAT/duty estimates, and explicit `Ship TBD` / `Int'l ship + fee TBD` warnings instead of fake `0.00` shipping.
- **Multi-unit break-evens and merchant checkout rules**, such as free-shipping thresholds checked pre- vs. post-discount and coupons blocked on sale prices.

## Architecture

```mermaid
flowchart LR
    UI["Web Dashboard<br/>(HTMX + Tailwind + Chart.js)"] --> API["core-engine<br/>(FastAPI + APScheduler)"]
    Bot["Telegram / ZeroClaw<br/>(Optional REST Skill)"] --> API

    API --> DB[("SQLite (WAL)<br/>Exact Decimal + FTS5")]
    API --> Opt["optimizer.py<br/>Pure Decimal Combinatorics"]
    API --> FX["currency.py<br/>Frankfurter FX + Customs Rules"]
    API --> Alert["alert_rules.py<br/>30d Avg + Cooldown"]

    API --> Finder["global_finder.py"]
    API --> Dossier["dossier_builder.py<br/>pypdf + trafilatura"]
    API --> Scraper["base_scraper.py<br/>anti_ban.py"]

    Finder --> SearXNG["searxng container<br/>(JSON API)"]
    Dossier --> SearXNG
    Scraper --> Browserless["browserless container<br/>(Chromium via CDP)"]

    Finder -. "fast entity match" .-> LLM["OpenAI-compatible LLM API<br/>(DailyTokenUsage budget guard)"]
    Scraper -. "HTML fallback only" .-> LLM
    Dossier -. "1M ctx synthesis" .-> LLM

    Alert -. "optional" .-> TG["Telegram Bot API"]
```

## Design Trade-offs

- **Neuro-symbolic split instead of letting an LLM do checkout math.** Models handle noisy unstructured inputs (entity matching, messy HTML fallback, datasheet synthesis). Currency conversion, VAT/duty estimates, coupon stacking, free-shipping thresholds (pre- vs. post-discount), multi-unit break-evens, and 30-day alert rules all run in deterministic Python with `Decimal`.
- **Custom `DecimalString` column type & additive migrations on SQLite.** SQLite has no true fixed-point numeric type; storing money as `TEXT` avoids binary float rounding drift while keeping deployment down to a single file with WAL mode, `busy_timeout=30000`, `temp_store=MEMORY`, `NullPool` on file-backed connections (preventing `QueuePool` exhaustion during concurrent async scrapes), and a single Uvicorn worker (`--workers 1`). Idempotent additive migrations (`ensure_schema_migrations`) run automatically on startup so existing SQLite databases upgrade cleanly.
- **Accuracy-first offer hygiene & two-pass discovery.** Canonical product name normalization (`normalizer.py`) cleans raw queries and enriches missing EAN/UPC/GTIN identifiers from verified retail JSON-LD blocks (checksum-validated). Discovery (`global_finder.py`) strips punctuation, queries `pageno=1,2` across 5 SearXNG engines, and runs a generic `site:<domain>` drill-down using distinctive product tokens subtracted from category hits so deep product URLs buried under store category pages are still found. Known price aggregators and generic category pages are excluded before scraping; bulk display/bundle listings and low-overlap category pages are flagged via `variant_flag`; and offers far below or above the median (`< 0.40x` or `> 2.80x` across 3+ eligible offers) carry a `price_outlier_check_variant` warning instead of misleading silently.
- **Honest shipping, confidence tiers, language detection & promo handling.** Offers only set `shipping_known=true` when the merchant explicitly states a shipping rate or unconditional free shipping (otherwise the dashboard displays `Ship TBD`, and non-EU offers with unknown shipping warn about international shipping and carrier clearance fees). Each candidate carries a deterministic `confidence_tier` / `confidence_label` (`Manual (verified)`, `JSON-LD + ship known`, `LLM fallback (verify)`, etc.), a `stale_offer_gt_24h` warning when outdated, and an optional `detected_language` (`IT`, `EN`, `DE`, `FR`, `ES`, `JP`) filterable via `preferred_languages`. Promo codes are never guessed or scraped from coupon-farm sites: only explicitly labeled codes found verbatim on the merchant's own product page are surfaced as unverified `promo_hints` and are never applied until confirmed by the user.
- **SQLite FTS5 instead of a vector database.** For per-product technical dossiers (a handful of PDFs and reviews), BM25 keyword search over `unicode61` with query sanitization runs in-process with zero extra containers or embedding costs.
- **Browserless via CDP (`connect_over_cdp`).** Connecting over the Chrome DevTools Protocol decouples the Python `playwright` package version from the Chromium image tag and keeps the `core-engine` image small without bundled browser binaries.
- **Concurrent scraping with isolated sessions & per-product locks.** Offer scrapes run concurrently via `asyncio.gather`, each with its own short-lived SQLModel `Session`, while `AntiBanRateLimiter` performs per-domain polite delay and `429`/`403` backoff *before* acquiring the global concurrency semaphore. Per-product `asyncio.Lock` guards prevent duplicate manual refreshes or overlapping APScheduler runs (`coalesce=True`).
- **Non-blocking dossier parsing.** PDF text extraction (`pypdf`) and article extraction (`trafilatura`) run in worker threads via `asyncio.to_thread` so the FastAPI event loop stays responsive.
- **Strict daily token cap.** Static system prompts stay identical across calls for prompt caching, and every request logs token usage to `DailyTokenUsage`. Once `DAILY_TOKEN_BUDGET` is hit (`0` means unlimited), LLM calls stop cleanly while deterministic discovery, scraping (JSON-LD/meta/DOM), optimization, and alerting keep running.
- **Minimal, animated dark-mode dashboard.** A single hero quick-track bar keeps the canvas uncluttered, with delivery/store settings tucked into a slide-over drawer. Cards show inline animated SVG sparklines, and the detail view uses Chart.js 4 gradient area charts (with `7D` / `30D` / `90D` / `ALL` range switching) plus stacked horizontal store cost breakdown bars, respecting `prefers-reduced-motion`.

## Stack

3 containers (`linux/arm64` and `linux/amd64`):

- `searxng`: local meta-search with `json` output enabled (internal network only).
- `browserless`: `ghcr.io/browserless/chromium:v2.67.0` (internal network only, token protected).
- `core-engine`: Python 3.12, FastAPI, SQLModel, APScheduler, bound to `127.0.0.1:8000`.

## Quick Start

```bash
cp .env.example .env
# Generate local secrets:
#   openssl rand -hex 32  -> SEARXNG_SECRET
#   openssl rand -hex 24  -> BROWSERLESS_TOKEN
# Optionally add LLM_API_KEY / LLM_BASE_URL / LLM_MODEL and Telegram credentials.

mkdir -p data
# On Linux hosts where your UID differs from 1000:
#   sudo chown 1000:1000 data

docker compose up -d --build
```

Open `http://127.0.0.1:8000` for the dark-mode dashboard.

Health check:

```bash
curl http://127.0.0.1:8000/health
```

## Configuration

See [`.env.example`](.env.example) for the full list. Key options:

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_API_KEY` | empty | Optional. Enables entity matching, HTML fallback, and dossier synthesis. |
| `LLM_BASE_URL` | empty | Base URL for any OpenAI-compatible endpoint (uses SDK default if empty). |
| `LLM_MODEL` | empty | Model identifier sent to the configured provider. |
| `DAILY_TOKEN_BUDGET` | `100000` | Daily UTC token ceiling across all LLM calls (`0` for unlimited). |
| `API_KEY` | empty | If set, protects all `/api/*` endpoints (`X-API-Key` or Bearer token). |
| `DEFAULT_POSTAL_CODE` | `16121` | Default delivery postal code (overridable per product or in UI). |
| `DEFAULT_COUNTRY_CODE` | `IT` | Default ISO-2 destination country. |
| `DEFAULT_CURRENCY` | `EUR` | Reporting currency for optimization and charts. |
| `SEARXNG_ENGINES` | `brave,google cse,startpage,mojeek,yahoo` | Comma-separated SearXNG engines queried during discovery. |
| `SEARCH_PROVIDER` | `auto` | Discovery backend mode: `auto`, `searxng`, `brave`, `serper`, or `hybrid`. `auto` prefers configured official keys and falls back to SearXNG. |
| `BRAVE_SEARCH_API_KEY` | empty | Optional official Brave Search API key (`X-Subscription-Token`) for more stable discovery than public engines. |
| `SERPER_API_KEY` | empty | Optional official Serper API key (`X-API-KEY`) for Google search results. |
| `MAX_CONCURRENT_SCRAPES` | `2` | Global concurrent browser session cap. |
| `MIN_DOMAIN_DELAY_SEC` / `MAX_DOMAIN_DELAY_SEC` | `20` / `45` | Randomized per-domain delay bounds. |
| `MIN_DISCOUNT_PERCENT` / `MIN_PRICE_DROP_EUR` | `15.0` / `5.00` | Minimum drop vs. real 30-day average required for alerts. |
| `ALERT_COOLDOWN_HOURS` | `24` | Anti-spam cooldown per `(product, domain)` unless price drops further. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | empty | Both must be set to enable Telegram notifications (verified price drops plus initial discovery summary with `ship TBD` and `bot_challenge_blocked` links). |

## API Overview

- `GET /health`: runtime status and feature flags.
- `GET /api/products/summary`: tracked products, best landed offer, 30-day stats.
- `POST /api/products/track`: normalize the product name, save `original_query`, and optionally queue SearXNG discovery.
- `POST /api/products/{id}/normalize`: re-run canonical product name normalization and GTIN enrichment from matched retail listings.
- `POST /api/products/{id}/refresh?discover=false&background=false`: re-scrape offers, enrich GTIN/canonical name, snapshot price, evaluate alert (pass `background=true` to return immediately while scraping runs).
- `GET /api/products/{id}/offers`: full optimization output including `shipping_known`, outlier warnings, excluded offers, and reasons.
- `POST /api/products/{id}/offers`: add a direct store URL and scrape it automatically.
- `POST /api/products/{id}/offers/manual`: save a user-observed price/shipping/currency (supports `shipping_known`, preserved across refreshes, recorded in price history immediately, and processed through FX, VAT/duty, and coupon math).
- `DELETE /api/products/{id}/offers/{offer_id}`: remove a single offer from a tracked product.
- `GET /api/products/{id}/history?days=30`: time series of landed prices and averages.
- `GET /api/products/{id}/history.csv?days=30`: CSV export of historical price snapshots (formula-injection sanitized).
- `GET /api/products/{id}/offers.csv`: CSV export of evaluated offers for the product's target quantity.
- `POST /api/products/{id}/coupons`: attach a store or product coupon rule.
- `PATCH /api/coupons/{coupon_id}`: update coupon fields or toggle `verified` status.
- `DELETE /api/coupons/{coupon_id}`: remove a saved coupon rule.
- `GET /api/products/{id}/dossier` / `POST /api/products/{id}/dossier/rebuild`: technical summary from PDFs and reviews.
- `GET /api/products/{id}/ask?q=...`: FTS5 search with optional grounded synthesis.
- `GET /api/stores` / `POST /api/stores/{domain}/rules` / `DELETE /api/stores/{domain}/rules`: per-merchant checkout policy memory.
- `POST /api/stores/import`: bulk upsert up to 200 merchant checkout rules from JSON.
- `GET /api/preferences` / `POST /api/preferences`: delivery destination and hard filters.
- `GET /api/usage`: daily token usage and remaining budget.

### Importing Example Store Rules

A generic starting template using RFC 2606 `.example` domains is included at [`examples/store_rules.example.json`](examples/store_rules.example.json):

```bash
curl -X POST http://127.0.0.1:8000/api/stores/import \
  -H "Content-Type: application/json" \
  -d @examples/store_rules.example.json
```

## Security Notes

- Remote URLs returned by search results are checked against non-`http(s)` schemes, embedded credentials, loopback/private/link-local IP ranges, and DNS resolution before fetching (including after redirects).
- PDF and HTML downloads are stream-bounded (`15 MB` / `80` pages for PDFs, `3 MB` for HTML).
- `searxng` and `browserless` are not published on host ports by default; `core-engine` binds to `127.0.0.1:8000`.
- FTS5 `MATCH` queries are tokenized and quoted before execution to prevent syntax injection crashes.

## Optional ZeroClaw / Telegram Skill

An assistant-agnostic REST skill lives at [`integrations/zeroclaw-skill/price_arbiter.md`](integrations/zeroclaw-skill/price_arbiter.md). Copy it into your local agent's skills directory and point it at your running instance. It enforces strict delegation so the assistant never runs pricing math locally, and lets you log prices observed on `bot_challenge_blocked` stores directly from chat.

## Optional Browser Extension (One-Click Quick Add)

For sites that show a manual verification page in headless browsers, a minimal Manifest V3 popup (with bundled PNG toolbar icons at `icons/icon{16,48,128}.png`) lives at [`integrations/chrome-extension/`](integrations/chrome-extension/):

- **Chrome / Chromium:** open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select `integrations/chrome-extension/`.
- **Firefox desktop:** temporarily replace `manifest.json` with `manifest.firefox.json` (which adds `browser_specific_settings.gecko`), open `about:debugging#/runtime/this-firefox`, click **Load Temporary Add-on**, and select `manifest.json`.
- **Android (Firefox + Telegram):** use **Share -> Telegram** to send the product URL plus the observed price (for example `11.99 EUR`) directly to your ZeroClaw bot chat; the skill logs it via `POST /api/products/{id}/offers/manual`.

It uses only `activeTab`, `scripting`, and `storage`, never runs in the background, reads visible JSON-LD (`shippingDetails` included), meta tags, or common buy-box DOM prices, auto-selects the matching tracked product, sends `shipping_known: false` when shipping is left blank (`TBD`), includes a **Track New** button to create a product from the active tab, and posts directly to `POST /api/products/{id}/offers/manual`. For remote access outside localhost, put Price Arbiter behind a private VPN (such as Tailscale or WireGuard) and set `API_KEY`.

## Testing

```bash
pip install -r core-engine/requirements-dev.txt
pytest
```

To run tests cleanly without touching your host Python:

```bash
docker run --rm -v "$PWD:/work" -w /work python:3.12-slim \
  sh -c "pip install -q -r core-engine/requirements-dev.txt && pytest -v"
```

## License

[MIT](LICENSE)
