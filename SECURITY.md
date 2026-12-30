# Security Policy

## Supported Versions

Security fixes target the latest `main` branch and the most recent tagged release.

## Reporting a Vulnerability

Please do not open public issues for exploitable vulnerabilities.

- Use GitHub's private vulnerability reporting ("Security" tab -> "Report a vulnerability") on this repository.
- Include affected endpoint/module, reproduction steps, expected impact and suggested mitigation.
- Allow reasonable time for triage and a coordinated fix before public disclosure.

## Scope and Threat Model Notes

Price Arbiter is designed to run self-hosted, bound to `127.0.0.1` by default. Before exposing it on a LAN, VPN or public host, set `API_KEY` and restrict network access (Tailscale/WireGuard recommended).

In-scope reports include:

- SSRF bypasses of `validate_remote_url` (redirect chains, DNS rebinding, browser navigation or subresource routes, storefront probes, PDF downloads, redirect unwrapping).
- Authentication bypass on `/api/*`, HTMX partials, CSV exports or `/feeds/drops.xml` when `API_KEY` is set, or private watchlist data leaking into unauthenticated HTML/health responses.
- SQLite injection (including FTS5 `MATCH` construction) or formula injection in CSV exports.
- Template/JavaScript XSS through merchant titles, snippets, coupons, dossier text or URLs.
- Secret leakage into logs, API responses or tracked files.

## Non-Goals and Intentional Boundaries

- **No anti-bot circumvention.** Stealth fingerprint plugins, CAPTCHA-solving services, Cloudflare bypass tools and residential proxy evasion are explicitly out of scope and will not be merged. `bot_challenge_blocked` and `robots_disallowed` are expected states designed to hand off to the user's own browser.
- **No checkout automation or link manipulation.** The browser extension never checks out and never alters merchant pages or cookies.
- **Single-tenant self-hosting.** Core defaults to one SQLite database, one user preference profile and one Uvicorn worker. Running multi-tenant public SaaS requires per-tenant isolation (separate container and database per tenant) and an external authentication layer in front of the UI.
