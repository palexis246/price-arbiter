# Contributing to Price Arbiter

Thanks for helping make cross-border price tracking honest and deterministic.

## Ground Rules

1. **Money is `Decimal`, never `float`.** Arithmetic on prices, shipping, discounts, FX, VAT, duty and handling fees belongs in pure Python functions in `core-engine/engine/`, never inside an LLM prompt or agent tool.
2. **Never auto-apply unverified coupons.** Promo codes read from merchant pages stay `promo_hints` until a user explicitly verifies them.
3. **Respect stores and the law.** Do not submit PRs adding stealth plugins, CAPTCHA solvers, Cloudflare/Sicherheitscheck bypasses or residential proxy evasion. `robots.txt` and rate limits are respected by default.
4. **No hidden link rewriting.** URL decoration code must never change offer sort order or modify links in the browser extension.
5. **Keep extension and docs in sync.** When changing API fields, manual offer payloads, extraction rules or manifests, update `integrations/chrome-extension/`, its `README.md`, relevant CLI/MCP docs and tests together. Never add anti-bot bypass code (`captcha`, `turnstile`, `stealth`, cookie theft).
6. **Schema changes are additive.** Extend `SQLITE_MIGRATIONS` and `models.py` so `ensure_schema_migrations` upgrades existing SQLite files without dropping user data. Never write migrations that delete offers or price history.

## Running Tests

Requires Python 3.12 (or Docker):

```bash
pip install -r core-engine/requirements-dev.txt
pytest -q
```

When adding extraction or ranking heuristics, include fixture tests using real-world markup snippets (strip personal data and merchant-specific secrets) and property tests for mathematical invariants where applicable.

## Commit Hygiene

- Keep commits focused with clear messages.
- Never commit `.env`, `data/`, databases, personal postal codes, personal tokens or private assistant configs.
