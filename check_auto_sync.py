"""
Voorraadsynchronisatie tennisprogent.be (JouwWeb) <- tennispro.nl (Shopify)

Wat dit script doet:
  1. Leest alle productpagina's van tennisprogent.be via de sitemap.
  2. Zoekt per product het juiste product op tennispro.nl
     - eerst via koppelingen.json (handmatige vaste koppelingen, altijd juist)
     - anders via de zoekfunctie van tennispro.nl, met strenge naamcontrole
       (merk, model, gewicht, Lite/Team/Junior, Rough/Spin ... moeten kloppen)
  3. Schrijft stock.json met eenvoudige, exacte sleutels:
       - het JouwWeb-artikelnummer          bv. "tar_bob_si_120", "101569_2"
       - basisnummer + variantcode          bv. "101569_2" als alle gripmaten 101569 delen
       - het JouwWeb product-ID uit de URL  bv. "jw_22232498", "jw_22232498_2"
     De JouwWeb-code zoekt alleen nog exact op deze sleutels (geen gokwerk meer).
  4. Schrijft rapport.md: welke producten gekoppeld zijn, welke niet, en welke
     varianten (dikte/gripmaat) niet bestaan op tennispro.nl.

Veiligheden:
  - Lukt het ophalen van een product tijdelijk niet, dan blijft de vorige status staan.
  - Mislukt meer dan de helft, dan wordt stock.json NIET overschreven.
"""

import urllib.request
import urllib.error
import http.cookiejar
import urllib.parse
import xml.etree.ElementTree as ET
import html as html_lib
import re
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

SITE_CANDIDATES = ["https://www.tennisprogent.be", "https://tennisprogent.be"]
TENNISPRO_NL = "https://www.tennispro.nl"
STOCK_FILE = "stock.json"
KOPPEL_FILE = "koppelingen.json"
RAPPORT_FILE = "rapport.md"
CACHE_FILE = "koppel_cache.json"     # onthoudt gevonden koppelingen -> niet elk uur opnieuw zoeken
MAX_DUUR_MINUTEN = 15                # daarna stopt het script netjes; rest houdt vorige status
GELIJKTIJDIG = 5                     # aantal producten tegelijk controleren
OPNIEUW_ZOEKEN_NA_UUR = 24           # niet-gekoppelde producten maar 1x per dag opnieuw zoeken
# Hoeveel stuks er maximaal besteld kunnen worden = de echte voorraad bij tennispro.nl.
# VEILIGHEIDSMARGE: zoveel stuks minder tonen dan tennispro.nl heeft
# (bv. 1 als ook andere klanten van tennispro.nl tussen twee controles kunnen kopen).
VEILIGHEIDSMARGE = 0
# Vanaf hoeveel stuks of minder de badge "Nog X op voorraad" toont (oranje).
ORANJE_VANAF = 3
# Exacte voorraad opvragen via de winkelwagen van tennispro.nl (geen bestelling,
# de winkelwagen wordt meteen weer leeggemaakt).
VOORRAAD_OPVRAGEN = True
PROBE_AANTAL = 999
MIN_MATCH_SCORE = 0.6

# Bestaat een dikte/gripmaat wel op tennisprogent.be maar niet op tennispro.nl?
# True  = toon "Niet op voorraad" (leverancier heeft die uitvoering niet)
# False = toon geen badge voor die uitvoering
ONTBREKENDE_VARIANT_IS_ROOD = True

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
}


class FetchError(Exception):
    pass


def fetch_text(url, timeout=12, retries=1):
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FetchError(f"404 {url}")
            last = e
            if e.code == 429:       # te veel verzoeken: even wachten
                try:
                    wacht = min(int(e.headers.get("Retry-After", "5")), 10)
                except Exception:
                    wacht = 5
                time.sleep(wacht)
                continue
        except Exception as e:
            last = e
        time.sleep(1)
    raise FetchError(f"{url}: {last}")


# ---------------------------------------------------------------- hulpfuncties

def norm_key(text):
    """Zelfde normalisatie als in de JouwWeb-code: 'TAR-BOB-SI-120' -> 'tar_bob_si_120'."""
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")


GRIP_US = {"4 1/8": "1", "4 1/4": "2", "4 3/8": "3", "4 1/2": "4", "4 5/8": "5"}


def variant_code(text):
    """Haal een vergelijkbare variantcode uit een optietekst.
    '1.25mm' / '1,25 MM' / 'Grijs / 1.25mm' -> '125'
    'L2' / 'Grip 2' / '4 1/4' / '2'         -> '2'
    '42' / '42,5' / 'EU 42.5'               -> '42' / '42_5'
    Moet identiek zijn aan variantCode() in de JouwWeb-code."""
    t = (text or "").strip().lower()
    if not t or t == "default title":
        return ""
    m = re.search(r"(?<!\d)([0-2])[.,](\d{2})(?!\d)", t)
    if m:
        return m.group(1) + m.group(2)
    t_sp = re.sub(r"\s+", " ", t)
    for us, code in GRIP_US.items():
        if us in t_sp:
            return code
    m = re.search(r"\b(?:l|grip|g)\s*([0-5])\b", t)
    if m:
        return m.group(1)
    m = re.fullmatch(r"\s*([0-5])\s*", t)
    if m:
        return m.group(1)
    m = re.search(r"(?<!\d)(\d{2})(?:[.,](5))?(?!\d)", t)
    if m:
        return m.group(1) + ("_5" if m.group(2) else "")
    return norm_key(t)


SKU_SUFFIX_RE = re.compile(
    r"^(.+?)[-_]((?:\d{1,3})|(?:[0-2][.,]\d{2}(?:mm)?)|(?:l[0-5])|carton|doos|box)$",
    re.IGNORECASE,
)


def split_sku(sku):
    """'TAR-BOB-SI-120' -> ('TAR-BOB-SI', '120'); '101569-2' -> ('101569', '2');
    '540303-CARTON' -> ('540303', 'carton'); '100101974' -> ('100101974', '')."""
    m = SKU_SUFFIX_RE.match(sku)
    if not m:
        return sku, ""
    base, suf = m.group(1), m.group(2).lower()
    if re.fullmatch(r"[0-2]\d{2}", suf):
        code = suf                       # dikte zonder punt: 120 -> 120
    elif re.fullmatch(r"\d{1,3}", suf):
        code = suf                       # gripmaat / maat
    else:
        code = variant_code(suf)
    return base, code


def is_valid_sku(val):
    if not val or len(val) < 4 or len(val) > 35:
        return False
    low = val.lower()
    if low in {"staat", "none", "null", "true", "false", "meer", "ontdek", "bekijk", "bestel"}:
        return False
    if val.startswith(".") or "tolowercase" in low:
        return False
    if not re.search(r"\d", val):
        return False
    return bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", val))


# ------------------------------------------------------- naam-vergelijking

STOPWOORDEN = {
    "racket", "rackets", "tennisracket", "tennisrackets", "tennistas", "tas", "snaar", "snaren",
    "tennissnaar", "tennissnaren", "rol", "spoel", "haspel", "bobine", "snaarrol", "meter", "m",
    "gr", "g", "gram", "de", "het", "een", "van", "met", "voor", "en", "in", "op",
    "onbesnaard", "besnaard", "besnaarde", "onbesnaarde", "tennis", "nieuw", "new",
    "grijs", "zwart", "wit", "blauw", "rood", "geel", "groen", "oranje", "roze", "paars",
    "lichtblauw", "donkerblauw", "naturel", "natuurlijk", "mm",
}
ONDERSCHEIDERS = {
    "lite", "team", "junior", "rough", "spin", "pro", "s", "mp", "tour", "elite", "comfort",
    "plus", "ace", "gut", "padel", "strike", "drive", "aero", "control", "x", "l", "doos",
    "tube", "koker", "kokers", "mand", "gen9", "gen8", "gen7", "testracket", "gebruikt",
}
MERKEN = {
    "babolat", "head", "wilson", "yonex", "tennispro", "prince", "dunlop", "gamma", "bullpadel",
    "slinger", "slingerbag", "mizuno", "asics", "tecnifibre", "luxilon", "solinco", "technifibre",
    "artengo", "adidas", "nike", "k-swiss", "lacoste", "sports", "pacific", "volkl", "diadora",
}


def tokens(text):
    t = (text or "").lower()
    t = re.sub(r"(\d+)\s*(?:gr|g|gram|m|meter|mm)\b", r"\1", t)   # 270gr -> 270, 200m -> 200
    t = t.replace("jr", "junior")
    words = re.findall(r"[a-z0-9]+", t)
    return {w for w in words if w not in STOPWOORDEN}


def match_score(expected_text, candidate_text):
    E = tokens(expected_text)
    C = tokens(candidate_text)
    if not E or not C:
        return 0.0
    merk_e = E & MERKEN
    if merk_e and not (merk_e & C) and not ({"slinger", "slingerbag"} & merk_e and {"slinger", "slingerbag"} & C):
        return 0.0
    score = len(E & C) / len(E)
    for d in ONDERSCHEIDERS:
        if (d in E) != (d in C):
            score -= 0.25
    for n in (w for w in E if w.isdigit() and len(w) >= 2):
        if n not in C:
            score -= 0.25           # gewicht/lengte/jaartal uit JouwWeb ontbreekt
    for n in (w for w in C if w.isdigit() and len(w) >= 3):
        if n not in E:
            score -= 0.1
    return score


# ------------------------------------------------------- JouwWeb uitlezen

def get_jouwweb_product_urls():
    urls = set()
    todo = [f"{b}/sitemap.xml" for b in SITE_CANDIDATES]
    seen = set()
    while todo:
        sm = todo.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        try:
            root = ET.fromstring(fetch_text(sm))
        except Exception as e:
            print(f"Kon sitemap {sm} niet lezen: {e}")
            continue
        for loc in root.iter():
            if loc.tag.endswith("loc") and loc.text:
                link = loc.text.strip()
                if link.endswith(".xml"):
                    todo.append(link)
                elif "/product/" in link:
                    urls.add(link)
    # zelfde product via www en zonder www maar één keer
    per_id = {}
    for u in sorted(urls):
        m = re.search(r"/product/(\d+)", u)
        per_id.setdefault(m.group(1) if m else u, u)
    return sorted(per_id.values())


def extract_page_info(page_url):
    raw_html = fetch_text(page_url)
    no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw_html, flags=re.DOTALL | re.I)
    no_scripts = re.sub(r"<style\b[^>]*>.*?</style>", " ", no_scripts, flags=re.DOTALL | re.I)
    decoded = html_lib.unescape(no_scripts)

    title = ""
    m = re.search(r"<h1[^>]*>(.*?)</h1>", decoded, re.DOTALL | re.I)
    if m:
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip()
    m = re.search(r"<title[^>]*>(.*?)</title>", decoded, re.DOTALL | re.I)
    if m:
        doc_title = re.split(r"\s\|\s|\s-\s", re.sub(r"<[^>]+>", " ", m.group(1)))[0]
        doc_title = re.sub(r"\s+", " ", doc_title).strip()
        if len(doc_title) > len(title):
            title = doc_title

    clean_text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", decoded))

    visible = set()
    for m in re.finditer(r"Artikelnummer\s*:?\s*([A-Za-z0-9._-]{4,35})", clean_text, re.I):
        if is_valid_sku(m.group(1)):
            visible.add(m.group(1))
    for m in re.finditer(r'data-(?:sku|article-number|product-number)=["\']([A-Za-z0-9._-]{4,35})["\']', decoded, re.I):
        if is_valid_sku(m.group(1)):
            visible.add(m.group(1))

    # Variant-artikelnummers zitten vaak in de scripts van de pagina. Alleen
    # overnemen als ze hetzelfde basisnummer hebben als een zichtbaar nummer,
    # zodat artikelnummers van 'gerelateerde producten' niet meegenomen worden.
    bases = {norm_key(split_sku(s)[0]) for s in visible}
    from_scripts = set()
    for m in re.finditer(r'["\'](?:sku|articleNumber|article_number|productNumber)["\']\s*:\s*["\']([A-Za-z0-9._-]{4,35})["\']', raw_html, re.I):
        s = m.group(1)
        if is_valid_sku(s) and norm_key(split_sku(s)[0]) in bases:
            from_scripts.add(s)

    m = re.search(r"/product/(\d+)", page_url)
    jw_id = m.group(1) if m else ""
    slug = page_url.rstrip("/").split("/")[-1]
    return {"url": page_url, "id": jw_id, "slug": slug, "title": title,
            "skus": sorted(visible | from_scripts)}


# ------------------------------------------------------- tennispro.nl

def search_tennispro(query_text):
    q = (query_text or "").strip()
    if len(q) < 3:
        return []
    qq = urllib.parse.quote(q)
    try:
        data = json.loads(fetch_text(
            f"{TENNISPRO_NL}/search/suggest.json?q={qq}&resources[type]=product&resources[limit]=10"))
        prods = data.get("resources", {}).get("results", {}).get("products", [])
        if prods:
            return [{"handle": p.get("handle"), "title": p.get("title", "")} for p in prods if p.get("handle")]
    except Exception as e:
        print(f"   zoekfout suggest '{q}': {e}")
    try:
        page = fetch_text(f"{TENNISPRO_NL}/search?q={qq}&type=product")
        out, seen = [], set()
        for h in re.findall(r"/products/([a-z0-9][a-z0-9-]*)", page, re.I):
            if h not in seen:
                seen.add(h)
                out.append({"handle": h, "title": h.replace("-", " ")})
            if len(out) >= 8:
                break
        return out
    except Exception:
        return []


def build_queries(title, skus):
    qs = []
    t = re.sub(r"\([^)]*\)", " ", title or "")
    t = re.sub(r"\b(onbesnaard|besnaard|besnaarde|onbesnaarde)\b", " ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip()
    if t:
        qs.append(t)
    full = re.sub(r"[()]", " ", title or "")
    full = re.sub(r"\s+", " ", full).strip()
    if full and full not in qs:
        qs.append(full)
    t2 = re.sub(r"\b\d+\s*(gr|g|m|meter)\b", " ", t, flags=re.I)
    t2 = re.sub(r"\s+", " ", t2).strip()
    if t2 and t2 not in qs:
        qs.append(t2)
    for s in skus[:1]:
        qs.append(s)
    return qs


def find_handle(page):
    expected = page["title"] or page["slug"].replace("-", " ")
    best = (None, -9.0, "")
    seen = set()
    for q in build_queries(page["title"], page["skus"]):
        for c in search_tennispro(q):
            h = c["handle"]
            if h in seen:
                continue
            seen.add(h)
            sc = max(match_score(expected, c["title"] + " " + h.replace("-", " ")),
                     match_score(page["slug"].replace("-", " "), c["title"] + " " + h.replace("-", " ")))
            if sc > best[1]:
                best = (h, sc, c["title"])
        if best[1] >= 0.95:
            break
    if best[0] and best[1] >= MIN_MATCH_SCORE:
        return best
    return (None, best[1], best[0] or "")


def handle_from(value):
    v = (value or "").strip()
    m = re.search(r"/products/([^/?#.]+)", v)
    return m.group(1) if m else v.strip("/")


def load_koppelingen():
    if not os.path.exists(KOPPEL_FILE):
        return {}, {}, []
    with open(KOPPEL_FILE, encoding="utf-8") as f:
        data = json.load(f)
    op_nr = {norm_key(k): handle_from(v) for k, v in data.get("op_artikelnummer", {}).items()}
    op_naam = [(tokens(k.replace("-", " ")), handle_from(v)) for k, v in data.get("op_naam", {}).items()]
    negeren = [norm_key(x) for x in data.get("negeren", [])]
    return op_nr, op_naam, negeren


def koppeling_voor(page, op_nr, op_naam):
    for s in page["skus"]:
        for k in (norm_key(s), norm_key(split_sku(s)[0])):
            if k in op_nr:
                return op_nr[k]
    page_tokens = tokens(page["title"]) | tokens(page["slug"].replace("-", " "))
    best, best_len = None, 0
    for need, h in op_naam:
        if need and need <= page_tokens and len(need) > best_len:
            best, best_len = h, len(need)
    return best


def find_counts(obj, wanted_ids, out):
    """Zoek recursief in JSON naar variant-objecten met een voorraadgetal."""
    if isinstance(obj, dict):
        vid = str(obj.get("id", ""))
        if vid in wanted_ids:
            for k in ("inventory_quantity", "inventoryQuantity", "quantityAvailable", "inventory"):
                v = obj.get(k)
                if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"-?\d+", v)):
                    out.setdefault(vid, int(v))
                    break
        for v in obj.values():
            find_counts(v, wanted_ids, out)
    elif isinstance(obj, list):
        for v in obj:
            find_counts(v, wanted_ids, out)


def cart_call(opener, path, data=None):
    """Eén verzoek naar de winkelwagen-API van tennispro.nl. Geeft (statuscode, tekst)."""
    h = dict(HEADERS)
    h["Accept"] = "application/json"
    h["X-Requested-With"] = "XMLHttpRequest"
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(TENNISPRO_NL + path, data=body, headers=h,
                                 method="POST" if body is not None else "GET")
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="ignore")


def probe_quantity(variant_id, product_title=""):
    """Vraagt aan tennispro.nl hoeveel stuks van een variant in een winkelwagen passen.
    Shopify weigert meer dan de voorraad en noemt dan het maximum.
    Geeft een getal, of None als tennispro.nl geen limiet hanteert / het niet lukt."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        st, body = cart_call(opener, "/cart/add.js",
                             {"items": [{"id": int(variant_id), "quantity": PROBE_AANTAL}]})
        if st == 422:
            try:
                info = json.loads(body)
            except Exception:
                info = {}
            desc = info.get("description") or info.get("message") or ""
            if isinstance(desc, dict):
                desc = " ".join(str(v) for v in desc.values())
            desc = str(desc)
            if product_title:
                desc = desc.replace(product_title, " ")
            m = re.search(r"\d+", desc)
            if m and int(m.group()) < PROBE_AANTAL:
                return int(m.group())
            if re.search(r"uitverkocht|sold out|niet beschikbaar|not available|geen voorraad|no more|niet meer", desc, re.I):
                return 0
            return None
        if st == 200:
            st2, cart = cart_call(opener, "/cart.js")
            items = json.loads(cart).get("items", []) if st2 == 200 else []
            q = sum(int(i.get("quantity", 0)) for i in items
                    if str(i.get("variant_id") or i.get("id")) == str(variant_id))
            if 0 <= q < PROBE_AANTAL:
                return q
        return None          # geen limiet (voorraad niet bijgehouden of nalevering toegestaan)
    except Exception as e:
        print(f"      voorraad opvragen mislukt voor variant {variant_id}: {e}")
        return None
    finally:
        try:
            cart_call(opener, "/cart/clear.js", {})
        except Exception:
            pass


def get_shopify_product(handle):
    data = json.loads(fetch_text(f"{TENNISPRO_NL}/products/{handle}.js"))
    variants = data.get("variants", [])
    title = data.get("title", "")
    counts = {}
    try:
        page = fetch_text(f"{TENNISPRO_NL}/products/{handle}")
        ids = {str(v.get("id")) for v in variants}
        for block in re.findall(r"<script[^>]*type=[\"']application/(?:ld\+)?json[\"'][^>]*>(.*?)</script>", page, re.S | re.I):
            try:
                find_counts(json.loads(block), ids, counts)
            except Exception:
                pass
        for vid in ids - set(counts):
            m = re.search(rf'"id"\s*:\s*{vid}\b[^{{}}]*?"inventory_quantity"\s*:\s*(-?\d+)', page)
            if m:
                counts[vid] = int(m.group(1))
    except Exception:
        pass
    if VOORRAAD_OPVRAGEN:
        for v in variants:
            vid = str(v.get("id"))
            if v.get("available") and vid not in counts:
                q = probe_quantity(vid, title)
                if q is not None:
                    counts[vid] = q
                time.sleep(0.1)
    return title, variants, counts


def status_obj(available, count):
    """count = echt aantal bij tennispro.nl (None = onbekend / onbeperkt)."""
    if count is not None:
        count = count - VEILIGHEIDSMARGE
    if not available or (count is not None and count <= 0):
        return {"status": "red", "text": "Niet op voorraad", "count": 0}
    if count is not None:
        if count <= ORANJE_VANAF:
            return {"status": "orange", "text": f"Nog {count} op voorraad", "count": count}
        return {"status": "green", "text": "Op voorraad", "count": count}
    return {"status": "green", "text": "Op voorraad", "count": None}


def variant_label(v):
    parts = [v.get("option1"), v.get("option2"), v.get("option3")]
    parts = [p for p in parts if p and p.lower() != "default title"]
    return " / ".join(parts) or (v.get("title") or "")


# ------------------------------------------------------------------ main

def main():
    old = {}
    if os.path.exists(STOCK_FILE):
        try:
            with open(STOCK_FILE, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}

    op_nr, op_naam, negeren = load_koppelingen()
    results = {}
    rapport_ok, rapport_niet, rapport_variant, rapport_fout = [], [], [], []

    print("1. Productpagina's ophalen van tennisprogent.be ...")
    urls = get_jouwweb_product_urls()
    print(f"   {len(urls)} productpagina's gevonden.")
    if not urls:
        print("FOUT: geen producten gevonden in de sitemap; stock.json blijft ongewijzigd.")
        sys.exit(1)

    cache = {}
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    start = time.time()
    deadline = start + MAX_DUUR_MINUTEN * 60

    def verwerk(url):
        out = {"results": {}, "ok": [], "niet": [], "variant": [], "fout": [],
               "poging": False, "mislukt": False, "overgeslagen": False, "prefixes": []}
        if time.time() > deadline:
            out["overgeslagen"] = True
            return out
        try:
            page = extract_page_info(url)
        except Exception as e:
            print(f"   kon {url} niet lezen: {e}")
            out["overgeslagen"] = True
            return out
        results = out["results"]
        out["prefixes"] = [f"jw_{page['id']}"] + [norm_key(split_sku(s)[0]) for s in page["skus"]]

        keys_page = [norm_key(s) for s in page["skus"]] + ([f"jw_{page['id']}"] if page["id"] else [])
        if any(k in negeren for k in keys_page) or norm_key(page["slug"]) in negeren:
            return out

        cache_key = page["id"] or page["url"]
        vast = koppeling_voor(page, op_nr, op_naam)
        c = cache.get(cache_key) or {}
        if vast:
            handle, score = vast, 1.0
        elif c.get("handle") and c.get("titel") == page["title"]:
            handle, score = c["handle"], c.get("score", 1.0)
        elif c and not c.get("handle") and c.get("titel") == page["title"] and \
                time.time() - c.get("t", 0) < OPNIEUW_ZOEKEN_NA_UUR * 3600:
            handle, score = None, c.get("score", 0.0)
        else:
            handle, score, _ = find_handle(page)
            cache[cache_key] = {"handle": handle, "score": round(score, 2), "titel": page["title"], "t": int(time.time())}
        if not handle:
            out["niet"].append(f"| {page['title'] or page['slug']} | {', '.join(page['skus']) or '-'} | {page['url']} | beste score {score:.2f} |")
            print(f"   NIET GEKOPPELD: {page['title']} ({', '.join(page['skus'])})")
            return out

        out["poging"] = True
        try:
            sp_title, variants, counts = get_shopify_product(handle)
        except Exception as e:
            if "404" in str(e):
                cache.pop(cache_key, None)      # product verdwenen/hernoemd: volgende keer opnieuw zoeken
            out["mislukt"] = True
            out["fout"].append(f"| {page['title']} | {handle} | {e} |")
            print(f"   ophalen mislukt voor {handle}: {e} -> vorige status blijft staan")
            return out
        if not variants:
            out["fout"].append(f"| {page['title']} | {handle} | geen varianten |")
            return out
        # variantcode -> status
        per_code = {}
        for v in variants:
            code = variant_code(variant_label(v))
            st = status_obj(bool(v.get("available")), counts.get(str(v.get("id"))))
            if code and code not in per_code:
                per_code[code] = st
            elif code in per_code and st["status"] != "red" and per_code[code]["status"] == "red":
                per_code[code] = st     # zelfde dikte in andere kleur: beschikbaar wint
        any_avail = [status_obj(bool(v.get("available")), counts.get(str(v.get("id")))) for v in variants]
        totaal = next((s for s in any_avail if s["status"] != "red"), any_avail[0])
        enkel = len(variants) == 1

        def put(key, val):
            if key:
                results[key] = val

        jw = f"jw_{page['id']}" if page["id"] else ""
        put(jw, totaal)
        for code, st in per_code.items():
            if jw:
                put(f"{jw}_{code}", st)

        bases = set()
        for sku in page["skus"]:
            base, code = split_sku(sku)
            bases.add(norm_key(base))
            if enkel:
                put(norm_key(sku), totaal)
            elif code and code in per_code:
                put(norm_key(sku), per_code[code])
            elif code:
                out["variant"].append(f"| {page['title']} | {sku} | {', '.join(sorted(per_code)) or '-'} | {handle} |")
                if ONTBREKENDE_VARIANT_IS_ROOD:
                    put(norm_key(sku), {"status": "red", "text": "Niet op voorraad", "count": 0})
                    if jw:
                        put(f"{jw}_{code}", {"status": "red", "text": "Niet op voorraad", "count": 0})
            else:
                put(norm_key(sku), totaal)
        for b in bases:
            for code, st in per_code.items():
                results.setdefault(f"{b}_{code}", st)

        out["ok"].append(f"| {page['title']} | {', '.join(page['skus']) or '-'} | {handle} | {score:.2f} | "
                          + ", ".join(f"{c}={per_code[c]['count'] if per_code[c]['count'] is not None else ('?' if per_code[c]['status'] != 'red' else 0)}" for c in sorted(per_code)) + " |")
        print(f"   OK {page['title'][:45]:45} -> {handle} ({len(variants)} var, score {score:.2f})")
        return out

    pogingen, mislukt, overgeslagen = 0, 0, 0
    with ThreadPoolExecutor(max_workers=GELIJKTIJDIG) as pool:
        futures = [pool.submit(verwerk, u) for u in urls]
        for fut in as_completed(futures):
            try:
                o = fut.result()
            except Exception as e:
                print(f"   onverwachte fout: {e}")
                continue
            results.update(o["results"])
            rapport_ok += o["ok"]; rapport_niet += o["niet"]
            rapport_variant += o["variant"]; rapport_fout += o["fout"]
            pogingen += o["poging"]; mislukt += o["mislukt"]
            if o["overgeslagen"]:
                overgeslagen += 1
            if o["mislukt"] or o["overgeslagen"]:
                for k, v in old.items():
                    if k not in results and (o["overgeslagen"] and not o["prefixes"]
                                             or any(k == p or k.startswith(p + "_") for p in o["prefixes"] if p)):
                        results[k] = v

    duur = int(time.time() - start)
    print(f"   Duur: {duur // 60} min {duur % 60} s. Overgeslagen (tijdslimiet/fout): {overgeslagen}")
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1, sort_keys=True)

    if pogingen and mislukt > pogingen / 2:
        print(f"FOUT: {mislukt}/{pogingen} producten konden niet opgehaald worden; stock.json blijft ongewijzigd.")
        sys.exit(1)
    if not results:
        print("FOUT: niets gekoppeld; stock.json blijft ongewijzigd.")
        sys.exit(1)

    with open(STOCK_FILE, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(results.items())), f, ensure_ascii=False, indent=2)

    with open(RAPPORT_FILE, "w", encoding="utf-8") as f:
        f.write("# Voorraadkoppeling tennisprogent.be <-> tennispro.nl\n\n")
        f.write(f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}  \n")
        f.write(f"Gekoppeld: {len(rapport_ok)} · Niet gekoppeld: {len(rapport_niet)} · "
                f"Ontbrekende varianten: {len(rapport_variant)} · Ophaalfouten: {len(rapport_fout)}\n\n")
        f.write("## Niet gekoppeld (geen badge op de site)\n\nVoeg deze toe in koppelingen.json.\n\n"
                "| JouwWeb-product | Artikelnummer(s) | Link | |\n|---|---|---|---|\n")
        f.write("\n".join(rapport_niet) + "\n\n")
        f.write("## Uitvoering bestaat niet op tennispro.nl\n\n"
                "| JouwWeb-product | Artikelnummer | Varianten op tennispro.nl | tennispro.nl-product |\n|---|---|---|---|\n")
        f.write("\n".join(rapport_variant) + "\n\n")
        f.write("## Ophaalfouten (vorige status behouden)\n\n| Product | tennispro.nl | Fout |\n|---|---|---|\n")
        f.write("\n".join(rapport_fout) + "\n\n")
        f.write("## Gekoppeld — controleer of de rechterkolom het juiste product is\n\n"
                "| JouwWeb-product | Artikelnummer(s) | tennispro.nl-product | Score | Stuks per uitvoering (? = onbeperkt/onbekend) |\n|---|---|---|---|---|\n")
        f.write("\n".join(rapport_ok) + "\n")

    print(f"Klaar: {len(results)} sleutels in stock.json, {len(rapport_ok)} gekoppeld, "
          f"{len(rapport_niet)} niet gekoppeld. Zie rapport.md.")


if __name__ == "__main__":
    main()
