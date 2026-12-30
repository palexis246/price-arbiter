---
name: price-arbiter
description: Track products and compare real landed prices (item + shipping to postal code + 2026 EU VAT/duty/UHF - verified coupons) through the local Price Arbiter backend. Handles target-price alerts, store links, EAN barcodes, user-observed prices on blocked stores, coupons, store rules, CSV exports and FTS5 technical dossiers.
version: 1.2.0
always: true
---

# Price Arbiter

Run the bundled stdlib CLI with the shell tool for every price, shipping, tax or coupon question:

`python3 <skill_dir>/scripts/pa.py <command>`

Replace `<skill_dir>` with the absolute directory containing this `SKILL.md` (for example `<zero-claw-home>/shared/skills/<bundle>/price-arbiter`). Refer to it as `PA` below. Never print `API_KEY`. The CLI reads `PRICE_ARBITER_URL` and `PRICE_ARBITER_API_KEY` from environment variables or `~/.zeroclaw/price_arbiter.env` (default URL `http://127.0.0.1:8000`).

## Non-negotiable rules

1. **Never do price arithmetic yourself.** Do not add shipping, convert currency, compute VAT/duty or apply discounts in your own reasoning. Quote the exact figures and labels returned by `PA` (such as `spedizione TBD (non confermata)` / `sped TBD`, `tassa gestione dogana UE`, `IVA importazione inclusa`, `dazi stimati`, `dato >24h`). `sped TBD` means shipping is NOT included in the total; never present it as final checkout cost.
2. **Always state currency and destination** (`postal_code / country_code`, `currency`) from the `PA` output.
3. **Coupons apply only when verified.** Backend math ignores any coupon with `verified=false`. Never claim a coupon discount is included until it is saved with `--verified` after user confirmation or enabled via `PA verify-coupon <coupon_id> true`. Treat `promo_hints` strictly as unverified text printed on the merchant page; never invent codes or values.
4. **Blocked stores:** never promise automated CAPTCHA bypass or stealth scraping. Show full clickable URLs from `PA blocked <product_id>` so the user can open them in Chrome/Firefox and capture the price with the Price Arbiter browser extension (v1.2.0 captures GTIN, seller, shipping-destination warnings and marks stale/blocked manual entries clearly). Suggest the Android Firefox Share -> Telegram flow for mobile manual prices.
5. **Destructive actions need confirmation:** always ask before `delete-product`, `delete-offer`, `delete-coupon`, `delete-store`.
6. **Technical Q&A uses dossier endpoints** (`dossier`, `dossier-rebuild`, `ask`), never improvised specs.

## Main commands

### Products, discovery and alerts
- Compact watchlist summary (`--raw` for JSON): `PA summary [--raw]`
- Track by name, EAN or direct store URL:
  `PA track "<name | EAN | https://store/item>" [--id <EAN/UPC/MPN>] [--qty 1] [--target <price>] [--postal <ZIP>] [--country <CC>] [--no-discover]`
  - Passing a `https://` URL triggers an immediate seed scrape to extract title, GTIN and price, then background discovery of other stores.
  - Tracking an already tracked product returns `already_tracked: true` instead of creating a duplicate card.
  - Backend sends a consolidated Telegram message on verified price drops, target price hits, and initial discovery completion when Telegram credentials are configured.
- Set or clear target unit price alert: `PA target <product_id> <price|none>`
- Pause or resume monitoring: `PA pause <product_id> <true|false>`
- Check offers (add `--discover` to also search new stores, `--background` to return immediately): `PA refresh <product_id> [--discover] [--background]`
- Re-normalize canonical name and EAN: `PA normalize <product_id>`
- Delete tracked product (after confirmation): `PA delete-product <product_id>`

### Offers, manual prices and CSV
- Full offer report formatted for Telegram (`--raw` for JSON): `PA offers <product_id> [--raw]`
- Links needing manual browser check: `PA blocked <product_id>`
- Add direct store URL and scrape: `PA add-url <product_id> "<url>"`
- Save user-observed price (supports EU comma decimals like `12,65`):
  `PA add-manual <product_id> "<url>" <price> [--currency EUR] [--shipping <cost>] [--title "<title>"] [--origin <CC>] [--out-of-stock]`
  Omit `--shipping` when shipping is not confirmed (`shipping_known=false`, shown as `TBD`).
- Mobile flow (Firefox Android -> Telegram): when user shares a URL plus price (e.g. `https://shop.example/item 12,65 EUR` or `12.65 EUR + 4.90 ship`), run `PA summary`, find the matching tracked product (ask only if genuinely ambiguous), and call `PA add-manual`. If none matches, run `PA track "<url>" --no-discover` or `PA track "<title>"` then `PA add-manual`.
- Remove offer (after confirmation): `PA delete-offer <product_id> <offer_id>`
- Price history JSON: `PA history <product_id> [--days 30]`
- CSV exports: `PA export-history <product_id> [--days 30] [--out file.csv]` and `PA export-offers <product_id> [--out file.csv]`

### Coupons
- List saved coupons: `PA coupons`
- Add coupon (`--verified` only after user confirms value/terms): `PA add-coupon <product_id> <domain> <code> <fixed|percent|free_shipping> <value> [--currency EUR] [--stackable] [--verified]`
- Mark verified/unverified: `PA verify-coupon <coupon_id> <true|false>`
- Delete coupon (after confirmation): `PA delete-coupon <coupon_id>`

### Dossier, merchant rules and preferences
- Read / rebuild dossier: `PA dossier <product_id>` and `PA dossier-rebuild <product_id>`
- Grounded technical question from indexed PDFs/reviews: `PA ask <product_id> "<question>"`
- Store rules: `PA stores`, `PA set-store <domain> [--origin CC] [--stack-sales true|false] [--pre-discount true|false] [--vat-included true|false] [--payments paypal,card] [--courier DHL] [--days N] [--notes "..."]`, `PA import-stores <json_file>`, `PA delete-store <domain>`
- Delivery and filters: `PA prefs` and `PA set-prefs [--postal CAP] [--country CC] [--currency EUR] [--max-days N] [--require-paypal true|false] [--allow-refurbished true|false] [--languages IT,EN] [--blocked-domains a.example] [--blocked-couriers name]`
- Health and LLM token usage: `PA health` and `PA usage`

## Telegram presentation

- For `PA summary`, `PA offers <id>` and `PA blocked <id>`, forward the formatted text produced by `PA` without altering numbers, warnings or URLs.
- If discovery is still running after `PA track`, tell the user briefly that results and the Telegram summary will follow automatically.
