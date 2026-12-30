const DEFAULT_BASE_URL = "http://127.0.0.1:8000";

const MATCH_STOPWORDS = new Set([
  "the", "and", "for", "with", "buy", "price", "shop", "store", "online",
  "edition", "version", "pre", "order", "preorder", "www", "http", "https",
  "com", "net", "org", "products", "product", "item", "de", "it", "fr", "es",
]);

function setStatus(message, kind = "") {
  const el = document.getElementById("status");
  el.textContent = message;
  el.className = kind;
}

function setBusy(busy) {
  document.getElementById("save-btn").disabled = busy;
  document.getElementById("track-new-btn").disabled = busy;
}

async function getConfig() {
  const data = await chrome.storage.local.get(["baseUrl", "apiKey"]);
  return {
    baseUrl: (data.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, ""),
    apiKey: (data.apiKey || "").trim(),
  };
}

function buildHeaders(apiKey, withJson = false) {
  const headers = {};
  if (withJson) headers["Content-Type"] = "application/json";
  if (apiKey) headers["X-API-Key"] = apiKey;
  return headers;
}

function tokenizeForMatch(text) {
  return new Set(
    (text || "")
      .toLowerCase()
      .split(/[^a-z0-9]+/)
      .filter((t) => t.length >= 2 && !MATCH_STOPWORDS.has(t)),
  );
}

function isNumericGtin(value) {
  return /^\d{8}(?:\d{4,6})?$/.test(String(value || "").trim());
}

function selectBestMatchingProduct(products, title, url, gtin = "") {
  if (!products.length) return null;
  const cleanGtin = isNumericGtin(gtin) ? String(gtin).trim() : "";

  // Exact GTIN match always wins and never attaches a barcode onto a different GTIN watch.
  if (cleanGtin) {
    for (const p of products) {
      if (String(p.identifier || "").trim() === cleanGtin) return String(p.id);
    }
  }

  const haystack = tokenizeForMatch(`${title || ""} ${url || ""}`);
  if (!haystack.size) return null;

  let bestId = null;
  let bestScore = 0;
  for (const p of products) {
    const pIdent = String(p.identifier || "").trim();
    if (cleanGtin && isNumericGtin(pIdent) && pIdent !== cleanGtin) {
      continue; // Never auto-attach a different barcode to this tracked product.
    }
    const tokens = tokenizeForMatch(`${p.name || ""} ${p.original_query || ""} ${p.identifier || ""}`);
    if (!tokens.size) continue;
    let hits = 0;
    for (const tok of tokens) {
      if (haystack.has(tok)) hits += 1;
    }
    const score = hits / tokens.size;
    const threshold = cleanGtin ? 0.6 : 0.5;
    if (score >= threshold && score > bestScore) {
      bestScore = score;
      bestId = String(p.id);
    }
  }
  return bestId;
}

// Self-contained function injected into the active tab via chrome.scripting.executeScript.
function extractVisibleProductInfo() {
  const result = {
    title: document.title || "",
    price: "",
    shipping: "",
    currency: "",
    inStock: true,
    gtin: "",
    mpn: "",
    seller: "",
    shippingUnavailable: false,
  };

  function validNumericGtin(raw) {
    const d = String(raw || "").replace(/[\s-]+/g, "");
    if (!/^\d{8}(?:\d{4,6})?$/.test(d)) return "";
    let sum = 0;
    for (let i = 0; i < d.length - 1; i++) {
      const digit = Number(d[d.length - 2 - i]);
      sum += digit * (i % 2 === 0 ? 3 : 1);
    }
    const check = (10 - (sum % 10)) % 10;
    return check === Number(d[d.length - 1]) ? d : "";
  }

  function parseDecimalText(raw) {
    if (raw === null || raw === undefined) return "";
    const text = String(raw).trim();
    const match = text.match(/\d[\d.,\s\u00a0']*/);
    if (!match) return "";
    let token = match[0].replace(/[\s\u00a0']/g, "");
    if (token.includes(",") && token.includes(".")) {
      token = token.lastIndexOf(",") > token.lastIndexOf(".")
        ? token.replace(/\./g, "").replace(",", ".")
        : token.replace(/,/g, "");
    } else if (token.includes(",")) {
      const parts = token.split(",");
      token = parts[parts.length - 1].length === 2
        ? `${parts.slice(0, -1).join("")}.${parts[parts.length - 1]}`
        : parts[parts.length - 1].length === 3 && parts.length > 1
          ? parts.join("")
          : token.replace(",", ".");
    } else if ((token.match(/\./g) || []).length > 1) {
      token = token.replace(/\./g, "");
    }
    const num = Number(token);
    if (!Number.isFinite(num) || num < 0) return "";
    return num.toFixed(2);
  }

  function detectCurrencyFromText(raw, hostname) {
    const text = (raw || "").trim();
    const upper = text.toUpperCase();
    const isoCodes = [
      "EUR", "USD", "GBP", "CHF", "MXN", "PLN", "CAD", "AUD", "JPY", "SEK",
      "DKK", "CZK", "NOK", "CLP", "BRL", "ARS", "COP", "PEN", "SGD", "NZD",
      "CNY", "HKD", "KRW", "TRY", "ZAR", "TWD", "THB", "MYR", "IDR", "INR", "PHP",
    ];
    if (upper.length === 3 && isoCodes.includes(upper)) return upper;
    if (text.includes("€")) return "EUR";
    if (text.includes("£")) return "GBP";
    if (text.includes("¥")) return "JPY";
    if (text.includes("$")) return "USD";
    if (text.toLowerCase().includes("zł")) return "PLN";
    if (/(?<![A-Za-z])fr\.\s*\d|\d\s*fr\.(?![A-Za-z])/i.test(text)) return "CHF";
    const isoRe = new RegExp(`(?<![A-Za-z])(${isoCodes.join("|")})(?![A-Za-z])`, "i");
    const m = text.match(isoRe);
    if (m) return m[1].toUpperCase();

    const host = (hostname || "").toLowerCase();
    const suffixes = [
      [".co.uk", "GBP"], [".uk", "GBP"], [".com.mx", "MXN"], [".mx", "MXN"],
      [".cl", "CLP"], [".com.br", "BRL"], [".br", "BRL"], [".ch", "CHF"],
      [".pl", "PLN"], [".se", "SEK"], [".dk", "DKK"], [".cz", "CZK"],
      [".no", "NOK"], [".co.jp", "JPY"], [".jp", "JPY"], [".ca", "CAD"],
      [".com.au", "AUD"], [".it", "EUR"], [".de", "EUR"], [".fr", "EUR"],
      [".es", "EUR"], [".nl", "EUR"], [".be", "EUR"], [".at", "EUR"], [".eu", "EUR"],
    ];
    for (const [suffix, code] of suffixes) {
      if (host.endsWith(suffix)) return code;
    }
    return "";
  }

  function mapAvailability(val) {
    const lower = String(val || "").toLowerCase();
    if (/outofstock|soldout|discontinued/.test(lower)) return false;
    return true;
  }

  function expandOffers(field) {
    const out = [];
    if (Array.isArray(field)) {
      for (const item of field) out.push(...expandOffers(item));
      return out;
    }
    if (!field || typeof field !== "object") return out;
    const types = Array.isArray(field["@type"]) ? field["@type"] : [field["@type"]];
    const isAggregate = types.some((t) => typeof t === "string" && t.toLowerCase().includes("aggregateoffer"));
    if (isAggregate && field.offers) {
      const nested = expandOffers(field.offers);
      if (nested.length) return nested.map((item) => ({ ...item, isAggregate: true }));
    }
    const rawPrice = field.price ?? field.lowPrice;
    const price = parseDecimalText(rawPrice);
    if (!price || Number(price) <= 0) return out;
    out.push({
      rawPrice,
      price,
      currencyRaw: field.priceCurrency || String(rawPrice),
      off: field,
      isAggregate,
    });
    return out;
  }

  function collectProductNodes(data) {
    const nodes = [];
    const queue = Array.isArray(data) ? [...data] : [data];
    const seen = new Set();
    while (queue.length) {
      const node = queue.shift();
      if (!node || typeof node !== "object" || seen.has(node)) continue;
      seen.add(node);
      if (Array.isArray(node["@graph"])) queue.push(...node["@graph"]);
      if (node.mainEntity) queue.push(node.mainEntity);
      if (node.hasVariant) {
        const variants = Array.isArray(node.hasVariant) ? node.hasVariant : [node.hasVariant];
        queue.push(...variants);
      }
      const types = Array.isArray(node["@type"]) ? node["@type"] : [node["@type"]];
      if (types.some((t) => typeof t === "string" && t.toLowerCase().endsWith("product"))) nodes.push(node);
    }
    return nodes;
  }

  function pathKey(value) {
    try { return new URL(value, location.href).pathname.replace(/\/+$/, "").toLowerCase(); } catch (_) { return ""; }
  }

  function titleTokens(value) {
    return new Set((value || "").toLowerCase().split(/[^a-z0-9]+/).filter((t) => t.length >= 2));
  }

  let best = null;
  const pagePath = pathKey(location.href);
  const pageTitleTokens = titleTokens(document.title || "");
  const scripts = document.querySelectorAll('script[type*="ld+json"]');
  for (const sc of scripts) {
    try {
      const nodes = collectProductNodes(JSON.parse(sc.textContent || ""));
      for (const node of nodes) {
        const offers = expandOffers(node.offers);
        if (!offers.length) continue;
        const nodePath = pathKey(node.url || node["@id"] || "");
        const nodeTitle = String(node.name || "");
        const nodeTokens = titleTokens(nodeTitle);
        const titleHits = [...pageTitleTokens].filter((t) => nodeTokens.has(t)).length;
        const titleSim = pageTitleTokens.size && nodeTokens.size ? titleHits / pageTitleTokens.size : 0;
        let gtin = "";
        for (const key of ["gtin13", "gtin14", "gtin12", "gtin8", "gtin"]) {
          const g = validNumericGtin(Array.isArray(node[key]) ? node[key][0] : node[key]);
          if (g) { gtin = g; break; }
        }
        let score = 0;
        if (nodePath && (nodePath === pagePath || pagePath.endsWith(nodePath) || nodePath.endsWith(pagePath))) score += 20;
        score += titleSim * 8 + (gtin ? 3 : 0);
        for (const entry of offers) {
          const off = entry.off || {};
          const offTypes = Array.isArray(off["@type"]) ? off["@type"] : [off["@type"]];
          const isDirectOffer = offTypes.some((t) => {
            const low = String(t || "").toLowerCase();
            return low.includes("offer") && !low.includes("aggregate");
          });
          let offerScore = score + (isDirectOffer ? 4 : 0);
          if (String(off.availability || "").toLowerCase().includes("instock")) offerScore += 1;
          if (!best || offerScore > best.score) best = { score: offerScore, node, entry };
        }
      }
    } catch (_) {
      // Ignore malformed JSON-LD blocks
    }
  }

  if (best) {
    const { node, entry } = best;
    const off = entry.off || {};
    if (node.name && typeof node.name === "string") result.title = node.name.trim();
    for (const key of ["gtin13", "gtin14", "gtin12", "gtin8", "gtin"]) {
      const g = validNumericGtin(Array.isArray(node[key]) ? node[key][0] : node[key]);
      if (g) { result.gtin = g; break; }
    }
    if (node.mpn) result.mpn = String(node.mpn).trim().slice(0, 64);
    result.price = entry.price;
    result.currency = detectCurrencyFromText(entry.currencyRaw, location.hostname);
    result.inStock = mapAvailability(off.availability);
    const details = Array.isArray(off.shippingDetails) ? off.shippingDetails[0] : off.shippingDetails;
    if (details && details.shippingRate && details.shippingRate.value !== undefined) {
      const shipParsed = parseDecimalText(details.shippingRate.value);
      if (shipParsed !== "") result.shipping = shipParsed;
    }
    if (node.seller && typeof node.seller === "object" && node.seller.name) result.seller = String(node.seller.name).trim();
    else if (off.seller && typeof off.seller === "object" && off.seller.name) result.seller = String(off.seller.name).trim();
  }

  let rawPriceText = "";
  let priceFromDom = false;
  const metaPrice =
    document.querySelector('meta[property="product:price:amount"]') ||
    document.querySelector('meta[property="og:price:amount"]') ||
    document.querySelector('[itemprop="price"]');
  if (metaPrice) {
    rawPriceText = (metaPrice.getAttribute("content") || metaPrice.textContent || "").trim();
  }

  if (!rawPriceText || !parseDecimalText(rawPriceText)) {
    const selectors = [
      "#corePriceDisplay_desktop_feature_div .a-offscreen",
      "#corePrice_feature_div .a-offscreen",
      "#apex_desktop .a-price .a-offscreen",
      "#centerCol .a-price .a-offscreen",
      "#ppd .a-price .a-offscreen",
      "[data-testid='price']",
      ".product-price",
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (!el) continue;
      const cand = (el.getAttribute("content") || el.textContent || "").trim();
      const parsed = parseDecimalText(cand);
      if (parsed && Number(parsed) > 0) {
        rawPriceText = cand;
        priceFromDom = true;
        break;
      }
    }
  }

  const finalPrice = parseDecimalText(rawPriceText);
  if (finalPrice && Number(finalPrice) > 0) {
    result.price = finalPrice;
  }

  const domCurrency = priceFromDom ? detectCurrencyFromText(rawPriceText, "") : "";
  const metaCur =
    document.querySelector('meta[property="product:price:currency"]') ||
    document.querySelector('meta[property="og:price:currency"]') ||
    document.querySelector('[itemprop="priceCurrency"]');
  const metaCurText = metaCur ? (metaCur.getAttribute("content") || metaCur.textContent || "") : "";
  result.currency = domCurrency || detectCurrencyFromText(metaCurText || rawPriceText, location.hostname);

  const availEl = document.querySelector("#availability");
  if (availEl) {
    const availText = (availEl.textContent || "").toLowerCase();
    if (/non disponibile|currently unavailable|out of stock|ausverkauft|rupture de stock|agotado/.test(availText)) {
      result.inStock = false;
    }
  }

  if (!result.gtin || !result.mpn) {
    const metaGtin = document.querySelector('meta[property="product:gtin"], meta[property="product:ean"], [itemprop="gtin13"], [itemprop="gtin8"]');
    if (!result.gtin && metaGtin) result.gtin = validNumericGtin(metaGtin.getAttribute("content") || metaGtin.textContent);
    const mpnEl = document.querySelector('[itemprop="mpn"], meta[property="product:mpn"]');
    if (!result.mpn && mpnEl) result.mpn = (mpnEl.getAttribute("content") || mpnEl.textContent || "").trim().slice(0, 64);
    if (!result.gtin) {
      const m = (document.body ? document.body.innerText.slice(0, 40000) : "").match(/\b(?:EAN|GTIN|UPC)\s*[:#]?\s*(\d{8,14})\b/i);
      if (m) result.gtin = validNumericGtin(m[1]);
    }
  }

  if (!result.seller) {
    const sellerEl = document.querySelector("#merchant-info, [data-feature-name='merchantInfo'], #tabular-buybox .tabular-buybox-text");
    const sellerText = sellerEl ? sellerEl.textContent || "" : "";
    const sm = sellerText.match(/(?:sold\s+by|venduto\s+da|verkauft\s+von|vendu\s+par)\s*:?\s*([^\n]{2,60})/i);
    if (sm) result.seller = sm[1].trim().slice(0, 200);
  }

  const pageText = document.body ? document.body.innerText.slice(0, 80000) : "";
  result.shippingUnavailable = /(?:(?:shipping|delivery)\s+isn['’]?t\s+available\s+in\s+the\s+country\s+you\s+selected|(?:shipping|delivery)\s+is\s+not\s+available\s+(?:in|for)\s+your\s+(?:country|location)|(?:doesn['’]?t|does\s+not)\s+ship\s+to|non\s+spedisce\s+in|spedizione\s+non\s+disponibile\s+nel\s+paese)/i.test(pageText);

  return result;
}

async function loadProducts(config, matchTitle = "", matchUrl = "", forceSelectId = null, gtin = "") {
  const select = document.getElementById("product");
  select.innerHTML = "";
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "Choose tracked product...";
  select.appendChild(placeholder);
  const resp = await fetch(`${config.baseUrl}/api/products/summary`, {
    headers: buildHeaders(config.apiKey),
  });
  if (!resp.ok) throw new Error(`Backend HTTP ${resp.status}`);
  const data = await resp.json();
  const items = data.products || [];
  if (!items.length) {
    placeholder.textContent = "No tracked products yet (click Track New)";
    return;
  }
  for (const p of items) {
    const opt = document.createElement("option");
    opt.value = String(p.id);
    opt.textContent = p.name + (p.identifier ? ` (${p.identifier})` : "");
    select.appendChild(opt);
  }
  const preferredId = forceSelectId || selectBestMatchingProduct(items, matchTitle, matchUrl, gtin);
  if (preferredId && [...select.options].some((o) => o.value === String(preferredId))) {
    select.value = String(preferredId);
  }
}

async function ensureHostPermission(baseUrl) {
  const u = new URL(baseUrl);
  if (u.hostname === "127.0.0.1" || u.hostname === "localhost") return true;
  const originPattern = `${u.protocol}//${u.host}/*`;
  const has = await chrome.permissions.contains({ origins: [originPattern] });
  if (has) return true;
  return chrome.permissions.request({ origins: [originPattern] });
}

async function sendOfferToProduct(config, productId) {
  const url = document.getElementById("url").value.trim();
  const title = document.getElementById("title").value.trim();
  const price = document.getElementById("price").value.trim();
  const shipRaw = document.getElementById("shipping").value.trim();
  const currency = document.getElementById("currency").value;
  const inStock = document.getElementById("in-stock").checked;

  if (!url) throw new Error("Open a product page (http/https) first.");
  if (!price || Number(price) <= 0) throw new Error("Enter a valid price.");

  const shippingKnown = shipRaw !== "";
  const shippingCost = shippingKnown ? shipRaw : "0.00";

  const resp = await fetch(`${config.baseUrl}/api/products/${productId}/offers/manual`, {
    method: "POST",
    headers: buildHeaders(config.apiKey, true),
    body: JSON.stringify({
      url,
      title: title || null,
      unit_price: price,
      shipping_cost: shippingCost,
      shipping_known: shippingKnown,
      currency,
      in_stock: inStock,
      gtin: document.getElementById("gtin-value").value || null,
      mpn: document.getElementById("mpn-value").value || null,
      seller: document.getElementById("seller-value").value || null,
      shipping_destination_supported: document.getElementById("shipping-unavailable-value").value === "false" ? false : null,
    }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
  return data;
}

document.addEventListener("DOMContentLoaded", async () => {
  const config = await getConfig();
  document.getElementById("base-url").value = config.baseUrl;
  document.getElementById("api-key").value = config.apiKey;

  let detectedTitle = "";
  let currentUrl = "";
  let detectedGtin = "";

  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && /^https?:\/\//.test(tab.url)) {
      currentUrl = tab.url;
      detectedTitle = tab.title || "";
      document.getElementById("url").value = currentUrl;
      document.getElementById("title").value = detectedTitle;
      try {
        const [{ result }] = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: extractVisibleProductInfo,
        });
        if (result) {
          if (result.title) {
            detectedTitle = result.title;
            document.getElementById("title").value = result.title;
          }
          if (result.price) document.getElementById("price").value = result.price;
          if (result.shipping !== "") document.getElementById("shipping").value = result.shipping;
          document.getElementById("in-stock").checked = result.inStock !== false;
          detectedGtin = result.gtin || "";
          document.getElementById("gtin-value").value = result.gtin || "";
          document.getElementById("mpn-value").value = result.mpn || "";
          document.getElementById("seller-value").value = result.seller || "";
          if (result.gtin) {
            document.getElementById("gtin-label").textContent = `GTIN verified on page: ${result.gtin}`;
          }
          if (result.shippingUnavailable) {
            document.getElementById("shipping-unavailable-value").value = "false";
            const warn = document.getElementById("shipping-warning");
            warn.style.display = "block";
            warn.textContent = "Shipping warning detected on this page: the store may not ship to your selected country. Saving will mark this offer as not shipping to your destination.";
          }
          if (result.currency) {
            const curSel = document.getElementById("currency");
            if ([...curSel.options].some((o) => o.value === result.currency)) {
              curSel.value = result.currency;
            }
          }
        }
      } catch (_) {
        // User can still enter price manually
      }
    }
  } catch (err) {
    setStatus(`Tab read error: ${err.message}`, "err");
  }

  try {
    await loadProducts(config, detectedTitle, currentUrl, null, detectedGtin);
  } catch (err) {
    setStatus(`Could not reach backend: ${err.message}`, "err");
  }
});

document.getElementById("save-settings").addEventListener("click", async () => {
  const baseUrl = document.getElementById("base-url").value.trim().replace(/\/+$/, "") || DEFAULT_BASE_URL;
  const apiKey = document.getElementById("api-key").value.trim();
  try {
    const granted = await ensureHostPermission(baseUrl);
    if (!granted) {
      setStatus("Host permission denied.", "err");
      return;
    }
    await chrome.storage.local.set({ baseUrl, apiKey });
    await loadProducts(
      { baseUrl, apiKey },
      document.getElementById("title").value,
      document.getElementById("url").value,
    );
    setStatus("Settings saved.", "ok");
  } catch (err) {
    setStatus(err.message, "err");
  }
});

document.getElementById("save-btn").addEventListener("click", async () => {
  const productId = document.getElementById("product").value;
  if (!productId) {
    setStatus("Select a tracked product or click Track New.", "err");
    return;
  }

  const config = await getConfig();
  setBusy(true);
  try {
    setStatus("Sending...");
    const data = await sendOfferToProduct(config, productId);
    const shipNote = data.shipping_known ? `+${data.converted_shipping_cost} ship` : "ship TBD";
    const gtinNote = data.variant_flag ? ` WARNING: ${data.variant_flag}` : "";
    setStatus(
      `Saved ${data.unit_price} ${data.currency} (${shipNote}, +${data.estimated_vat} VAT)${gtinNote}`,
      "ok",
    );
  } catch (err) {
    setStatus(err.message, "err");
  } finally {
    setBusy(false);
  }
});

document.getElementById("track-new-btn").addEventListener("click", async () => {
  const title = document.getElementById("title").value.trim();
  const url = document.getElementById("url").value.trim();
  const price = document.getElementById("price").value.trim();

  if (!title || title.length < 2) {
    setStatus("Enter a product title first.", "err");
    return;
  }
  if (!url) {
    setStatus("Open a product page (http/https) first.", "err");
    return;
  }

  const config = await getConfig();
  setBusy(true);
  try {
    setStatus("Creating tracked product...");
    const trackResp = await fetch(`${config.baseUrl}/api/products/track`, {
      method: "POST",
      headers: buildHeaders(config.apiKey, true),
      body: JSON.stringify({
        name: title,
        identifier: document.getElementById("gtin-value").value || null,
        target_qty: 1,
        auto_discover: document.getElementById("discover-check").checked,
      }),
    });
    const created = await trackResp.json().catch(() => ({}));
    if (!trackResp.ok) throw new Error(created.detail || `HTTP ${trackResp.status}`);

    await loadProducts(config, title, url, created.id);

    if (price && Number(price) > 0) {
      const data = await sendOfferToProduct(config, created.id);
      const shipNote = data.shipping_known ? `+${data.converted_shipping_cost} ship` : "ship TBD";
      setStatus(
        `Tracked "${created.name}" & saved ${data.unit_price} ${data.currency} (${shipNote}, +${data.estimated_vat} VAT)`,
        "ok",
      );
    } else {
      setStatus(`Tracked "${created.name}". Enter a price and click Send Offer.`, "ok");
    }
  } catch (err) {
    setStatus(err.message, "err");
  } finally {
    setBusy(false);
  }
});
