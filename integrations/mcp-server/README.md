# Price Arbiter MCP Server

Official Model Context Protocol (MCP) server for a running **Price Arbiter** instance.

It is written in pure Python standard library (`Python 3.9+`, zero pip or npm packages to install) and speaks newline-delimited JSON-RPC 2.0 over stdio. All money, shipping, VAT/duty and coupon values come straight from the Price Arbiter backend as pre-computed `Decimal` strings; the server never computes prices locally.

## Tools exposed (9)

| Tool | Purpose |
| --- | --- |
| `track_product` | Track by name, EAN/UPC barcode or store URL; optional `target_price`, destination override and background discovery. |
| `get_summary` | Watchlist summary with precomputed best offer, `shipping_known`, target price and buy/wait label. |
| `get_offers` | Evaluated offers for one product, top candidates, unverified `promo_hints` (explicitly marked as not applied). |
| `set_target_price` | Set or clear (`null`) the target unit price alert. |
| `set_monitoring_paused` | Pause or resume automatic monitoring without deleting the watch. |
| `refresh_product` | Queue an offer check (`discover=true` also searches new stores); optional `wait=true` to block until complete. |
| `record_observed_offer` | Log a price seen by the user in their own browser. Omitting `shipping_cost` sets `Ship TBD`. |
| `add_store_url` | Add a direct store URL and scrape it server-side. |
| `ask_dossier` | Read technical dossier or query indexed datasheets/reviews via FTS5. |

## Configuration

Environment variables:

- `PRICE_ARBITER_URL` (default `http://127.0.0.1:8000`): base URL of your Price Arbiter instance.
- `PRICE_ARBITER_API_KEY` (optional): sent as `X-API-Key` header when your instance has `API_KEY` set.

Keep the MCP server process network-local: it talks only to `PRICE_ARBITER_URL`, never directly to merchant pages.

## OpenCode (V2)

Add to global `~/.config/opencode/opencode.jsonc` (or project `.opencode/opencode.json`) under `mcp.servers`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "price-arbiter": {
        "type": "local",
        "command": ["python3", "/absolute/path/to/price-arbiter/integrations/mcp-server/server.py"],
        "environment": {
          "PRICE_ARBITER_URL": "http://127.0.0.1:8000",
          "PRICE_ARBITER_API_KEY": "{env:PRICE_ARBITER_API_KEY}"
        },
        "protocol": "legacy"
      }
    }
  }
}
```

If `API_KEY` is empty on the backend, omit `PRICE_ARBITER_API_KEY` from `environment` (an unset env reference substitutes an empty string). OpenCode reloads MCP config on save, or use `/mcps` to inspect connection status.

## ZeroClaw

Add to `~/.zeroclaw/config.toml` (or merge with `zeroclaw config`):

```toml
[[mcp.servers]]
name = "price-arbiter"
transport = "stdio"
command = "python3"
args = ["/absolute/path/to/price-arbiter/integrations/mcp-server/server.py"]
enforce_path_policy = false
tool_timeout_secs = 90

[mcp_bundles.price-arbiter]
servers = ["price-arbiter"]

# In your existing agent table (merge, do not duplicate table headers):
# [agents.your_agent]
# mcp_bundles = ["price-arbiter"]
```

Notes for ZeroClaw:

- `enforce_path_policy = false` is required because tool arguments include URLs, not workspace file paths.
- Defining a server does not grant it to any agent: attach `price-arbiter` through `mcp_bundles`.
- MCP tools are exposed with double underscore naming: `price-arbiter__get_offers`, `price-arbiter__track_product`, and so on. Prefer read-only tools in `auto_approve`; keep write tools behind human confirmation where possible.
- New sessions pick up bundle grants. You can also use the bundled `pa.py` REST skill in parallel; both call the same backend with identical `Decimal` results.

## Other MCP clients

Command: `python3 /absolute/path/to/price-arbiter/integrations/mcp-server/server.py`

Transport: `stdio`, protocol versions `2024-11-05` through `2025-11-25` (echoes the client's requested legacy `protocolVersion`).
