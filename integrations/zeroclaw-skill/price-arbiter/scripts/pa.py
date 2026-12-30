#!/usr/bin/env python3
"""CLI helper for the Price Arbiter REST API (stdlib only, zero external deps)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ENV_FILE = Path.home() / ".zeroclaw" / "price_arbiter.env"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"


def _load_env_file() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_FILE.is_file():
        return values
    for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _get_config() -> tuple[str, str]:
    file_env = _load_env_file()
    base = (os.getenv("PRICE_ARBITER_URL") or file_env.get("PRICE_ARBITER_URL") or DEFAULT_BASE_URL).rstrip("/")
    api_key = (os.getenv("PRICE_ARBITER_API_KEY") or file_env.get("PRICE_ARBITER_API_KEY") or "").strip()
    return base, api_key


def _request_raw(
    method: str,
    path: str,
    body: Any | None = None,
    timeout: int = 120,
    accept: str = "application/json",
) -> str:
    base, api_key = _get_config()
    url = f"{base}{path}"
    headers: dict[str, str] = {"Accept": accept}
    data: bytes | None = None
    if api_key:
        headers["X-API-Key"] = api_key
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(json.dumps({"error": f"HTTP {exc.code}", "detail": detail}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from exc
    except urllib.error.URLError as exc:
        print(json.dumps({"error": "connection_failed", "detail": str(exc.reason)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from exc


def _request(method: str, path: str, body: Any | None = None, timeout: int = 120) -> Any:
    raw = _request_raw(method, path, body=body, timeout=timeout, accept="application/json")
    return json.loads(raw) if raw else {}


def _parse_bool(val: str) -> bool:
    low = val.strip().lower()
    if low in {"true", "1", "yes", "si", "on"}:
        return True
    if low in {"false", "0", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"Expected boolean (true/false), got: {val}")


def _normalize_amount(val: str) -> str:
    """Accept European comma decimals like '11,99' cleanly."""
    cleaned = val.strip().replace(" ", "")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            return cleaned.replace(".", "").replace(",", ".")
        return cleaned.replace(",", "")
    if "," in cleaned:
        return cleaned.replace(",", ".")
    return cleaned


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _format_offer_line(idx: int, c: dict[str, Any]) -> str:
    cur = c.get("currency", "EUR")
    parts = [f"{c['total_cost']} {cur} (merci {c['goods_subtotal']}"]
    raw_cur = c.get("raw_currency")
    if raw_cur and raw_cur != cur and c.get("raw_unit_price"):
        parts[0] += f", orig {c['raw_unit_price']} {raw_cur}/u"
    parts[0] += ")"

    if c.get("shipping_known"):
        parts.append(f"spedizione {c['shipping_cost']} {cur}")
    else:
        parts.append("spedizione TBD (non confermata)")

    vat = c.get("estimated_vat", "0.00")
    duty = c.get("estimated_duty", "0.00")
    uhf = c.get("estimated_handling_fee", "0.00")
    if vat != "0.00" or duty != "0.00" or uhf != "0.00":
        tax_bits = []
        if vat != "0.00":
            tax_bits.append(f"IVA importazione inclusa {vat}")
        if duty != "0.00":
            tax_bits.append(f"dazi stimati {duty}")
        if uhf != "0.00":
            tax_bits.append(f"tassa gestione dogana UE {uhf}")
        parts.append(" + ".join(tax_bits))

    if c.get("discount_total", "0.00") != "0.00":
        coupons = ", ".join(c.get("applied_coupons") or [])
        parts.append(f"sconto -{c['discount_total']}" + (f" [{coupons}]" if coupons else ""))

    badges: list[str] = []
    if c.get("ships_from_country"):
        badges.append(str(c["ships_from_country"]))
    if c.get("detected_language"):
        badges.append(f"lingua {c['detected_language']}")
    if c.get("gtin_verified"):
        badges.append("EAN verificato")
    if c.get("confidence_label"):
        badges.append(str(c["confidence_label"]))

    warnings: list[str] = []
    if c.get("is_cross_customs_ship_unknown"):
        warnings.append("spedizione intercontinentale + sdoganamento corriere esclusi")
    if c.get("is_stale"):
        warnings.append("dato >24h")
    if "price_outlier_check_variant" in (c.get("notes") or []):
        warnings.append("verifica singola unita")
    if "us_duty_and_sales_tax_tbd_de_minimis_ended" in (c.get("notes") or []):
        warnings.append("dazio e sales tax USA esclusi (de minimis abolito)")

    head = f"{idx}. {c['domain']} ({' | '.join(badges)}): " + " | ".join(parts)
    if warnings:
        head += " | ATTENZIONE: " + "; ".join(warnings)
    return f"{head}\n   {c['url']}"


def _format_offers_report(data: dict[str, Any]) -> str:
    dest = data.get("destination") or {}
    dest_str = f"{dest.get('postal_code', '?')} / {dest.get('country_code', '?')}"
    qty = data.get("target_qty", 1)
    cur = data.get("currency", "EUR")
    name = data.get("product_name") or f"Prodotto #{data.get('product_id')}"
    ean = data.get("identifier")

    lines = [
        f"Prodotto: {name} (#{data.get('product_id')})" + (f" | ID/EAN: {ean}" if ean else ""),
        f"Destinazione: {dest_str} | Quantita: {qty} | Valuta: {cur}",
    ]
    if data.get("target_price"):
        lines.append(f"Target prezzo unitario: {data['target_price']} {cur}")

    target_rows = [c for c in (data.get("candidates") or []) if c.get("quantity") == qty]
    if target_rows:
        lines.append("\nOfferte valide:")
        for i, c in enumerate(target_rows, start=1):
            lines.append(_format_offer_line(i, c))
    else:
        lines.append("\nOfferte valide: nessuna offerta idonea al momento.")

    best = data.get("best_for_target_qty")
    best_unit = data.get("best_unit_deal")
    if best and best_unit and best_unit.get("quantity", qty) > qty:
        if float(best_unit.get("effective_unit_cost", "0")) < float(best.get("effective_unit_cost", "0")):
            lines.append(
                f"\nConvenienza multi-pezzo: qty {best_unit['quantity']} su {best_unit['domain']} "
                f"abbassa il costo unitario a {best_unit['effective_unit_cost']} {cur} "
                f"(totale {best_unit['total_cost']} {cur})."
            )

    hints = data.get("promo_hints") or []
    if hints:
        lines.append("\nCodici trovati in pagina (non verificati, non applicati):")
        for h in hints:
            lines.append(f"- {h.get('code')} su {h.get('domain')}: {h.get('context', '')}")
    else:
        lines.append("\nCodici promo_hints in pagina: nessuno.")

    excluded = data.get("excluded_offers") or {}
    if excluded:
        groups: dict[str, list[str]] = {}
        for url, reasons in excluded.items():
            reason_key = ", ".join(reasons) if reasons else "excluded"
            groups.setdefault(reason_key, []).append(url)
        lines.append(f"\nOfferte escluse ({len(excluded)}):")
        ordered_keys = sorted(
            groups.keys(),
            key=lambda k: (0 if "bot_challenge_blocked" in k else 1, k),
        )
        for key in ordered_keys:
            lines.append(f"- [{key}]")
            for u in groups[key]:
                lines.append(f"  {u}")
    return "\n".join(lines)


def _format_summary_report(data: dict[str, Any]) -> str:
    dest = data.get("destination") or {}
    lines = [
        f"Destinazione: {dest.get('postal_code', '?')} / {dest.get('country_code', '?')} | "
        f"Valuta: {data.get('currency', 'EUR')} | Prodotti: {data.get('count', 0)}"
    ]
    for p in data.get("products") or []:
        if p.get("monitoring_paused"):
            status = "in pausa"
        elif p.get("is_pending"):
            status = "in discovery"
        elif p.get("is_refreshing"):
            status = "in refresh"
        else:
            status = f"{p.get('priced_count', 0)}/{p.get('offers_count', 0)} prezzate"
        ean = f" | EAN {p['identifier']}" if p.get("identifier") else ""
        lines.append(f"\n#{p['id']} {p['name']} (qty {p['target_qty']}{ean} | {status})")
        best = p.get("best_offer")
        if best:
            ship = f"sped {best['shipping_cost']}" if best.get("shipping_known") else "sped TBD"
            lang = f" | {best['detected_language']}" if best.get("detected_language") else ""
            lines.append(
                f"  Migliore: {best['total_cost']} {p['currency']} su {best['domain']} "
                f"({ship}{lang} | {best.get('confidence_label', 'Unverified')})"
            )
            if best.get("is_cross_customs_ship_unknown"):
                lines.append("  ATTENZIONE: spedizione intercontinentale + sdoganamento corriere esclusi.")
            if best.get("is_stale"):
                lines.append("  ATTENZIONE: dato >24h.")
            if not best.get("shipping_known"):
                lines.append("  NOTA: totale senza spedizione (sped TBD); apri il link per la spedizione reale.")
        else:
            lines.append("  Migliore: nessuna offerta idonea ancora.")
        if p.get("target_price"):
            lines.append(f"  Target prezzo unitario: {p['target_price']} {p['currency']}")
        if p.get("blocked_count", 0) > 0:
            lines.append(f"  Negozi da controllare a mano: {p['blocked_count']} (usa: PA blocked {p['id']})")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(prog="pa.py", description="Price Arbiter REST helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("usage")
    sub.add_parser("coupons")
    sub.add_parser("stores")
    sub.add_parser("prefs")

    p_sum = sub.add_parser("summary")
    p_sum.add_argument("--raw", action="store_true")

    p_track = sub.add_parser("track")
    p_track.add_argument("name")
    p_track.add_argument("--id", dest="identifier", default=None)
    p_track.add_argument("--qty", type=int, default=1)
    p_track.add_argument("--postal", default=None)
    p_track.add_argument("--country", default=None)
    p_track.add_argument("--no-discover", action="store_true")
    p_track.add_argument("--target", default=None, help="Target unit price alert (es. 199,90)")

    p_ref = sub.add_parser("refresh")
    p_ref.add_argument("product_id", type=int)
    p_ref.add_argument("--discover", action="store_true")
    p_ref.add_argument("--background", action="store_true")

    p_tgt = sub.add_parser("target")
    p_tgt.add_argument("product_id", type=int)
    p_tgt.add_argument("price", help="Prezzo decimale oppure none per rimuovere il target")

    p_pause = sub.add_parser("pause")
    p_pause.add_argument("product_id", type=int)
    p_pause.add_argument("paused", type=_parse_bool)

    p_norm = sub.add_parser("normalize")
    p_norm.add_argument("product_id", type=int)

    p_off = sub.add_parser("offers")
    p_off.add_argument("product_id", type=int)
    p_off.add_argument("--raw", action="store_true")

    p_blk = sub.add_parser("blocked")
    p_blk.add_argument("product_id", type=int)

    p_delp = sub.add_parser("delete-product")
    p_delp.add_argument("product_id", type=int)

    p_add_url = sub.add_parser("add-url")
    p_add_url.add_argument("product_id", type=int)
    p_add_url.add_argument("url")

    p_add_man = sub.add_parser("add-manual")
    p_add_man.add_argument("product_id", type=int)
    p_add_man.add_argument("url")
    p_add_man.add_argument("unit_price")
    p_add_man.add_argument("--currency", default="EUR")
    p_add_man.add_argument("--shipping", default=None)
    p_add_man.add_argument("--title", default=None)
    p_add_man.add_argument("--origin", default=None)
    p_add_man.add_argument("--out-of-stock", action="store_true")

    p_delo = sub.add_parser("delete-offer")
    p_delo.add_argument("product_id", type=int)
    p_delo.add_argument("offer_id", type=int)

    p_hist = sub.add_parser("history")
    p_hist.add_argument("product_id", type=int)
    p_hist.add_argument("--days", type=int, default=30)

    p_exh = sub.add_parser("export-history")
    p_exh.add_argument("product_id", type=int)
    p_exh.add_argument("--days", type=int, default=30)
    p_exh.add_argument("--out", default=None)

    p_exo = sub.add_parser("export-offers")
    p_exo.add_argument("product_id", type=int)
    p_exo.add_argument("--out", default=None)

    p_ac = sub.add_parser("add-coupon")
    p_ac.add_argument("product_id", type=int)
    p_ac.add_argument("domain")
    p_ac.add_argument("code")
    p_ac.add_argument("discount_type", choices=["fixed", "percent", "free_shipping"])
    p_ac.add_argument("discount_value")
    p_ac.add_argument("--currency", default="EUR")
    p_ac.add_argument("--stackable", action="store_true")
    p_ac.add_argument("--verified", action="store_true")

    p_vc = sub.add_parser("verify-coupon")
    p_vc.add_argument("coupon_id", type=int)
    p_vc.add_argument("verified", type=_parse_bool)

    p_dc = sub.add_parser("delete-coupon")
    p_dc.add_argument("coupon_id", type=int)

    p_dos = sub.add_parser("dossier")
    p_dos.add_argument("product_id", type=int)

    p_dos_r = sub.add_parser("dossier-rebuild")
    p_dos_r.add_argument("product_id", type=int)

    p_ask = sub.add_parser("ask")
    p_ask.add_argument("product_id", type=int)
    p_ask.add_argument("question")

    p_ss = sub.add_parser("set-store")
    p_ss.add_argument("domain")
    p_ss.add_argument("--origin", default=None)
    p_ss.add_argument("--stack-sales", type=_parse_bool, default=None)
    p_ss.add_argument("--pre-discount", type=_parse_bool, default=None)
    p_ss.add_argument("--vat-included", type=_parse_bool, default=None)
    p_ss.add_argument("--payments", default=None, help="Comma-separated methods, e.g. paypal,card")
    p_ss.add_argument("--courier", default=None)
    p_ss.add_argument("--days", type=int, default=None)
    p_ss.add_argument("--notes", default=None)

    p_imp = sub.add_parser("import-stores")
    p_imp.add_argument("json_file")

    p_ds = sub.add_parser("delete-store")
    p_ds.add_argument("domain")

    p_sp = sub.add_parser("set-prefs")
    p_sp.add_argument("--postal", default=None)
    p_sp.add_argument("--country", default=None)
    p_sp.add_argument("--currency", default=None)
    p_sp.add_argument("--max-days", type=int, default=None)
    p_sp.add_argument("--require-paypal", type=_parse_bool, default=None)
    p_sp.add_argument("--allow-refurbished", type=_parse_bool, default=None)
    p_sp.add_argument("--languages", default=None, help="Comma-separated ISO-2 codes (empty clears filter)")
    p_sp.add_argument("--blocked-domains", default=None, help="Comma-separated domains")
    p_sp.add_argument("--blocked-couriers", default=None, help="Comma-separated couriers")

    args = parser.parse_args()
    c = args.cmd

    if c == "health":
        _print_json(_request("GET", "/health", timeout=15))
    elif c == "summary":
        data = _request("GET", "/api/products/summary", timeout=20)
        if args.raw:
            _print_json(data)
        else:
            print(_format_summary_report(data))
    elif c == "usage":
        _print_json(_request("GET", "/api/usage", timeout=15))
    elif c == "coupons":
        _print_json(_request("GET", "/api/coupons", timeout=15))
    elif c == "stores":
        _print_json(_request("GET", "/api/stores", timeout=15))
    elif c == "prefs":
        _print_json(_request("GET", "/api/preferences", timeout=15))
    elif c == "track":
        payload = {
            "name": args.name,
            "identifier": args.identifier,
            "target_qty": args.qty,
            "postal_code_override": args.postal,
            "country_code_override": args.country,
            "auto_discover": not args.no_discover,
            "target_price": _normalize_amount(args.target) if args.target else None,
        }
        _print_json(_request("POST", "/api/products/track", payload, timeout=90))
    elif c == "target":
        tp = None if args.price.strip().lower() in {"none", "off", "clear", "null"} else _normalize_amount(args.price)
        _print_json(_request("PATCH", f"/api/products/{args.product_id}", {"target_price": tp}, timeout=20))
    elif c == "pause":
        _print_json(_request("PATCH", f"/api/products/{args.product_id}", {"monitoring_paused": args.paused}, timeout=20))
    elif c == "refresh":
        qs = f"?discover={'true' if args.discover else 'false'}&background={'true' if args.background else 'false'}"
        _print_json(_request("POST", f"/api/products/{args.product_id}/refresh{qs}", {}, timeout=240))
    elif c == "normalize":
        _print_json(_request("POST", f"/api/products/{args.product_id}/normalize", {}, timeout=30))
    elif c == "offers":
        data = _request("GET", f"/api/products/{args.product_id}/offers", timeout=20)
        if args.raw:
            _print_json(data)
        else:
            print(_format_offers_report(data))
    elif c == "blocked":
        data = _request("GET", f"/api/products/{args.product_id}/offers", timeout=20)
        excluded = data.get("excluded_offers") or {}
        found = [
            (url, ", ".join(reasons))
            for url, reasons in excluded.items()
            if any(r in {"bot_challenge_blocked", "extraction_failed", "robots_disallowed", "http_429"} for r in reasons)
        ]
        if not found:
            print(f"Nessun negozio bloccato o fallito per il prodotto #{args.product_id}.")
        else:
            print(f"Link da verificare manualmente per #{args.product_id} ({len(found)}):")
            for url, reason in found:
                print(f"- [{reason}] {url}")
    elif c == "delete-product":
        _print_json(_request("DELETE", f"/api/products/{args.product_id}", timeout=20))
    elif c == "add-url":
        _print_json(_request("POST", f"/api/products/{args.product_id}/offers", {"url": args.url}, timeout=90))
    elif c == "add-manual":
        ship_known = args.shipping is not None
        payload = {
            "url": args.url,
            "unit_price": _normalize_amount(args.unit_price),
            "shipping_cost": _normalize_amount(args.shipping) if ship_known else "0.00",
            "shipping_known": ship_known,
            "currency": args.currency,
            "in_stock": not args.out_of_stock,
            "title": args.title,
            "ships_from_country": args.origin,
        }
        _print_json(_request("POST", f"/api/products/{args.product_id}/offers/manual", payload, timeout=20))
    elif c == "delete-offer":
        _print_json(_request("DELETE", f"/api/products/{args.product_id}/offers/{args.offer_id}", timeout=20))
    elif c == "history":
        _print_json(_request("GET", f"/api/products/{args.product_id}/history?days={args.days}", timeout=20))
    elif c == "export-history":
        content = _request_raw("GET", f"/api/products/{args.product_id}/history.csv?days={args.days}", timeout=20, accept="text/csv")
        if args.out:
            Path(args.out).write_text(content, encoding="utf-8")
            print(f"Saved CSV to {args.out}")
        else:
            print(content, end="")
    elif c == "export-offers":
        content = _request_raw("GET", f"/api/products/{args.product_id}/offers.csv", timeout=20, accept="text/csv")
        if args.out:
            Path(args.out).write_text(content, encoding="utf-8")
            print(f"Saved CSV to {args.out}")
        else:
            print(content, end="")
    elif c == "add-coupon":
        payload = {
            "product_id": args.product_id,
            "domain": args.domain,
            "code": args.code,
            "discount_type": args.discount_type,
            "discount_value": _normalize_amount(args.discount_value),
            "currency": args.currency,
            "stackable": args.stackable,
            "verified": args.verified,
            "source": "telegram_verified" if args.verified else "manual",
        }
        _print_json(_request("POST", f"/api/products/{args.product_id}/coupons", payload, timeout=20))
    elif c == "verify-coupon":
        _print_json(_request("PATCH", f"/api/coupons/{args.coupon_id}", {"verified": args.verified}, timeout=20))
    elif c == "delete-coupon":
        _print_json(_request("DELETE", f"/api/coupons/{args.coupon_id}", timeout=20))
    elif c == "dossier":
        _print_json(_request("GET", f"/api/products/{args.product_id}/dossier", timeout=20))
    elif c == "dossier-rebuild":
        _print_json(_request("POST", f"/api/products/{args.product_id}/dossier/rebuild", {}, timeout=180))
    elif c == "ask":
        q = urllib.parse.quote(args.question)
        _print_json(_request("GET", f"/api/products/{args.product_id}/ask?q={q}", timeout=60))
    elif c == "set-store":
        payload = {}
        if args.origin is not None:
            payload["ships_from_country"] = args.origin
        if args.stack_sales is not None:
            payload["coupons_stackable_with_sales"] = args.stack_sales
        if args.pre_discount is not None:
            payload["free_shipping_applies_pre_discount"] = args.pre_discount
        if args.vat_included is not None:
            payload["vat_included"] = args.vat_included
        if args.payments is not None:
            payload["payment_methods"] = [x.strip().lower() for x in args.payments.split(",") if x.strip()]
        if args.courier is not None:
            payload["default_courier"] = args.courier
        if args.days is not None:
            payload["typical_delivery_days"] = args.days
        if args.notes is not None:
            payload["notes"] = args.notes
        dom = urllib.parse.quote(args.domain)
        _print_json(_request("POST", f"/api/stores/{dom}/rules", payload, timeout=20))
    elif c == "import-stores":
        data = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
        _print_json(_request("POST", "/api/stores/import", data, timeout=30))
    elif c == "delete-store":
        dom = urllib.parse.quote(args.domain)
        _print_json(_request("DELETE", f"/api/stores/{dom}/rules", timeout=20))
    elif c == "set-prefs":
        payload = {}
        if args.postal is not None:
            payload["postal_code"] = args.postal
        if args.country is not None:
            payload["country_code"] = args.country
        if args.currency is not None:
            payload["target_currency"] = args.currency
        if args.max_days is not None:
            payload["max_delivery_days"] = args.max_days
        if args.require_paypal is not None:
            payload["require_paypal"] = args.require_paypal
        if args.allow_refurbished is not None:
            payload["allow_refurbished"] = args.allow_refurbished
        if args.languages is not None:
            payload["preferred_languages"] = [x.strip().upper() for x in args.languages.split(",") if x.strip()]
        if args.blocked_domains is not None:
            payload["blocked_domains"] = [x.strip() for x in args.blocked_domains.split(",") if x.strip()]
        if args.blocked_couriers is not None:
            payload["blocked_couriers"] = [x.strip() for x in args.blocked_couriers.split(",") if x.strip()]
        _print_json(_request("POST", "/api/preferences", payload, timeout=20))


if __name__ == "__main__":
    main()
