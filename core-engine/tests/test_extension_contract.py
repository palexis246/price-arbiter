from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXT = ROOT / "integrations" / "chrome-extension"


def test_browser_extension_manifests_permissions_and_version():
    chrome = json.loads((EXT / "manifest.json").read_text())
    firefox = json.loads((EXT / "manifest.firefox.json").read_text())
    for manifest in (chrome, firefox):
        assert manifest["manifest_version"] == 3
        assert manifest["version"] == "1.2.0"
        assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage"}
        assert "background" not in manifest
        assert manifest["host_permissions"] == [
            "http://127.0.0.1:8000/*",
            "http://localhost:8000/*",
        ]
        assert set(manifest.get("optional_host_permissions", [])) == {"http://*/*", "https://*/*"}
    assert "gecko" in firefox.get("browser_specific_settings", {})


def test_browser_extension_extraction_and_no_bypass_code():
    popup_js = (EXT / "popup.js").read_text()
    popup_html = (EXT / "popup.html").read_text()

    # Parity with backend extraction/accuracy features.
    assert "expandOffers" in popup_js
    assert "AggregateOffer" not in popup_js  # checks lowercase @type handling instead
    assert "aggregateoffer" in popup_js.lower()
    assert "shippingUnavailable" in popup_js
    assert "shipping_destination_supported" in popup_js
    assert "shipping-warning" in popup_html
    assert "seller-value" in popup_html
    assert "GTIN verified on page" in popup_js

    # No anti-bot bypass, stealth, CAPTCHA solving, remote code loading or broad page mutation.
    lower = popup_js.lower()
    for forbidden in ("captcha", "turnstile", "stealth", "webrequest", "cookies", "eval(", "document.body.innerhtml ="):
        assert forbidden not in lower, f"unexpected forbidden pattern in extension: {forbidden}"
    html_lower = popup_html.lower()
    assert "https://cdn" not in html_lower
    assert 'src="http' not in html_lower and "src='http" not in html_lower
    assert 'href="http' not in html_lower and "href='http" not in html_lower
