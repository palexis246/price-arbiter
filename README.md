# Price Arbiter

Self-hosted, open-source price intelligence engine that compares **real landed cost**: item price + shipping to your postal code + estimated import VAT, 2026 EU customs duty and EU handling fees - verified coupons, all computed in pure Python `Decimal` arithmetic.

Paste a **store link**, an **EAN/UPC barcode**, or a **product name**. Price Arbiter finds retail listings across independent shops and marketplaces, verifies barcodes and variants, tracks each store's own price history, and alerts you only on genuine per-store drops or when your target price is reached.

## Screenshots

![Watchlist overview](docs/images/dashboard-overview.png)

![Offers, target alert and buy assessment](docs/images/product-detail-offers.png)

![Price history and landed cost breakdown](docs/images/product-detail-charts.png)

*Screenshots use an isolated demo database with fictional `.example` merchants and destination `16121 / IT`.*

## Why Price Arbiter Exists

Commercial price trackers and browser coupon extensions repeatedly lose user trust on the same failure modes:

- **Fake discounts:** "40% off" computed against an inflated list price or RRP instead of the merchant's real prior price.
- **Wrong item or seller:** tracking a cheapest variant, bulk display box, accessory "for" the product, or a marketplace seller with extra shipping while thinking you track the main product.
- **Cross-store baseline stitching:** alerting "-20% drop" because a different shop just appeared in search results, not because any store lowered its price.
- **Missing shipping treated as 0.00:** an offer with unknown shipping beating a real delivered price, then disappointing you at checkout.
- **Outdated customs math:** EU rules changed on 1 July and 1 November 2026, and US de minimis changed in 2025. Old tax heuristics understate cross-border totals.

Price Arbiter is built around a simple rule: **LLMs and heuristics may help read messy pages, but money, taxes, coupons and alert baselines are pure `Decimal` math over real observations.**

## What It Does (and Honest Limits)

### Where it shines
- **Independent and niche stores** that big comparison sites ignore or rank behind paid CPC placements.
- **Cross-border EU landed cost** including currency conversion, 2026 EU low-value customs rules, and explicit `Ship TBD` labels when shipping is not confirmed.
- **Checkout-aware coupon math:** verified coupon stacking permutations, store rules on coupon/sale compatibility, free-shipping thresholds checked pre- or post-discount in the correct currency, and multi-unit (`qty` vs `qty+1`) break-evens.
- **Discount honesty ("Omnibus Truth" check):** compares a store's advertised list-price discount against the observed prior item-price minimum for that same offer, flagging `List-price trick` vs `Real drop`. Labels history `<30 days` as `"observed minimum over Nd"` rather than claiming a verified 30-day low.
- **Target price alerts, drop alerts, stock-preserving monitoring** to Telegram (consolidated into one message per refresh cycle so drops never spam you) plus an RSS feed at `/feeds/drops.xml`.
- **Agent & assistant friendly:** built-in zero-dependency stdio **MCP server** (`integrations/mcp-server/`) and a canonical **ZeroClaw skill** with a stdlib CLI (`integrations/zeroclaw-skill/price-arbiter/`).

### Honest scope: how close is this to searching manually in Chrome or Firefox?
No self-hosted engine can truthfully promise 100% of every price on Earth. Logged-in loyalty prices, app-only offers, non-indexed local shops, and bot-walled stores are real limits. Instead of hiding those gaps, Price Arbiter combines five channels and tells you what worked and what did not:

1. **Cross-merchant Shopify Shop Catalog search** via the official keyless stateless `search_catalog` endpoint (`ENABLE_SHOP_CATALOG_DISCOVERY=true` by default). Finds independent Shopify stores across millions of merchants. Results are treated only as candidate URLs and filtered strictly by token overlap, variant rules and page GTIN before becoming offers.
2. **Public storefront JSON search APIs** on discovered retail domains (Shopify `/search/suggest.json` and WooCommerce Store API `/wp-json/wc/store/v1/products`), protocol-detected rather than hardcoded per store (`ENABLE_STOREFRONT_DISCOVERY=true`).
3. **Meta-search through SearXNG** using explicit engine bangs (`SEARXNG_ENGINES`, default `yahoo,yandex`) with localized `language` parameters, exact GTIN queries, local buy-intent terms across EU languages, `site:<domain>` drill-downs for domains that only surfaced category pages, and round-robin candidate selection so every found store is considered before a second URL from the same shop. Optional official Brave Search API and Serper (`/search` and `/shopping` for Google Shopping offers) are merged during discovery when keys are set (`SEARCH_PROVIDER=auto` merges all configured sources during discovery).
4. **Tiered offer scraping:** plain conditional HTTP GET with `ETag`/`If-Modified-Since` (`304 Not Modified` proves price unchanged without browser or snapshot spam) plus JSON-LD/meta parsing first, persistent Chromium via Browserless CDP only when JavaScript or bot check requires it, and LLM HTML fallback last (only on pages that visibly contain both a price signal and a buy/stock signal, never on bot walls or category pages).
5. **Your own browser where sites block servers:** direct one-click links to Google Shopping, Amazon, eBay and regional comparison sites, `bot_challenge_blocked` links surfaced cleanly in UI and Telegram, manual price entry, and the pure MV3 browser extension. Price Arbiter never automates CAPTCHA solving, never injects stealth fingerprint patches, and respects `robots.txt` by default (`RESPECT_ROBOTS_TXT=true`).

**Destination shipping checks and blocked stores:** for Shopify storefronts, Price Arbiter reads public `/meta.json` `ships_to_countries` and excludes offers that do not ship to the chosen delivery country with `shipping_destination_not_supported` instead of showing a misleading `0.00` shipping. Stores returning Cloudflare/reCAPTCHA/security challenges (for example some marketplaces and card shops) are marked `bot_challenge_blocked` or `http_403`; their user-observed manual prices stay visible with `Stale >24h` (also surfaced first in the browser-check banner) and can be refreshed through the browser extension or manual entry, never by bypassing the protection.

Every discovery run records a coverage summary (queries run, candidate URLs found, per-engine hit counts, unreachable/rate-limited engines, storefront and Shop Catalog matches) visible under **Search coverage & external shopping links** in the product view.

## Architecture

```mermaid
flowchart LR
    UI["Web Dashboard<br/>HTMX + Tailwind + Chart.js"] --> API["FastAPI Core<br/>APScheduler smart tick"]
    Ext["MV3 Browser Extension<br/>User-observed prices"] --> API
    Agent["MCP Server / ZeroClaw Skill<br/>Never does local math"] --> API
    Bot["Telegram Bot<br/>Consolidated alerts"] --> API

    API --> DB[("SQLite WAL<br/>DecimalString + FTS5")]
    API --> Opt["optimizer.py<br/>Pure Decimal Combinatorics"]
    API --> FX["currency.py<br/>2026 EU Customs + FX"]
    API --> Mon["monitoring.py<br/>Adaptive intervals + Buy advice"]

    API --> Finder["global_finder.py"]
    Finder --> SX["SearXNG container"]
    Finder --> Shop["Shopify Shop Catalog<br/>Stateless JSON-RPC"]
    Finder --> SF["Public Shopify / WooCommerce<br/>Storefront Search APIs"]

    API --> Scraper["base_scraper.py"]
    Scraper --> HTTP["httpx + ETag/304<br/>robots.txt + SSRF checks"]
    Scraper --> BL["Browserless Chromium<br/>Persistent CDP connection"]
    Scraper -. "Price + buy signal only" .-> LLM["Optional OpenAI-compatible LLM<br/>Daily token budget guard"]
```

## Key Design Choices

- **Pure `Decimal` money math, neuro-symbolic split.** `DecimalString` stores exact decimals as `TEXT` in SQLite. LLMs (optional) normalize product names, match ambiguous titles, parse rare non-standard HTML, and synthesize datasheets; they never perform arithmetic, currency conversion or tax math.
- **2026 EU customs & handling fees (verified against primary EU sources).**
  - Council Regulation (EU) 2026/382 abolished the EUR 150 customs duty relief from **1 July 2026** and introduced a temporary **EUR 3 duty per declaration line** for distance-sale consignments up to EUR 150 (through 1 July 2028), regardless of whether VAT is collected via IOSS.
  - Under nUCC Art. 5(78) an "item" is a declaration line of goods sharing tariff classification, description and origin: **three identical units of the same product are one line**, not three charges.
  - The **EUR 2 Union Handling Fee (UHF)** applies per such line from **1 November 2026** on distance-sale imports **regardless of value** (also above EUR 150), and VAT is due on UHF (official EC Guidance v5, 5 October 2026, sections 3.1-3.2 and 9.2).
  - Above EUR 150 (or once temporary duty ends), ad valorem duty defaults to a conservative 4% heuristic without an HS code.
  - Sources: [European Commission EU Customs Reform](https://taxation-customs.ec.europa.eu/customs/eu-customs-reform_en), [Council press release (11 Feb 2026)](https://www.consilium.europa.eu/en/press/press-releases/2026/02/11/council-gives-final-green-light-to-new-customs-duty-rules-for-small-parcels/), [EC Guidance PDF (5 Oct 2026)](https://taxation-customs.ec.europa.eu/document/download/053e5b4e-f0be-4f20-9a23-3e3b659a6676_en?filename=Customs%20Guidance%20on%20EUR%203%20customs%20duty.pdf).
  - **United States destination:** the USD 800 de minimis exemption ended on 29 August 2025 (Executive Order 14324, [Federal Register](https://www.federalregister.gov/executive-order/14324)). Non-US offers for a US destination are marked `total_cost_complete=false` with an explicit `US duty and sales tax TBD` note and never outrank complete domestic offers by pretending duty is 0.00.
- **VAT/duty recomputed per coupon combination and quantity.** Fixed EUR 3 duty and EUR 2 UHF never scale down with coupons, and VAT on shipping is still computed when a 100% goods coupon leaves shipping payable. Standard VAT table updated for Estonia (24%) and Romania (21%). `Offer.vat_included` is migrated safely on existing databases from prior estimated tax values.
- **Strict identity matching.** Checksum-validated numeric GTINs are distinguished from MPNs. Offers are excluded when known barcodes differ (`gtin_mismatch`), ASINs differ on Amazon, MPNs conflict, or explicit edition family (`Standard Edition` vs `All-Foil Edition`), storage capacity (`128GB` vs `256GB`), single language edition, or accessory-for-product rules conflict. Bulk/display/`CDU` packs and category/`/specifications` pages are filtered. Legacy rows are re-checked live at optimization time so rule improvements clean old mistakes without rewriting or deleting your database.
- **Smarter JSON-LD & buy-box extraction.** Scores all Schema.org `Product` nodes against canonical URL and page title instead of blindly taking the first JSON-LD block (which is often a recommended carousel item). Expands `ProductGroup` variants and nested `AggregateOffer.offers` child prices instead of trusting `lowPrice` from a random seller, extracts `seller` ("Sold by"), `mpn`, list price for sale comparison, preserves `PreOrder` availability as purchasable, and extracts GTIN from JSON-LD, microdata, meta or explicit `EAN:` text. Currency and language context follow each store's country so UK stores render GBP and German stores render EUR instead of US-dollar international defaults. Redirect targets and browser navigation chains are SSRF-revalidated.
- **Destination shipping eligibility and legacy VAT repair.** Shopify `/meta.json` `ships_to_countries` excludes stores that do not ship to the selected country (`shipping_destination_not_supported`). Idempotent startup repair fixes legacy `vat_included` flags on EU/unknown-origin rows that were mis-set by an old SQLite TEXT-vs-number comparison, so stale manual EU offers such as Cardmarket are not penalized with fake 22% import VAT.
- **Complete landed offers rank first.** Offers with `shipping_known=true` and complete customs estimates (`total_cost_complete=true`) always sort before `Ship TBD` offers; inside each completeness group they sort by total cost. `is_stale` is shown honestly as a badge and never buries cheaper manual entries.
- **Per-offer alert baselines, zero cross-store fake drops.** `OfferPriceSnapshot` records each offer's item price and landed cost on every price change. Drop alerts compare an offer only against **its own** 30-day history on the **same basis** (landed vs landed when shipping known; item vs item when shipping TBD), evaluated **before** writing the new observation. Two 30-day baselines are shown honestly: `avg_30d`, `lowest_30d` and `median_30d`, and `"30d lowest"` is only labelled as 30-day when at least 30 days of history exist. Store MSRP never triggers alerts. Cooldown is per offer URL.
- **Verified-only coupons.** `optimizer.py` ignores coupons where `verified=false`. Promo hints printed on merchant HTML are surfaced verbatim as `promo_hints` and never auto-applied; activating a coupon in the UI or API is an explicit user action. All fixed-point and percentage math runs in `Decimal`.
- **Adaptive smart monitoring (no uniform hourly polling).**
  - Gamma-Poisson posterior price-change rate per day (`a0=0.9`, `b0=5` prior, 14-day decay half-life) computes interval from a target probability of catching a change, blended with volatility CV.
  - Non-homogeneous Hawkes self-excitation shortens intervals during repricing bursts (branching ratio 0.30, kernel 6h); it only shortens, never starves.
  - Flash-deal lifetime cap (120 min) after a >=8% drop in the last 6h; target proximity cap (<=5% from target checks at most hourly).
  - Deterministic +/-10% jitter bounded by hard caps prevents thundering herds. User-pinned `check_interval_minutes` and `monitoring_paused` override automatic policy.
  - APScheduler runs a due-time tick (`SCHEDULER_TICK_MINUTES=15` default) instead of global sweeps. New stores re-discovery runs per product based on `DISCOVERY_REFRESH_HOURS` (default 72h) and coverage.
  - Offer selection is round-robin (least recently checked first), skips dead 404/410, category pages and comparison hosts, and quarantines bot-challenged URLs for `BOT_BLOCKED_COOLDOWN_HOURS` (6h) and robots-disallowed URLs for 24h during scheduled runs.
- **Politeness, `robots.txt` and circuit behavior.** RFC 9309 `robots.txt` cached per origin (24h on success, short cache on 5xx/unavailable), honoring `Crawl-delay`. Per-domain locks and 20-45s jittered delays shared between HTTP and browser requests; global browser semaphore (`MAX_CONCURRENT_SCRAPES`); exponential backoff on HTTP `403`/`429`/`503` and detected bot walls (a 200 bot wall never resets backoff; `record_success` only fires after a verified extracted price). Dossier builder respects `robots.txt` and `noai`/`noimageai` meta/header signals, strips author emails and `@handles` before FTS5 indexing and LLM prompts (GDPR data minimization), and caps PDF/HTML downloads.

## Stack (3 containers, `linux/arm64` and `linux/amd64`)

- `searxng`: `searxng/searxng` internal-only meta-search with JSON format enabled.
- `browserless`: `ghcr.io/browserless/chromium:v2.67.0` internal-only token-protected headless Chromium.
- `core-engine`: Python 3.12, FastAPI (single Uvicorn worker, `--workers 1`), SQLModel, APScheduler (`coalesce=True`, `max_instances=1`), HTMX, Tailwind, Chart.js, SQLite WAL (`NullPool`, `busy_timeout=30000`), FTS5.

## Quick Start

```bash
cp .env.example .env
# Generate local secrets in .env:
#   openssl rand -hex 32  -> SEARXNG_SECRET
#   openssl rand -hex 24  -> BROWSERLESS_TOKEN

mkdir -p data
# On Linux where your user UID differs from 1000:
#   sudo chown 1000:1000 data

docker compose up -d --build
```

Open `http://127.0.0.1:8000`.

1. Click the destination pill (`16121 / IT` by default) and set your real postal code and country.
2. Paste a product link, EAN or name and click **Track price** (optionally fill **Alert me under**).
3. The product view opens automatically with live offers as they are found. Click any offer's **Open store** to buy.

Optional LLM (`LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`) and Telegram (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) credentials in `.env` enable normalization/fallback/dossier synthesis and Telegram alerts. Deterministic discovery, HTTP/JSON-LD/browser scraping, optimization, target alerts and scheduling run without an LLM. `DAILY_TOKEN_BUDGET=0` means unlimited; any positive integer caps daily UTC tokens while leaving deterministic features running.

## Configuration

Full template in [`.env.example`](.env.example).

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | empty | Optional OpenAI-compatible LLM for entity matching, gated HTML fallback, canonical naming and dossiers. |
| `DAILY_TOKEN_BUDGET` | `100000` | Daily UTC LLM token cap (`0` = unlimited). |
| `API_KEY` | empty | Protects `/api/*`, HTMX partials and `/feeds/drops.xml` via `X-API-Key`, Bearer token, or Basic Auth (for RSS readers). Unauthenticated `/` renders only an empty shell with zero product data. Always set this before exposing outside `127.0.0.1` (prefer Tailscale/WireGuard). |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | empty | Enables consolidated Telegram alerts and initial discovery summary. Handles HTTP 429 `retry_after` and never logs bot-token URLs. |
| `SEARXNG_ENGINES` | `yahoo,yandex` | Engine names queried via SearXNG bang tokens (GET `engines` parameter is ignored by SearXNG, so bangs are used). Avoid `brave` HTML scraper (returns `/go/` redirect wrappers); `google cse` and `duckduckgo` are optional and more prone to policy changes or IP suspensions. |
| `SEARCH_PROVIDER` | `auto` | `auto`, `searxng`, `brave`, `serper`, `hybrid`. Discovery merges all available sources in `auto` and `hybrid`; non-discovery `search_web` in `auto` uses official keys first with SearXNG fallback to control spend. |
| `BRAVE_SEARCH_API_KEY` / `SERPER_API_KEY` | empty | Optional official search API keys. Brave uses `country`/`search_lang`; Serper uses `gl`/`hl`. |
| `SERPER_SHOPPING` | `true` | Adds Serper `/shopping` Google Shopping merchant candidates during discovery when `SERPER_API_KEY` is set. |
| `ENABLE_SHOP_CATALOG_DISCOVERY` / `SHOP_CATALOG_URL` | `true` / `https://mcp.shop.com/` | Keyless official Shopify Shop Catalog search. Strict overlap + page verification filters fuzzy catalog results. |
| `ENABLE_STOREFRONT_DISCOVERY` / `STOREFRONT_MAX_DOMAINS` | `true` / `20` | Public Shopify Suggest and WooCommerce Store API search on discovered retail domains. |
| `DEFAULT_POSTAL_CODE` / `DEFAULT_COUNTRY_CODE` / `DEFAULT_CURRENCY` | `16121` / `IT` / `EUR` | Defaults (overridable in UI preferences or per product). |
| `MAX_CONCURRENT_SCRAPES` | `2` | Simultaneous Chromium contexts cap. |
| `MIN_DOMAIN_DELAY_SEC` / `MAX_DOMAIN_DELAY_SEC` | `20` / `45` | Per-domain polite spacing (raised automatically by merchant `Crawl-delay`). |
| `BOT_BLOCKED_COOLDOWN_HOURS` | `6` | Cooldown before automatic retry of bot-blocked URLs on scheduled runs. |
| `MAX_OFFERS_PER_SCRAPE_CYCLE` | `24` | Maximum non-manual offers checked per refresh pass (least recently checked first). |
| `RESPECT_ROBOTS_TXT` | `true` | Honor merchant `robots.txt` and `Crawl-delay` on automated server fetches. Blocked robots URLs show manual browser links. |
| `SMART_MONITORING_ENABLED` | `true` | Adaptive per-product intervals; `false` reverts to fixed `SCRAPE_INTERVAL_MINUTES`. |
| `SCRAPE_INTERVAL_MINUTES` / `MIN_SCRAPE_INTERVAL_MINUTES` / `MAX_SCRAPE_INTERVAL_MINUTES` | `60` / `30` / `360` | Base and bounds for adaptive price check intervals. |
| `SCHEDULER_TICK_MINUTES` | `15` | Due-time scheduler polling interval. |
| `DISCOVERY_REFRESH_HOURS` | `72` | Hours between new-store discovery runs per product. |
| `MIN_DISCOUNT_PERCENT` / `MIN_PRICE_DROP_EUR` | `15.0` / `5.00` | Minimum percentage AND absolute drop vs same-offer baseline (`MIN_PRICE_DROP_EUR` is compared in the target currency). |
| `ALERT_COOLDOWN_HOURS` | `24` | Per-offer cooldown unless price drops a further `MIN_PRICE_DROP_EUR`. |

## API Overview

- `GET /health`: status, version and feature flags (does not expose model/provider identifiers).
- `GET /api/products/summary`: watchlist with best precomputed offers, `target_price`, `buy_advice`, coupon/stale/shipping badges.
- `POST /api/products/track`: track by `name` (name, EAN or URL), optional `url`, `identifier`, `target_price`, `target_qty`, destination overrides, `auto_discover`. Deduplicates already tracked items (`already_tracked: true`).
- `PATCH /api/products/{id}`: update `target_price` (`null` clears), `target_qty`, destination overrides, `check_interval_minutes`, `monitoring_paused`.
- `POST /api/products/{id}/refresh?discover=false&background=false&force=true`: check offers. Set `force=false` to respect bot/robots cooldowns and 2-minute recently-checked skips.
- `POST /api/products/{id}/normalize`: re-normalize canonical name and GTIN.
- `DELETE /api/products/{id}`: soft-remove from watchlist (historical rows preserved).
- `GET /api/products/{id}/offers`: full optimization output, `shipping_known`, `gtin_verified`, `cost_basis`, `total_cost_complete`, `estimated_handling_fee`, unverified `promo_hints`, `excluded_offers`, `discovery_summary`.
- `POST /api/products/{id}/offers`: add direct store URL and scrape it server-side.
- `POST /api/products/{id}/offers/manual`: save a price observed in your own browser (`shipping_known` explicit, optional `gtin`/`mpn`). User-verified manual offers are preserved by background refreshes. Known differing GTINs are still excluded to protect totals.
- `DELETE /api/products/{id}/offers/{offer_id}`: delete one offer (price snapshots detached, never cascade-deleted).
- `GET /api/products/{id}/history?days=30`: product trend series with `lowest_30d`, `median_30d`, `omnibus_30d_verified`.
- `GET /api/products/{id}/history.csv?days=30` and `GET /api/products/{id}/offers.csv`: formula-injection-sanitized CSV exports.
- `POST /api/products/{id}/coupons`, `PATCH /api/coupons/{id}`, `DELETE /api/coupons/{id}`, `GET /api/coupons`: coupon CRUD and `verified` flag.
- `GET /api/products/{id}/dossier`, `POST /api/products/{id}/dossier/rebuild`, `GET /api/products/{id}/ask?q=...`: datasheets/reviews dossier and FTS5 Q&A.
- `GET /api/stores`, `POST /api/stores/{domain}/rules`, `DELETE /api/stores/{domain}/rules`, `POST /api/stores/import`: merchant checkout policy memory (bulk import capped at 200 items).
- `GET /api/preferences`, `POST /api/preferences`: destination, currency and hard filters.
- `GET /api/usage`: daily token usage and budget.
- `GET /feeds/drops.xml`: RSS 2.0 feed of verified alerts from the last 7 days.

Example store rules (RFC 2606 `.example` domains) are in [`examples/store_rules.example.json`](examples/store_rules.example.json):

```bash
curl -X POST http://127.0.0.1:8000/api/stores/import \
  -H "Content-Type: application/json" \
  -d @examples/store_rules.example.json
```

## MCP Server (AI Agents)

[`integrations/mcp-server/server.py`](integrations/mcp-server/server.py) is a Python 3.9+ stdlib-only stdio MCP server (no pip/npm packages needed). It exposes 9 typed tools (`track_product`, `get_summary`, `get_offers`, `set_target_price`, `set_monitoring_paused`, `refresh_product`, `record_observed_offer`, `add_store_url`, `ask_dossier`) and returns pre-computed backend `Decimal` strings with explicit instructions never to recalculate prices or treat `Ship TBD` as final checkout cost.

Full setup for OpenCode V2, ZeroClaw and other MCP clients: [`integrations/mcp-server/README.md`](integrations/mcp-server/README.md).

## Official APIs, MCP and Agent Skills

MCP servers and agent skills are wrappers and instructions; they cannot bypass merchant anti-bot walls and do not replace official structured APIs. This backend already uses the official keyless Shopify Shop Catalog `search_catalog` MCP JSON-RPC endpoint and optional official Brave Search and Serper APIs. Higher-precision official sources can be enabled only when the user supplies credentials: Keepa MCP/REST for Amazon price history (subscription; own use only, no raw resale), the official read-only eBay MCP/Browse API (free eBay Developer keys), or approved merchant product-feed networks (Awin/Impact/CJ). Amazon Creators/PA-API is not used for tracking because Associates terms restrict price tracking/alerting and client-extension links without written approval. Google Merchant API only exposes your own merchant account, not public competitor lookup. Cardmarket, Games-Island and JunksPlayground do not offer a public anonymous product API and actively challenge automated HTML fetches, so their prices require manual observation or the browser extension.

## ZeroClaw / Telegram Skill

A canonical ZeroClaw skill directory lives at [`integrations/zeroclaw-skill/price-arbiter/`](integrations/zeroclaw-skill/price-arbiter/) containing `SKILL.md` and `scripts/pa.py` (stdlib CLI with compact Telegram-ready formatting, comma-decimal input support, target price, pause, manual prices, coupons, store rules and CSV exports).

ZeroClaw loads `SKILL.md` inside a named folder, not a loose `.md` file. Install it into a bundle your agent already uses (for example `shopping`):

```bash
# Option A: copy into an existing shared skill bundle directory, then audit:
mkdir -p ~/.zeroclaw/shared/skills/shopping
cp -R integrations/zeroclaw-skill/price-arbiter ~/.zeroclaw/shared/skills/shopping/price-arbiter
zeroclaw skills audit price-arbiter
zeroclaw skills list --agent <your_agent>
```

Or `zeroclaw skills install integrations/zeroclaw-skill/price-arbiter --bundle shopping`. Attach the bundle name in `agents.<alias>.skill_bundles` if not already present. Set `PRICE_ARBITER_URL` and, when `API_KEY` is set, `PRICE_ARBITER_API_KEY` (or `~/.zeroclaw/price_arbiter.env`).

## Browser Extension (Chrome / Firefox MV3)

Version **1.2.0**. Source and dedicated guide: [`integrations/chrome-extension/`](integrations/chrome-extension/) and [`integrations/chrome-extension/README.md`](integrations/chrome-extension/README.md). `manifest.json` targets Chromium and `manifest.firefox.json` targets Firefox desktop.

- **Chrome / Chromium:** `chrome://extensions` -> enable **Developer mode** -> **Load unpacked** -> select `integrations/chrome-extension/`.
- **Firefox desktop (unsigned temporary load):** replace `manifest.json` with a copy of `manifest.firefox.json`, open `about:debugging#/runtime/this-firefox` -> **Load Temporary Add-on** -> select `manifest.json`. For persistent Firefox use, self-distribute an AMO-signed `.xpi`.

What it does:

- Reads visible JSON-LD (`Product`, `ProductGroup`, `hasVariant`, nested `AggregateOffer.offers`, `shippingDetails`), meta, buy-box DOM and explicit GTIN/EAN labels on the active tab only (`activeTab` + `scripting` on click, `storage`).
- Prefers the product node matching the page URL/title and direct offer prices instead of blind `lowPrice`/first JSON-LD block.
- Validates GTIN checksum client-side and sends `gtin`/`mpn`/`seller` with your observed price so the backend can reject cross-product mismatches even on manual submissions.
- Detects visible destination shipping warnings (`Shipping isn't available in the country you selected`, `does not ship to`, `non spedisce in`, `spedizione non disponibile nel paese`) and sends `shipping_destination_supported=false` for that manual offer.
- Auto-selects the tracked product only on confident match (exact GTIN wins; never auto-attaches a barcode to a different GTIN watch). If unsure, you pick from the dropdown or click **Track this page**.
- **Track this page** sends the page's title/GTIN and optional checkbox **Also find other stores** (on by default) so the backend starts discovery across other merchants while your observed price is saved immediately, even on pages that block server scrapers.
- Shipping left blank means `shipping_known=false` (`Ship TBD`), never assumed 0.00.

Privacy and store-policy stance: permissions stay limited to `activeTab`, `scripting` and `storage`. The extension never runs in background tabs automatically, never modifies page DOM prices, and never injects, swaps or adds tracking parameters or cookies.

## Security Notes

- URLs are validated for scheme (`http`/`https`), embedded credentials, internal hostnames and literal/resolved private, loopback, link-local and reserved IP ranges (`validate_remote_url`). HTTP scraper and dossier downloads follow redirects manually and revalidate every hop. Browser navigation document requests and post-load `page.url` are revalidated; subresources to internal Docker/loopback hosts are aborted.
- Remote bodies are stream-bounded (`max_html_bytes`, `max_pdf_bytes` / `max_pdf_pages`, JSON probe caps). Playwright route filters block `file:` and non-public targets.
- FTS5 `MATCH` strings are tokenized and double-quoted. SQLite runs `foreign_keys=ON`, WAL, `busy_timeout=30000`, `NullPool`. Schema upgrades are strictly additive and idempotent (`ensure_schema_migrations`).
- Error logs never print Telegram bot-token URLs or scraped URLs containing tokens; stored `last_error` codes are clean short codes, not stack traces. `/health` does not expose configured LLM model names.

## Testing

Test suite runs on Python 3.12 (host Python <3.12 users can run inside Docker):

```bash
docker run --rm -v "$PWD:/work" -w /work python:3.12-slim \
  sh -c "pip install -q -r core-engine/requirements-dev.txt && pytest -q"
```

Covers 71 tests: deterministic `Decimal` optimizer and coupon permutations, Hypothesis property-based invariants (`verified=False` never changes totals, extra verified non-stacking coupon never raises best total, non-negative coherent totals), 2026 EU customs/UHF edge cases, US de minimis guard, GTIN/edition/capacity/accessory mismatch guards, canonical JSON-LD selection, per-offer alert isolation, adaptive monitoring math, target price and URL track API flows, partial-auth HTML leak guards, robots policy, PII stripping, MCP stdio subprocess end-to-end, API auth, CSV formula injection and HTMX rendering.

## License

[MIT](LICENSE)
