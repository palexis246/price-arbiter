# Skill: Price Arbiter

Connect any ZeroClaw or Telegram-compatible assistant to a running **Price Arbiter** instance over REST.

## Strict Rules

1. **Never perform price arithmetic yourself.** Do not add shipping, subtract discounts, convert currencies, estimate VAT/customs, or check free-shipping thresholds in your reasoning. Always report the exact figures returned by the Price Arbiter API.
2. **Never invent store policies, URLs, or coupon codes.** Only pass codes explicitly provided by the user or read back from `/api/coupons`.
3. **Always report currency and destination** (`postal_code` / `country_code`) alongside any net landed price.
4. **Separate technical Q&A from pricing.** Use `/api/products/{id}/dossier` and `/api/products/{id}/ask` for datasheet specs and review summaries; use `/api/products/summary` and `/api/products/{id}/offers` for prices.

## Configuration

Set the base URL of your self-hosted backend in your local environment (default `http://127.0.0.1:8000`). If `API_KEY` is configured on the backend, include header `X-API-Key: <API_KEY>` on every `/api/*` request.

## Endpoints

- **Track a product:** `POST /api/products/track`
  Body:
  ```json
  {
    "name": "Product Name",
    "identifier": "optional EAN/UPC/MPN",
    "target_qty": 1,
    "postal_code_override": null,
    "country_code_override": null,
    "auto_discover": true
  }
  ```
- **List tracked products & best landed prices:** `GET /api/products/summary`
- **Force refresh for one product:** `POST /api/products/{id}/refresh?discover=false&background=false`
  Set `discover=true` to run a fresh SearXNG discovery pass before scraping, and `background=true` to queue asynchronously and return immediately. When `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set, the backend automatically sends a one-shot Telegram discovery summary (best offer, `ship TBD` when unconfirmed, identifier, and `bot_challenge_blocked` links) when initial discovery completes for a newly tracked product.
- **Inspect all evaluated offers, destination, unverified `promo_hints`, & exclusions:** `GET /api/products/{id}/offers`
- **Add a direct store URL (scrape automatically):** `POST /api/products/{id}/offers`
  Body:
  ```json
  { "url": "https://store.example/product" }
  ```
- **Normalize canonical product name & GTIN:** `POST /api/products/{id}/normalize`
  Re-runs deterministic/LLM normalization using matched retail titles and populates `identifier` if a checksum-valid GTIN/EAN was extracted from verified offers.
- **Record a user-observed price (for stores behind `bot_challenge_blocked`):** `POST /api/products/{id}/offers/manual`
  Body:
  ```json
  {
    "url": "https://store.example/product",
    "unit_price": "12.65",
    "shipping_cost": "0.00",
    "shipping_known": true,
    "currency": "EUR",
    "in_stock": true,
    "title": "Optional product title",
    "ships_from_country": null
  }
  ```
  Set `"shipping_known": false` when the user did not confirm shipping cost. Manual entries are preserved during automatic refreshes and still run through FX conversion, VAT/duty estimation, coupons, and optimization.
- **30-day price history (JSON / CSV):** `GET /api/products/{id}/history?days=30` and `GET /api/products/{id}/history.csv?days=30`
- **Export evaluated offers as CSV:** `GET /api/products/{id}/offers.csv`
- **Read technical dossier:** `GET /api/products/{id}/dossier`
- **Rebuild technical dossier:** `POST /api/products/{id}/dossier/rebuild`
- **Ask technical question over indexed PDFs/reviews:** `GET /api/products/{id}/ask?q=<url-encoded-question>`
- **Save store checkout rules:** `POST /api/stores/{domain}/rules`
  Body (all fields optional):
  ```json
  {
    "coupons_stackable_with_sales": false,
    "free_shipping_applies_pre_discount": true,
    "ships_from_country": "DE",
    "vat_included": true,
    "payment_methods": ["paypal", "card"],
    "notes": "Free shipping threshold applies before coupon discount"
  }
  ```
- **Bulk import store rules:** `POST /api/stores/import` (JSON array up to 200 items, same schema as above with required `domain`)
- **Delete a store checkout rule:** `DELETE /api/stores/{domain}/rules`
- **Read / update delivery & filter preferences:**
  - `GET /api/preferences`
  - `POST /api/preferences`
  Body (all fields optional):
  ```json
  {
    "postal_code": "16121",
    "country_code": "IT",
    "target_currency": "EUR",
    "require_paypal": false,
    "blocked_couriers": [],
    "blocked_domains": [],
    "max_delivery_days": null,
    "allow_refurbished": false,
    "preferred_languages": []
  }
  ```
- **Add a coupon for a tracked product:** `POST /api/products/{id}/coupons`
- **Update / verify a coupon rule:** `PATCH /api/coupons/{coupon_id}` (e.g. `{"verified": true}`)
- **Delete a single offer from a product:** `DELETE /api/products/{id}/offers/{offer_id}`
- **Delete a coupon rule:** `DELETE /api/coupons/{coupon_id}`
- **Check daily token budget usage:** `GET /api/usage`

## Response Formatting Guidance

When replying to the user:
- Quote `total_cost`, `goods_subtotal`, `shipping_cost`, `estimated_vat`, `estimated_duty`, `discount_total`, and `applied_coupons` verbatim from the JSON response.
- If `shipping_known` is `false`, explicitly state that shipping was not published by the store and must be checked at checkout (do not call it "free shipping").
- Quote `confidence_label` and `detected_language` (when present) for each offer.
- If `is_cross_customs_ship_unknown` is `true`, warn that international shipping and carrier clearance fees are not included yet.
- If `is_stale` is `true`, warn that the offer has not been refreshed in over 24 hours.
- If `notes` contains `price_outlier_check_variant`, warn the user to verify the listing is a single unit of the exact product before buying.
- Never apply or present unverified `promo_hints` as confirmed discounts.
- If `best_unit_deal.quantity > target_qty`, explicitly note that buying the extra unit lowers `effective_unit_cost`.
- Surface any `excluded_offers` tagged `bot_challenge_blocked` as clickable links so the user can check them directly and reply with the observed price/shipping; when they do, call `POST /api/products/{id}/offers/manual`.
- When the user shares a bare URL plus price/shipping from a mobile browser share sheet (e.g. `https://store.example/item 11.99 EUR` or `12.65 EUR + 4.90 ship`), look up the matching tracked product via `GET /api/products/summary` (ask only if multiple products are ambiguous) and submit it immediately via `POST /api/products/{id}/offers/manual`.
- If `exists` is `false` on `/dossier`, offer to call `POST /api/products/{id}/dossier/rebuild`.
