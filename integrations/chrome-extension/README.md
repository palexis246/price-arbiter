# Price Arbiter Quick Add (Browser Extension)

Manifest V3 extension for Chrome/Chromium and Firefox desktop. It sends the product page you are viewing, with the visible price and shipping you confirm, to your self-hosted Price Arbiter instance.

Version `1.2.0` aligns extraction with the backend:

- Parses JSON-LD `Product`, `ProductGroup`, `hasVariant` and nested `AggregateOffer.offers` (uses child offer prices instead of a misleading `lowPrice` when present).
- Prefers the product node matching the page URL/title and keeps explicit direct offers over aggregate offers.
- Extracts checksum-valid GTIN/EAN/UPC (and MPN) from JSON-LD, meta, microdata or explicit page text.
- Detects common visible shipping warnings such as `Shipping isn't available in the country you selected`, `does not ship to`, `non spedisce in`, `spedizione non disponibile nel paese`. When detected, it marks the submitted manual offer `shipping_destination_supported=false`, so Price Arbiter excludes it for that destination instead of treating shipping as `0.00`.
- Extracts seller from JSON-LD or common buy-box labels (`Sold by`, `Venduto da`, `Verkauft von`, `Vendu par`).
- Shipping left blank stays `shipping_known=false` (`Ship TBD`), never assumed free shipping.
- Client-side product matching requires exact GTIN when both sides have barcodes; it never auto-attaches a barcode to a different product watch.

## Install

Chrome / Chromium:

1. Open `chrome://extensions`.
2. Enable **Developer mode**.
3. Click **Load unpacked** and select this `integrations/chrome-extension/` directory.

Firefox desktop:

1. Temporarily copy `manifest.firefox.json` over `manifest.json` (or package a release directory with that manifest).
2. Open `about:debugging#/runtime/this-firefox`.
3. Click **Load Temporary Add-on** and select `manifest.json`.
4. For persistent Firefox installation, publish a self-distributed AMO-signed `.xpi`.

Firefox Android:

Use **Share -> Telegram** to send the product URL and observed price to your assistant/ZeroClaw Telegram flow, which saves it through `POST /api/products/{id}/offers/manual`.

## Permissions and Privacy

- `activeTab`: reads the page only after you click the extension button.
- `scripting`: runs the read-only extraction function on the active tab.
- `storage`: stores backend URL and optional API key locally in the browser.
- `host_permissions` are limited to localhost/`127.0.0.1`; remote backend hosts require an explicit optional permission grant.
- No background service worker, no automatic browsing, no checkout, no page modification, no tracking parameters or cookies, no stealth or CAPTCHA bypass.

For a remote backend, prefer a private VPN such as Tailscale or WireGuard and set `API_KEY` on the server. Enter the same API key under **Backend settings**.

## Use on Blocked Stores

Some stores (for example Cloudflare/reCAPTCHA-protected marketplaces) block automated server fetches. That is expected and is never bypassed. Open the page in your own browser, solve any browser challenge yourself, confirm the live price and shipping, then click the extension:

- **Save price** attaches the observed price to the selected tracked product.
- **Track this page** creates the product from the page title/GTIN and saves the observed price. Keep **Also find other stores** enabled to start discovery while preserving your browser-observed price.

If the page displays a destination shipping warning, the extension warns you and marks the manual offer as not shipping to the selected destination.

## Backend Contract

The extension calls:

- `GET /api/products/summary`
- `POST /api/products/track`
- `POST /api/products/{id}/offers/manual` with `url`, `title`, `unit_price`, `shipping_cost`, `shipping_known`, `currency`, `in_stock`, `gtin`, `mpn`, `seller`, and optional `shipping_destination_supported`.

See the root [`README.md`](../../README.md) for backend setup and API documentation.
