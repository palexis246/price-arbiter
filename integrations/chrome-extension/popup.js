const DEFAULT_BASE_URL = "http://127.0.0.1:8000";

function setStatus(message, kind = "") {
  const el = document.getElementById("status");
  el.textContent = message;
  el.className = kind;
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

function extractVisibleProductInfo() {
  const result = { title: document.title || "", price: "", currency: "" };

  const scripts = document.querySelectorAll('script[type*="ld+json"]');
  for (const sc of scripts) {
    try {
      const raw = JSON.parse(sc.textContent || "");
      const queue = Array.isArray(raw) ? [...raw] : [raw];
      while (queue.length) {
        const node = queue.shift();
        if (!node || typeof node !== "object") continue;
        if (Array.isArray(node["@graph"])) queue.push(...node["@graph"]);
        const types = Array.isArray(node["@type"]) ? node["@type"] : [node["@type"]];
        if (!types.some((t) => typeof t === "string" && t.toLowerCase().endsWith("product"))) continue;
        if (node.name && typeof node.name === "string") result.title = node.name.trim();
        const offers = Array.isArray(node.offers) ? node.offers : node.offers ? [node.offers] : [];
        for (const off of offers) {
          if (off && (off.price || off.lowPrice)) {
            result.price = String(off.price || off.lowPrice).replace(",", ".");
            if (off.priceCurrency) result.currency = String(off.priceCurrency).toUpperCase();
            return result;
          }
        }
      }
    } catch (_) {
      // Ignore malformed JSON-LD blocks
    }
  }

  const metaPrice =
    document.querySelector('meta[property="product:price:amount"]') ||
    document.querySelector('meta[property="og:price:amount"]') ||
    document.querySelector('[itemprop="price"]');
  if (metaPrice) {
    const val = metaPrice.getAttribute("content") || metaPrice.textContent || "";
    const cleaned = val.trim().replace(/[^\d.,]/g, "");
    if (cleaned) {
      result.price = cleaned.includes(",") && !cleaned.includes(".")
        ? cleaned.replace(",", ".")
        : cleaned.replace(/,/g, "");
    }
  }

  const metaCur =
    document.querySelector('meta[property="product:price:currency"]') ||
    document.querySelector('meta[property="og:price:currency"]') ||
    document.querySelector('[itemprop="priceCurrency"]');
  if (metaCur) {
    const cur = (metaCur.getAttribute("content") || metaCur.textContent || "").trim().toUpperCase();
    if (cur.length === 3) result.currency = cur;
  }

  return result;
}

async function loadProducts(config) {
  const select = document.getElementById("product");
  select.innerHTML = "";
  const resp = await fetch(`${config.baseUrl}/api/products/summary`, {
    headers: buildHeaders(config.apiKey),
  });
  if (!resp.ok) throw new Error(`Backend HTTP ${resp.status}`);
  const data = await resp.json();
  const items = data.products || [];
  if (!items.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No tracked products yet";
    select.appendChild(opt);
    return;
  }
  for (const p of items) {
    const opt = document.createElement("option");
    opt.value = String(p.id);
    opt.textContent = p.name;
    select.appendChild(opt);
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

document.addEventListener("DOMContentLoaded", async () => {
  const config = await getConfig();
  document.getElementById("base-url").value = config.baseUrl;
  document.getElementById("api-key").value = config.apiKey;

  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && /^https?:\/\//.test(tab.url)) {
      document.getElementById("url").value = tab.url;
      document.getElementById("title").value = tab.title || "";
      try {
        const [{ result }] = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: extractVisibleProductInfo,
        });
        if (result) {
          if (result.title) document.getElementById("title").value = result.title;
          if (result.price) document.getElementById("price").value = result.price;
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
    await loadProducts(config);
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
    await loadProducts({ baseUrl, apiKey });
    setStatus("Settings saved.", "ok");
  } catch (err) {
    setStatus(err.message, "err");
  }
});

document.getElementById("save-btn").addEventListener("click", async () => {
  const productId = document.getElementById("product").value;
  const url = document.getElementById("url").value.trim();
  const title = document.getElementById("title").value.trim();
  const price = document.getElementById("price").value.trim();
  const shipping = document.getElementById("shipping").value.trim() || "0.00";
  const currency = document.getElementById("currency").value;

  if (!productId) {
    setStatus("Select a tracked product first.", "err");
    return;
  }
  if (!url) {
    setStatus("Open a product page (http/https) first.", "err");
    return;
  }
  if (!price || Number(price) <= 0) {
    setStatus("Enter a valid price.", "err");
    return;
  }

  const config = await getConfig();
  try {
    setStatus("Sending...");
    const resp = await fetch(`${config.baseUrl}/api/products/${productId}/offers/manual`, {
      method: "POST",
      headers: buildHeaders(config.apiKey, true),
      body: JSON.stringify({
        url,
        title: title || null,
        unit_price: price,
        shipping_cost: shipping,
        currency,
        in_stock: true,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    setStatus(
      `Saved ${data.unit_price} ${data.currency} -> ${data.converted_unit_price} (+${data.estimated_vat} VAT)`,
      "ok",
    );
  } catch (err) {
    setStatus(err.message, "err");
  }
});
