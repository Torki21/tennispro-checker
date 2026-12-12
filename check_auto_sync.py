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
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

def fetch_text(url, timeout=15):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")

def get_jouwweb_product_urls():
    """Leest de sitemap van tennisprogent.be uit en verzamelt alle pagina-URL's."""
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

def extract_skus_from_page(page_url):
    """Zoekt op een JouwWeb-productpagina naar alle artikelnummers (inclusief varianten)."""
    try:
        html = fetch_text(page_url)
    except Exception:
        return []

    if "Artikelnummer:" not in html and "artikelnummer" not in html.lower():
        return []

    skus = set()
    # 1. Zichtbare "Artikelnummer: XXXXX" in de pagina
    clean_text = re.sub(r"<[^>]+>", " ", html)
    for m in re.finditer(r"Artikelnummer:\s*([A-Za-z0-9._-]+)", clean_text):
        skus.add(m.group(1).strip())

    # 2. Varianten-data in JouwWeb JSON/HTML (bijv. 101567-1, 101567-2, 101567-3, 101567-4)
    for m in re.finditer(r'"(?:sku|articleNumber|article_number)"\s*:\s*"([A-Za-z0-9._-]+)"', html, re.IGNORECASE):
        val = m.group(1).strip()
        if val:
            skus.add(val)

    return sorted(skus)

def find_tennispro_product_handle(base_ref):
    """Zoekt via de Shopify suggest-API op tennispro.nl naar de product-handle."""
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

def check_shopify_variants(handle):
    """Haalt de .js van tennispro.nl op en leest per variant (gripmaat/dikte) de voorraad uit."""
    js_url = f"{TENNISPRO_NL}/products/{handle}.js"
    try:
        raw = fetch_text(js_url)
        data = json.loads(raw)
        return data.get("variants", [])
    except Exception as e:
        print(f"Kon {js_url} niet ophalen: {e}")
        return []

def normalize_suffix(text):
    """Zet variantnaam zoals 'L1', 'Grip 2', '1.25 mm' om naar een nette sleutel."""
    t = text.strip().lower()
    # Gripmaat L1..L5 -> 1..5 én l1..l5 herkenbaar maken
    m_grip = re.search(r"\bl([1-5])\b", t)
    if m_grip:
        return f"l{m_grip.group(1)}"
    # Snaardikte zoals 1.25 -> 125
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
        found = extract_skus_from_page(url)
        if found:
            print(f"   {url} -> SKUs: {found}")
            all_skus.update(found)
        time.sleep(0.15)

    # Groepeer variant-SKUs rond hun basisreferentie (bijv. 101567-1 -> basis 101567)
    base_to_skus = {}
    for sku in all_skus:
        # Splits op laatste '-' of '_' als er een variantnummer/dikte achter staat
        m = re.match(r"^([A-Za-z0-9]+?)(?:[-_]([A-Za-z0-9.]+))?$", sku)
        if m:
            base = m.group(1)
            base_to_skus.setdefault(base, []).append(sku)

    print(f"2. {len(base_to_skus)} unieke basisreferenties vergelijken met tennispro.nl...")
    for base_ref, sku_list in base_to_skus.items():
        if len(base_ref) < 4:
            continue
        handle = find_tennispro_product_handle(base_ref)
        if not handle:
            continue

        variants = check_shopify_variants(handle)
        if not variants:
            continue

        print(f"   Match gevonden: {base_ref} -> {handle} ({len(variants)} varianten)")

        # Koppel elke variant van tennispro.nl aan de juiste sleutel in stock.json
        for idx, v in enumerate(variants, start=1):
            is_avail = bool(v.get("available", False))
            status_obj = (
                {"status": "green", "text": "Op voorraad"}
                if is_avail
                else {"status": "red", "text": "Niet op voorraad"}
            )

            v_title = v.get("title", "") or ""
            v_sku = (v.get("sku") or "").strip()
            clean_handle = re.sub(r"[^a-z0-9]+", "_", handle.lower()).strip("_")

            # 1) Als tennispro.nl zelf een matchende SKU gebruikt (bijv. 101567-1 of 81109)
            if v_sku:
                clean_v_sku = re.sub(r"[^a-z0-9]+", "_", v_sku.lower()).strip("_")
                results[f"{clean_handle}_{clean_v_sku}"] = status_obj

            # 2) Koppel op basis van jouw JouwWeb SKU's (bijv. 101567_1 voor L1, of 101567_125)
            suffix = normalize_suffix(v_title)
            if v_title.lower() == "default title" or len(variants) == 1:
                results[f"{clean_handle}_{base_ref.lower()}"] = status_obj
            else:
                # Bijv. voor L1 -> sla zowel ..._101567_1 als ..._101567_l1 op
                m_l = re.match(r"^l([1-5])$", suffix)
                if m_l:
                    grip_num = m_l.group(1)
                    results[f"{clean_handle}_{base_ref.lower()}_{grip_num}"] = status_obj
                    results[f"{clean_handle}_{base_ref.lower()}_l{grip_num}"] = status_obj
                elif suffix:
                    results[f"{clean_handle}_{base_ref.lower()}_{suffix}"] = status_obj

        time.sleep(0.25)

    with open(STOCK_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("Klaar! stock.json is bijgewerkt.")

if __name__ == "__main__":
    main()
