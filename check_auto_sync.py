import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
import html as html_lib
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

    return sorted(urls)

def is_valid_sku(val):
    if not val or len(val) < 4 or len(val) > 35:
        return False
    low = val.lower()
    if low in {"staat", "none", "null", "true", "false", "meer", "ontdek", "bekijk", "bestel"}:
        return False
    if val.startswith(".") or "tolowercase" in low:
        return False
    return bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", val))

def slugify(text):
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")

def extract_page_info(page_url):
    try:
        raw_html = fetch_text(page_url)
    except Exception:
        return "", [], False

    is_product_page = ("/product/" in page_url.lower()) or ("in winkelwagen" in raw_html.lower())

    no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw_html, flags=re.DOTALL | re.IGNORECASE)
    no_scripts = re.sub(r"<style\b[^>]*>.*?</style>", " ", no_scripts, flags=re.DOTALL | re.IGNORECASE)
    decoded_html = html_lib.unescape(no_scripts)

    title = ""
    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", decoded_html, re.DOTALL | re.IGNORECASE)
    if m_h1:
        title = re.sub(r"<[^>]+>", " ", m_h1.group(1))
        title = re.sub(r"\s+", " ", title).strip()

    m_title = re.search(r"<title[^>]*>(.*?)</title>", decoded_html, re.DOTALL | re.IGNORECASE)
    if m_title:
        doc_title = re.sub(r"<[^>]+>", " ", m_title.group(1))
        doc_title = re.split(r"\|| - ", doc_title)[0]
        doc_title = re.sub(r"\s+", " ", doc_title).strip()
        if len(doc_title) > len(title):
            title = doc_title

    clean_text = re.sub(r"<[^>]+>", " ", decoded_html)
    clean_text = re.sub(r"\s+", " ", clean_text)

    found_skus = set()
    attr_patterns = [
        r'["\'](?:sku|articleNumber|article_number|productNumber|product_number|code|reference)["\']\s*:\s*["\']([A-Za-z0-9._-]{4,35})["\']',
        r'data-(?:sku|article-number|product-number)=["\']([A-Za-z0-9._-]{4,35})["\']',
        r'Artikelnummer\s*:?\s*([A-Za-z0-9._-]{4,35})'
    ]

    for pat in attr_patterns:
        for m in re.finditer(pat, decoded_html, re.IGNORECASE):
            cand = m.group(1).strip()
            if is_valid_sku(cand):
                found_skus.add(cand)
        for m in re.finditer(pat, clean_text, re.IGNORECASE):
            cand = m.group(1).strip()
            if is_valid_sku(cand):
                found_skus.add(cand)

    return title, sorted(found_skus), is_product_page

def title_words(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    stop = {
        "racket", "tennisracket", "tennistas", "tas", "snaar", "tennissnaar",
        "rol", "gr", "de", "het", "een", "onbesnaard", "besnaard", "grijs", "zwart", "wit", "blauw"
    }
    return {w for w in words if len(w) >= 2 and w not in stop}

def search_tennispro_products(query_text):
    if not query_text or len(query_text.strip()) < 3:
        return []
    query = urllib.parse.quote(query_text.strip())
    suggest_url = f"{TENNISPRO_NL}/search/suggest.json?q={query}&resources[type]=product&resources[limit]=10"
    try:
        raw = fetch_text(suggest_url)
        data = json.loads(raw)
        products = data.get("resources", {}).get("results", {}).get("products", [])
        if products:
            return products
    except Exception as e:
        print(f"Zoekfout op tennispro.nl voor '{query_text}': {e}")

    # Terugval op reguliere Shopify zoekpagina als suggest.json niets geeft
    try:
        search_html = fetch_text(f"{TENNISPRO_NL}/search?q={query}&type=product")
        handles = re.findall(r'/products/([a-z0-9-]+)', search_html, re.IGNORECASE)
        seen = set()
        fallback = []
        for h in handles:
            if h not in seen:
                seen.add(h)
                fallback.append({"handle": h, "title": h.replace("-", " ")})
                if len(fallback) >= 6:
                    break
        return fallback
    except Exception:
        return []

def build_title_queries(page_title):
    if not page_title:
        return []
    queries = []
    # 1. Zonder haakjes zoals (270 GR) of (200m)
    q1 = re.sub(r"\([^)]*\)", " ", page_title)
    q1 = re.sub(r"\b(\d+)R\b", r"\1 Rackets", q1, flags=re.IGNORECASE)
    q1 = re.sub(r"\b(onbesnaard|besnaard)\b", " ", q1, flags=re.IGNORECASE)
    q1 = re.sub(r"\s+", " ", q1).strip()
    if q1:
        queries.append(q1)

    # 2. Ook zonder kleurnaam achteraan (bijv. "Tennispro Tour Ace Spin 200m")
    q2 = re.sub(r"\b(grijs|zwart|wit|blauw|rood|geel|groen|oranje|roze)\b$", "", q1, flags=re.IGNORECASE).strip()
    if q2 and q2 not in queries:
        queries.append(q2)

    return queries

def find_best_tennispro_handle(base_ref, full_sku, page_title):
    expected_words = title_words(page_title)

    # 1. Zoek eerst op volledige SKU of basisreferentie
    for candidate in [full_sku, base_ref]:
        if candidate and len(candidate) >= 4 and not candidate.startswith("TITLE_"):
            products = search_tennispro_products(candidate)
            for p in products:
                h = p.get("handle")
                p_words = title_words(p.get("title", ""))
                if not h:
                    continue
                if not expected_words or len(expected_words & p_words) >= 1:
                    return h

    # 2. Zoek op opgeschoonde producttitel(s)
    for q_title in build_title_queries(page_title):
        products = search_tennispro_products(q_title)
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
            if ("lite" in expected_words) != ("lite" in p_words):
                overlap -= 3
            if ("team" in expected_words) != ("team" in p_words):
                overlap -= 3
            if ("rough" in expected_words) != ("rough" in p_words):
                overlap -= 4
            if ("spin" in expected_words) != ("spin" in p_words):
                overlap -= 4
            if ("200m" in page_title.lower()) and ("200" in p_title.lower()):
                overlap += 2
            if overlap > best_score:
                best_score = overlap
                best_handle = h
        if best_handle and best_score >= 2:
            return best_handle

    return None

def extract_variant_stock_counts(html, variants):
    variant_counts = {}
    for v in variants:
        vid = str(v.get("id", ""))
        if not vid:
            continue
        # Zoek zowel voor als na "id" naar inventory_quantity / quantity in hetzelfde variant-object
        patterns = [
            rf'\{{[^{{}}]*"id"\s*:\s*{vid}\b[^{{}}]*"(?:inventory_quantity|inventoryQuantity|quantity)"\s*:\s*"?(-?\d+)"?[^{{}}]*\}}',
            rf'\{{[^{{}}]*"(?:inventory_quantity|inventoryQuantity|quantity)"\s*:\s*"?(-?\d+)"?[^{{}}]*"id"\s*:\s*{vid}\b[^{{}}]*\}}'
        ]
        for pat in patterns:
            m = re.search(pat, html, re.IGNORECASE)
            if m:
                qty = int(m.group(1))
                variant_counts[vid] = min(qty, MAX_ZICHTBAAR_AANTAL) if qty > 0 else 0
                break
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

def normalize_suffix_variants(text):
    t = text.strip().lower()
    m_grip = re.search(r"\bl([0-5])\b", t)
    if m_grip:
        g = m_grip.group(1)
        return [g, f"l{g}"]
    m_gauge = re.search(r"\b([0-2])[.,](\d{2})\b", t)
    if m_gauge:
        a, b = m_gauge.group(1), m_gauge.group(2)
        return [f"{a}{b}", f"{a}.{b}", f"{a}_{b}"]
    s = slugify(t)
    return [s] if s else []

def main():
    results = {}

    print("1. Productpagina's ophalen van tennisprogent.be...")
    urls = get_jouwweb_product_urls()
    print(f"   {len(urls)} pagina's gevonden.")

    base_items = {}
    for url in urls:
        title, found_skus, is_product_page = extract_page_info(url)
        if not found_skus and is_product_page and title:
            found_skus = [f"TITLE_{slugify(title)}"]

        for sku in found_skus:
            m = re.match(r"^([A-Za-z0-9-]+?)(?:[-_]([0-9]{1,3}|CARTON|DOOS))?$", sku, re.IGNORECASE)
            base = m.group(1) if m else sku
            entry = base_items.setdefault(base, {"skus": set(), "title": title})
            entry["skus"].add(sku)
            if title and len(title) > len(entry["title"]):
                entry["title"] = title
        time.sleep(0.1)

    if not base_items:
        print("WAARSCHUWING: 0 producten gevonden op tennisprogent.be.")
        return

    print(f"2. {len(base_items)} unieke producten/referenties vergelijken met tennispro.nl...")
    for base_ref, info in base_items.items():
        sku_list = sorted(info["skus"])
        page_title = info["title"]
        sample_sku = sku_list[0] if sku_list else base_ref

        if len(base_ref) < 4:
            continue

        handle = find_best_tennispro_handle(base_ref, sample_sku, page_title)
        variants, variant_counts = check_shopify_product(handle) if handle else ([], {})

        if not handle or not variants:
            print(f"   NIET GEMATCHT op tennispro.nl: {base_ref} ({page_title})")
            continue

        print(f"   Match: {base_ref} ({page_title[:35]}) -> {handle} ({len(variants)} var)")
        clean_handle = slugify(handle)
        clean_base = slugify(base_ref)
        clean_title_key = f"title_{slugify(page_title)}" if page_title else ""

        for v in variants:
            vid = str(v.get("id", ""))
            is_avail = bool(v.get("available", False))
            count = variant_counts.get(vid)
            status_obj = build_status_object(is_avail, count)

            v_title = v.get("title", "") or ""
            v_sku = (v.get("sku") or "").strip()

            if v_sku:
                k = f"{clean_handle}_{slugify(v_sku)}"
                results[k] = status_obj

            suffixes = normalize_suffix_variants(v_title)
            if v_title.lower() == "default title" or len(variants) == 1:
                for prefix in filter(None, [clean_base, clean_title_key]):
                    results[f"{clean_handle}_{prefix}"] = status_obj
                for sku in sku_list:
                    results[f"{clean_handle}_{slugify(sku)}"] = status_obj
            else:
                for suf in suffixes:
                    for prefix in filter(None, [clean_base, clean_title_key]):
                        results[f"{clean_handle}_{prefix}_{suf}"] = status_obj

        time.sleep(0.2)

    with open(STOCK_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"Klaar! stock.json is bijgewerkt met {len(results)} items.")

if __name__ == "__main__":
    main()
