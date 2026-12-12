import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
import re
import json
import os
import time

JOUW_SITE = "https://www.tennisprogent.be"
TENNISPRO_NL = "https://www.tennispro.nl"
STOCK_FILE = "stock.json"
MAX_ZICHTBAAR_AANTAL = 5

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

def fetch_text(url, timeout=15):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")

def get_jouwweb_product_urls():
    urls = set()
    sitemap_candidates = [f"{JOUW_SITE}/sitemap.xml"]
    visited_sitemaps = set()

    while sitemap_candidates:
        sm_url = sitemap_candidates.pop(0)
        if sm_url in visited_sitemaps:
            continue
        visited_sitemaps.add(sm_url)
        try:
            xml_data = fetch_text(sm_url)
            root = ET.fromstring(xml_data)
            for loc in root.iter():
                if loc.tag.endswith("loc") and loc.text:
                    link = loc.text.strip()
                    if link.endswith(".xml"):
                        sitemap_candidates.append(link)
                    elif link.startswith(JOUW_SITE) and link.rstrip("/") != JOUW_SITE:
                        urls.add(link)
        except Exception as e:
            print(f"Kon sitemap {sm_url} niet lezen: {e}")
    return sorted(urls)

def extract_unlimited_skus_from_page(page_url):
    """Haalt alleen SKU's op van producten/varianten waarbij Voorraad op 'Onbeperkt' staat."""
    try:
        html = fetch_text(page_url)
    except Exception:
        return []

    if "Artikelnummer:" not in html and "artikelnummer" not in html.lower():
        return []

    unlimited_skus = set()
    variant_blocks = re.findall(r'\{[^{}]*"(?:sku|articleNumber|article_number)"\s*:\s*"[^"]+"[^{}]*\}', html, re.IGNORECASE)
    found_structured = False

    for block in variant_blocks:
        m_sku = re.search(r'"(?:sku|articleNumber|article_number)"\s*:\s*"([A-Za-z0-9._-]+)"', block, re.IGNORECASE)
        if not m_sku:
            continue
        found_structured = True
        sku = m_sku.group(1).strip()

        m_stock = re.search(r'"(?:stock|quantity|inventory)"\s*:\s*(\d+|null|true|false)', block, re.IGNORECASE)
        m_unlim = re.search(r'"(?:unlimited|isUnlimited|inStock)"\s*:\s*(true|false)', block, re.IGNORECASE)

        if m_stock:
            val = m_stock.group(1).lower()
            if val == "null" or val == "true":
                unlimited_skus.add(sku)
        elif m_unlim:
            if m_unlim.group(1).lower() == "true":
                unlimited_skus.add(sku)
        else:
            unlimited_skus.add(sku)

    if not found_structured:
        clean_text = re.sub(r"<[^>]+>", " ", html)
        has_own_stock_label = bool(re.search(r'(?:Nog\s+\d+\s+op\s+voorraad|\d+\s+op\s+voorraad|Uitverkocht)', clean_text, re.IGNORECASE))
        if not has_own_stock_label:
            for m in re.finditer(r"Artikelnummer:\s*([A-Za-z0-9._-]+)", clean_text):
                unlimited_skus.add(m.group(1).strip())

    return sorted(unlimited_skus)

def find_tennispro_product_handle(base_ref):
    query = urllib.parse.quote(base_ref)
    suggest_url = f"{TENNISPRO_NL}/search/suggest.json?q={query}&resources[type]=product&resources[limit]=5"
    try:
        raw = fetch_text(suggest_url)
        data = json.loads(raw)
        products = data.get("resources", {}).get("results", {}).get("products", [])
        for p in products:
            handle = p.get("handle")
            if handle:
                return handle
    except Exception as e:
        print(f"Zoekfout op tennispro.nl voor {base_ref}: {e}")
    return None

def extract_variant_stock_counts(html, variants):
    """Zoekt per variant-ID en in de pagina-HTML naar het hoogste zichtbare voorraadcijfer (5+ wordt 5)."""
    variant_counts = {}

    for v in variants:
        vid = str(v.get("id", ""))
        if not vid:
            continue
        found_nums = []
        for m in re.finditer(rf'"id"\s*:\s*{vid}\b.{{0,450}}?"(?:inventory_quantity|inventoryQuantity|quantity|stock)"\s*:\s*"?(\d+\+?)"?', html, re.DOTALL | re.IGNORECASE):
            raw_val = m.group(1).replace("+", "")
            found_nums.append(int(raw_val))
        if found_nums:
            variant_counts[vid] = min(max(found_nums), MAX_ZICHTBAAR_AANTAL)

    clean_text = re.sub(r"<[^>]+>", " ", html).replace("&nbsp;", " ")
    clean_text = re.sub(r"\s+", " ", clean_text)

    page_nums = []
    patterns = [
        r"(?:Nog\s*(?:maar)?|Slechts|Laatste|Only)\s*(\d+\+?)\s*(?:op\s*voorraad|stuks|in\s*stock|left)",
        r"(?:Available\s*stock|Stock|Voorraad)\s*:?\s*(\d+\+?)",
        r"(\d+\+?)\s*(?:op\s*voorraad|in\s*stock|disponibles?)"
    ]
    for pat in patterns:
        for m in re.finditer(pat, clean_text, re.IGNORECASE):
            raw_val = m.group(1).replace("+", "")
            page_nums.append(int(raw_val))

    page_max = min(max(page_nums), MAX_ZICHTBAAR_AANTAL) if page_nums else None
    return variant_counts, page_max

def check_shopify_product(handle):
    js_url = f"{TENNISPRO_NL}/products/{handle}.js"
    html_url = f"{TENNISPRO_NL}/products/{handle}"
    try:
        data = json.loads(fetch_text(js_url))
        variants = data.get("variants", [])
    except Exception as e:
        print(f"Kon {js_url} niet ophalen: {e}")
        return [], {}, None

    try:
        html = fetch_text(html_url)
        variant_counts, page_max = extract_variant_stock_counts(html, variants)
    except Exception:
        variant_counts, page_max = {}, None

    return variants, variant_counts, page_max

def build_status_object(is_avail, count):
    if not is_avail or count == 0:
        return {"status": "red", "text": "Niet op voorraad", "count": 0}
    if count is not None:
        capped = min(count, MAX_ZICHTBAAR_AANTAL)
        if 1 <= capped <= 3:
            return {"status": "orange", "text": f"Nog {capped} op voorraad", "count": capped}
        return {"status": "green", "text": f"Op voorraad ({capped} stuks)", "count": capped}
    return {"status": "green", "text": "Op voorraad", "count": None}

def normalize_suffix(text):
    t = text.strip().lower()
    m_grip = re.search(r"\bl([1-5])\b", t)
    if m_grip:
        return f"l{m_grip.group(1)}"
    m_gauge = re.search(r"1[.,](\d{2})", t)
    if m_gauge:
        return f"1{m_gauge.group(1)}"
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")

def main():
    results = {}
    if os.path.exists(STOCK_FILE):
        try:
            with open(STOCK_FILE, "r", encoding="utf-8") as f:
                results = json.load(f)
        except Exception:
            results = {}

    print("1. Productpagina's ophalen van tennisprogent.be...")
    urls = get_jouwweb_product_urls()
    print(f"   {len(urls)} pagina's gevonden in sitemap.")

    all_skus = set()
    for url in urls:
        found = extract_unlimited_skus_from_page(url)
        if found:
            all_skus.update(found)
        time.sleep(0.15)

    base_to_skus = {}
    for sku in all_skus:
        m = re.match(r"^([A-Za-z0-9]+?)(?:[-_]([A-Za-z0-9.]+))?$", sku)
        if m:
            base = m.group(1)
            base_to_skus.setdefault(base, []).append(sku)

    print(f"2. {len(base_to_skus)} unieke basisreferenties vergelijken met tennispro.nl...")
    for base_ref, sku_list in base_to_skus.items():
        if len(base_ref) < 4:
            continue

        handle = find_tennispro_product_handle(base_ref)
        variants, variant_counts, page_max = check_shopify_product(handle) if handle else ([], {}, None)

        if not handle or not variants:
            print(f"   Niet meer gevonden op tennispro.nl: {base_ref} -> Niet op voorraad")
            for sku in sku_list:
                clean_sku = re.sub(r"[^a-z0-9]+", "_", sku.lower()).strip("_")
                results[f"auto_{clean_sku}"] = {"status": "red", "text": "Niet op voorraad", "count": 0}
                for existing_key in list(results.keys()):
                    if existing_key.endswith(f"_{clean_sku}") or f"_{clean_sku}_" in existing_key:
                        results[existing_key] = {"status": "red", "text": "Niet op voorraad", "count": 0}
            continue

        print(f"   Match gevonden: {base_ref} -> {handle} ({len(variants)} varianten)")
        found_keys_for_base = set()

        for v in variants:
            vid = str(v.get("id", ""))
            is_avail = bool(v.get("available", False))
            count = variant_counts.get(vid)
            if count is None and len(variants) == 1:
                count = page_max

            status_obj = build_status_object(is_avail, count)

            v_title = v.get("title", "") or ""
            v_sku = (v.get("sku") or "").strip()
            clean_handle = re.sub(r"[^a-z0-9]+", "_", handle.lower()).strip("_")

            if v_sku:
                clean_v_sku = re.sub(r"[^a-z0-9]+", "_", v_sku.lower()).strip("_")
                k = f"{clean_handle}_{clean_v_sku}"
                results[k] = status_obj
                found_keys_for_base.add(k)

            suffix = normalize_suffix(v_title)
            if v_title.lower() == "default title" or len(variants) == 1:
                k = f"{clean_handle}_{base_ref.lower()}"
                results[k] = status_obj
                found_keys_for_base.add(k)
            else:
                m_l = re.match(r"^l([1-5])$", suffix)
                if m_l:
                    grip_num = m_l.group(1)
                    k1 = f"{clean_handle}_{base_ref.lower()}_{grip_num}"
                    k2 = f"{clean_handle}_{base_ref.lower()}_l{grip_num}"
                    results[k1] = status_obj
                    results[k2] = status_obj
                    found_keys_for_base.update([k1, k2])
                elif suffix:
                    k = f"{clean_handle}_{base_ref.lower()}_{suffix}"
                    results[k] = status_obj
                    found_keys_for_base.add(k)

        for sku in sku_list:
            clean_sku = re.sub(r"[^a-z0-9]+", "_", sku.lower()).strip("_")
            already_covered = any(k.endswith(f"_{clean_sku}") for k in found_keys_for_base)
            if not already_covered:
                results[f"auto_{clean_sku}"] = {"status": "red", "text": "Niet op voorraad", "count": 0}

        time.sleep(0.25)

    with open(STOCK_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("Klaar! stock.json is bijgewerkt.")

if __name__ == "__main__":
    main()
