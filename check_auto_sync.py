import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
import re
import json
import os
import time

SITE_CANDIDATES = [
    "https://www.tennisprogent.be",
    "https://tennisprogent.be"
]
TENNISPRO_NL = "https://www.tennispro.nl"
STOCK_FILE = "stock.json"
MAX_ZICHTBAAR_AANTAL = 5

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8"
}

def fetch_text(url, timeout=15):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")

def get_jouwweb_product_urls():
    urls = set()
    sitemap_candidates = [f"{base}/sitemap.xml" for base in SITE_CANDIDATES]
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
                    elif any(link.startswith(b) and link.rstrip("/") != b for b in SITE_CANDIDATES):
                        urls.add(link)
        except Exception as e:
            print(f"Kon sitemap {sm_url} niet lezen: {e}")

    # Terugval: als sitemap niets oplevert, crawl interne links vanaf de startpagina
    if not urls:
        for base in SITE_CANDIDATES:
            try:
                home_html = fetch_text(base)
                for href in re.findall(r'href=["\']([^"\']+)["\']', home_html, re.IGNORECASE):
                    full = urllib.parse.urljoin(base, href).split("#")[0].split("?")[0]
                    if full.startswith(base) and full.rstrip("/") != base:
                        urls.add(full)
                if urls:
                    break
            except Exception as e:
                print(f"Kon startpagina {base} niet lezen: {e}")

    return sorted(urls)

def extract_page_info(page_url):
    try:
        html = fetch_text(page_url)
    except Exception:
        return "", []

    if "Artikelnummer:" not in html and "artikelnummer" not in html.lower():
        return "", []

    title = ""
    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.DOTALL | re.IGNORECASE)
    if m_h1:
        title = re.sub(r"<[^>]+>", " ", m_h1.group(1))
        title = re.sub(r"\s+", " ", title).strip()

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

    return title, sorted(unlimited_skus)

def title_words(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    stop = {"racket", "tennisracket", "tennistas", "tas", "snaar", "tennissnaar", "gr", "de", "het", "een"}
    return {w for w in words if len(w) >= 2 and w not in stop}

def search_tennispro_products(query_text):
    if not query_text or len(query_text.strip()) < 3:
        return []
    query = urllib.parse.quote(query_text.strip())
    suggest_url = f"{TENNISPRO_NL}/search/suggest.json?q={query}&resources[type]=product&resources[limit]=8"
    try:
        raw = fetch_text(suggest_url)
        data = json.loads(raw)
        return data.get("resources", {}).get("results", {}).get("products", [])
    except Exception as e:
        print(f"Zoekfout op tennispro.nl voor '{query_text}': {e}")
    return []

def find_best_tennispro_handle(base_ref, full_sku, page_title):
    expected_words = title_words(page_title)

    if page_title:
        clean_title = re.sub(r"\([^)]*\)", " ", page_title)
        clean_title = re.sub(r"\b(\d+)R\b", r"\1 Rackets", clean_title, flags=re.IGNORECASE)
        clean_title = re.sub(r"\s+", " ", clean_title).strip()
        products = search_tennispro_products(clean_title)
        best_handle = None
        best_score = -1
        for p in products:
            h = p.get("handle")
            p_title = p.get("title", "")
            if not h:
                continue
            p_words = title_words(p_title)
            overlap = len(expected_words & p_words)
            if ("jr" in expected_words) != ("jr" in p_words or "junior" in p_words):
                overlap -= 5
            if overlap > best_score:
                best_score = overlap
                best_handle = h
        if best_handle and best_score >= 2:
            return best_handle

    for candidate in [full_sku, base_ref]:
        if candidate and len(candidate) >= 4:
            products = search_tennispro_products(candidate)
            for p in products:
                h = p.get("handle")
                p_words = title_words(p.get("title", ""))
                if not h:
                    continue
                if not expected_words or len(expected_words & p_words) >= 1:
                    return h
    return None

def extract_variant_stock_counts(html, variants):
    variant_counts = {}
    for v in variants:
        vid = str(v.get("id", ""))
        if not vid:
            continue
        m = re.search(
            rf'\{{[^{{}}]*"id"\s*:\s*{vid}\b[^{{}}]*"(?:inventory_quantity|inventoryQuantity|quantity)"\s*:\s*"?(\d+)"?[^{{}}]*\}}',
            html,
            re.IGNORECASE
        )
        if m:
            qty = int(m.group(1))
            variant_counts[vid] = min(qty, MAX_ZICHTBAAR_AANTAL) if qty > 0 else 0
    return variant_counts

def check_shopify_product(handle):
    js_url = f"{TENNISPRO_NL}/products/{handle}.js"
    html_url = f"{TENNISPRO_NL}/products/{handle}"
    try:
        data = json.loads(fetch_text(js_url))
        variants = data.get("variants", [])
    except Exception as e:
        print(f"Kon {js_url} niet ophalen: {e}")
        return [], {}

    try:
        html = fetch_text(html_url)
        variant_counts = extract_variant_stock_counts(html, variants)
    except Exception:
        variant_counts = {}

    return variants, variant_counts

def build_status_object(is_avail, count):
    if not is_avail or count == 0:
        return {"status": "red", "text": "Niet op voorraad", "count": 0}
    if count is not None and 1 <= count <= 3:
        return {"status": "orange", "text": f"Nog {count} op voorraad", "count": count}
    return {"status": "green", "text": "Op voorraad", "count": count}

def normalize_suffix(text):
    t = text.strip().lower()
    m_grip = re.search(r"\bl([0-5])\b", t)
    if m_grip:
        return f"l{m_grip.group(1)}"
    m_gauge = re.search(r"\b([0-2])[.,](\d{2})\b", t)
    if m_gauge:
        return f"{m_gauge.group(1)}{m_gauge.group(2)}"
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
    print(f"   {len(urls)} pagina's gevonden.")

    base_items = {}
    for url in urls:
        title, found_skus = extract_page_info(url)
        for sku in found_skus:
            m = re.match(r"^([A-Za-z0-9]+?)(?:[-_]([A-Za-z0-9.]+))?$", sku)
            if m:
                base = m.group(1)
                entry = base_items.setdefault(base, {"skus": set(), "title": title})
                entry["skus"].add(sku)
                if title and not entry["title"]:
                    entry["title"] = title
        time.sleep(0.15)

    if not base_items:
        print("WAARSCHUWING: 0 producten gevonden op tennisprogent.be. Bestaande stock.json blijft behouden.")
        return

    print(f"2. {len(base_items)} unieke basisreferenties vergelijken met tennispro.nl...")
    for base_ref, info in base_items.items():
        sku_list = sorted(info["skus"])
        page_title = info["title"]
        sample_sku = sku_list[0] if sku_list else base_ref

        if len(base_ref) < 4:
            continue

        handle = find_best_tennispro_handle(base_ref, sample_sku, page_title)
        variants, variant_counts = check_shopify_product(handle) if handle else ([], {})

        if not handle or not variants:
            print(f"   Niet gevonden op tennispro.nl: {base_ref} ({page_title}) -> Niet op voorraad")
            for sku in sku_list:
                clean_sku = re.sub(r"[^a-z0-9]+", "_", sku.lower()).strip("_")
                results[f"auto_{clean_sku}"] = {"status": "red", "text": "Niet op voorraad", "count": 0}
            continue

        print(f"   Match gevonden: {base_ref} -> {handle} ({len(variants)} varianten)")
        found_keys_for_base = set()

        for v in variants:
            vid = str(v.get("id", ""))
            is_avail = bool(v.get("available", False))
            count = variant_counts.get(vid)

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
                k_base = f"{clean_handle}_{base_ref.lower()}"
                results[k_base] = status_obj
                found_keys_for_base.add(k_base)
                for sku in sku_list:
                    clean_sku = re.sub(r"[^a-z0-9]+", "_", sku.lower()).strip("_")
                    k_full = f"{clean_handle}_{clean_sku}"
                    results[k_full] = status_obj
                    found_keys_for_base.add(k_full)
            else:
                m_l = re.match(r"^l([0-5])$", suffix)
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
