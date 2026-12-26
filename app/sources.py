"""
Lead sources for "Find leads".
  - OpenStreetMap (free, no key)        - map data via Overpass, with Nominatim as backup
  - Google Places  (free monthly quota, needs a key)
  - HERE           (free tier, needs a key)
  - TomTom         (free tier, needs a key)
All chosen sources are searched at the same time and duplicates are merged.
"""
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "LocalOutreachCRM/1.0 (personal use)"

OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# Everyday business words -> OpenStreetMap categories
OSM_TYPES = [
    (r"gym|fitness|crossfit", ['leisure=fitness_centre', 'leisure=sports_centre']),
    (r"yoga|pilates|zumba", ['sport=yoga', 'leisure=fitness_centre']),
    (r"dentist|dental", ['amenity=dentist', 'healthcare=dentist']),
    (r"doctor|clinic|physician", ['amenity=clinic', 'amenity=doctors', 'healthcare=clinic', 'healthcare=doctor']),
    (r"hospital", ['amenity=hospital']),
    (r"physio", ['healthcare=physiotherapist']),
    (r"pharmac|chemist|medical store", ['amenity=pharmacy', 'shop=chemist']),
    (r"vet|pet", ['amenity=veterinary', 'shop=pet']),
    (r"restaurant|dhaba", ['amenity=restaurant']),
    (r"cafe|coffee", ['amenity=cafe']),
    (r"bakery|cake", ['shop=bakery', 'shop=pastry']),
    (r"hotel|resort|lodge", ['tourism=hotel', 'tourism=guest_house', 'tourism=resort']),
    (r"salon|hair|barber", ['shop=hairdresser', 'shop=beauty']),
    (r"beauty|parlour|parlor|makeup|nail", ['shop=beauty', 'shop=cosmetics']),
    (r"spa|massage", ['leisure=spa', 'shop=massage', 'amenity=spa']),
    (r"real estate|property|realtor|estate agent|broker", ['office=estate_agent']),
    (r"lawyer|advocate|legal|law firm", ['office=lawyer']),
    (r"accountant|\bca\b|chartered|tax", ['office=accountant', 'office=tax_advisor']),
    (r"architect", ['office=architect']),
    (r"interior", ['shop=interior_decoration', 'office=interior_design', 'craft=interior_work']),
    (r"insurance", ['office=insurance']),
    (r"travel|tour", ['shop=travel_agency', 'office=travel_agent']),
    (r"software|\bit\b|tech|digital|agency|marketing", ['office=it', 'office=company', 'office=advertising_agency']),
    (r"cowork", ['amenity=coworking_space', 'office=coworking']),
    (r"school", ['amenity=school']),
    (r"coaching|tuition|tutor|institute|academy|classes", ['amenity=prep_school', 'amenity=training', 'office=educational_institution']),
    (r"college|university", ['amenity=college', 'amenity=university']),
    (r"kindergarten|preschool|play school|daycare", ['amenity=kindergarten', 'amenity=childcare']),
    (r"car dealer|showroom|car sale", ['shop=car']),
    (r"car repair|garage|mechanic|service centre", ['shop=car_repair']),
    (r"bike|motorcycle|scooter", ['shop=motorcycle', 'shop=bicycle']),
    (r"cloth|boutique|fashion|apparel|garment", ['shop=clothes', 'shop=boutique', 'shop=fashion']),
    (r"jewel", ['shop=jewelry']),
    (r"furniture", ['shop=furniture']),
    (r"electronic|mobile|phone shop", ['shop=electronics', 'shop=mobile_phone']),
    (r"optic|eyewear|spectacle", ['shop=optician']),
    (r"supermarket|grocery|kirana", ['shop=supermarket', 'shop=convenience', 'shop=grocery']),
    (r"hardware", ['shop=hardware', 'shop=doityourself']),
    (r"florist|flower", ['shop=florist']),
    (r"photograph|studio", ['shop=photo', 'craft=photographer']),
    (r"printing|print shop", ['shop=copyshop', 'craft=printer']),
    (r"event|wedding|banquet", ['amenity=events_venue', 'office=event_management']),
    (r"bar|pub|brewery", ['amenity=bar', 'amenity=pub']),
    (r"bank", ['amenity=bank']),
]
BUSINESS_KEYS = ["amenity", "shop", "office", "craft", "leisure", "healthcare", "tourism"]
NOT_BUSINESSES = {"police", "post_office", "townhall", "courthouse", "fire_station", "place_of_worship",
                  "bus_station", "parking", "toilets", "bench", "waste_basket", "atm", "fuel"}


def http(url, data=None, headers=None, timeout=30):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def geocode(city):
    geo = http("https://nominatim.openstreetmap.org/search?"
               + urllib.parse.urlencode({"q": city, "format": "json", "limit": 1}), timeout=20)
    if not geo:
        raise ValueError("Couldn't find '%s'. Try adding the country, e.g. 'Pune, India'." % city)
    g = geo[0]
    s, n, w, e = [float(x) for x in g["boundingbox"]]
    lat, lon = float(g["lat"]), float(g["lon"])
    # radius = half the diagonal of the city, between 3 km and 40 km
    dy = (n - s) * 111000
    dx = (e - w) * 111000 * math.cos(math.radians(lat))
    radius = int(max(3000, min(40000, math.hypot(dx, dy) / 2)))
    return {"lat": lat, "lon": lon, "bbox": (s, w, n, e), "radius": radius, "name": city.split(",")[0].strip()}


def lead(company, source, phone="", email="", website="", address="", city="", category="", profile_url="",
         whatsapp="", instagram="", facebook="", linkedin=""):
    return {"whatsapp": (whatsapp or "").strip(), "instagram": (instagram or "").strip(),
            "facebook": (facebook or "").strip(), "linkedin": (linkedin or "").strip(),"name": "", "company": (company or "").strip(), "email": (email or "").strip(),
            "phone": (phone or "").strip(), "website": (website or "").strip(),
            "profile_url": (profile_url or "").strip(), "address": (address or "").strip(),
            "city": (city or "").strip(), "category": (category or "").replace("_", " ").strip(),
            "source": source}


# ------------------------------------------------------------------ OpenStreetMap
def _word_regex(kw):
    """Match a whole word: 'gym' finds 'Gold's Gym' but not 'Gymkhana'."""
    kw = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", kw.lower())).strip()
    return "(^|[^a-z])%s([^a-z]|$)" % kw


def osm_search(kw, place, limit=200):
    s, w, n, e = place["bbox"]
    bbox = "%f,%f,%f,%f" % (s, w, n, e)
    parts, known = [], False
    for pattern, tags in OSM_TYPES:
        if re.search(pattern, kw.lower()):
            known = True
            for t in tags:
                k, v = t.split("=")
                parts.append('nwr["%s"="%s"]["name"](%s);' % (k, v, bbox))
    if not known:
        # unknown word: match business names and categories (slower, so only when needed)
        rx = _word_regex(kw)
        for k in ("amenity", "shop", "office"):
            parts.append('nwr["%s"]["name"~"%s",i](%s);' % (k, rx, bbox))
        # unknown word: also match on the category itself (e.g. "bakery" -> shop=bakery)
        tag_kw = re.sub(r"\s+", "_", kw.strip().lower())
        for k in BUSINESS_KEYS:
            parts.append('nwr["%s"~"%s",i]["name"](%s);' % (k, tag_kw, bbox))
    query = "[out:json][timeout:25];(\n%s\n);out tags center %d;" % ("\n".join(parts), limit)
    data, err = None, None
    for server in OVERPASS_SERVERS:
        try:
            data = http(server, data=urllib.parse.urlencode({"data": query}).encode(), timeout=35)
            break
        except Exception as ex:
            err = ex
    if data is None:
        raise RuntimeError("map servers busy (%s)" % err)
    out = []
    for el in data.get("elements", []):
        t = el.get("tags", {})
        cat_key = next((k for k in BUSINESS_KEYS if k in t), "")
        cat = t.get(cat_key, "")
        if not t.get("name") or cat in NOT_BUSINESSES:
            continue
        addr = ", ".join(x for x in [t.get("addr:housenumber", ""), t.get("addr:street", ""),
                                     t.get("addr:suburb", "")] if x)
        out.append(lead(
            t["name"], "OpenStreetMap",
            phone=t.get("phone") or t.get("contact:phone") or t.get("contact:mobile") or t.get("contact:whatsapp", ""),
            email=t.get("email") or t.get("contact:email", ""),
            website=t.get("website") or t.get("contact:website", ""),
            whatsapp=t.get("contact:whatsapp", ""), instagram=t.get("contact:instagram", ""),
            facebook=t.get("contact:facebook", ""), linkedin=t.get("contact:linkedin", ""),
            address=addr, city=t.get("addr:city") or place["name"], category=cat))
    return out


def nominatim_search(kw, place):
    """Backup OpenStreetMap search (used when the map servers are busy). Max ~50 results."""
    s, w, n, e = place["bbox"]
    data = http("https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({
        "q": kw, "format": "jsonv2", "limit": 50, "extratags": 1, "addressdetails": 1,
        "viewbox": "%f,%f,%f,%f" % (w, n, e, s), "bounded": 1}), timeout=25)
    out = []
    for r in data:
        if r.get("category") not in BUSINESS_KEYS or r.get("type") in NOT_BUSINESSES or not r.get("name"):
            continue
        t, a = r.get("extratags") or {}, r.get("address") or {}
        out.append(lead(
            r["name"], "OpenStreetMap",
            phone=t.get("phone") or t.get("contact:phone", ""), email=t.get("email") or t.get("contact:email", ""),
            website=t.get("website") or t.get("contact:website", ""),
            address=", ".join(x for x in [a.get("house_number", ""), a.get("road", ""), a.get("suburb", "")] if x),
            city=a.get("city") or a.get("town") or place["name"], category=r.get("type", "")))
    return out


# ------------------------------------------------------------------ Google Places (New)
def google_search(kw, place, key, city_text):
    out, token = [], None
    for _ in range(3):  # up to 60 results
        body = {"textQuery": "%s in %s" % (kw, city_text), "pageSize": 20,
                "locationBias": {"circle": {"center": {"latitude": place["lat"], "longitude": place["lon"]},
                                            "radius": float(min(place["radius"], 50000))}}}
        if token:
            body["pageToken"] = token
        try:
            data = http("https://places.googleapis.com/v1/places:searchText", data=json.dumps(body).encode(),
                        headers={"Content-Type": "application/json", "X-Goog-Api-Key": key,
                                 "X-Goog-FieldMask": "places.displayName,places.formattedAddress,"
                                 "places.internationalPhoneNumber,places.nationalPhoneNumber,places.websiteUri,"
                                 "places.googleMapsUri,places.primaryTypeDisplayName,places.businessStatus,"
                                 "nextPageToken"})
        except urllib.error.HTTPError as ex:
            raise RuntimeError(_api_error(ex))
        for p in data.get("places", []):
            if p.get("businessStatus") == "CLOSED_PERMANENTLY":
                continue
            out.append(lead(
                (p.get("displayName") or {}).get("text", ""), "Google Maps",
                phone=p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber", ""),
                website=p.get("websiteUri", ""), address=p.get("formattedAddress", ""), city=place["name"],
                category=(p.get("primaryTypeDisplayName") or {}).get("text", ""),
                profile_url=p.get("googleMapsUri", "")))
        token = data.get("nextPageToken")
        if not token:
            break
    return out


# ------------------------------------------------------------------ HERE
def here_search(kw, place, key):
    try:
        data = http("https://discover.search.hereapi.com/v1/discover?" + urllib.parse.urlencode({
            "q": kw, "in": "circle:%f,%f;r=%d" % (place["lat"], place["lon"], place["radius"]),
            "limit": 100, "apiKey": key}))
    except urllib.error.HTTPError as ex:
        raise RuntimeError(_api_error(ex))
    out = []
    for it in data.get("items", []):
        if it.get("resultType") != "place":
            continue
        c = (it.get("contacts") or [{}])[0]
        first = lambda k: ((c.get(k) or [{}])[0]).get("value", "")
        a = it.get("address") or {}
        out.append(lead(
            it.get("title", ""), "HERE", phone=first("mobile") or first("phone"), email=first("email"),
            website=first("www"), address=a.get("label", ""), city=a.get("city") or place["name"],
            category=((it.get("categories") or [{}])[0]).get("name", "")))
    return out


# ------------------------------------------------------------------ TomTom
def tomtom_search(kw, place, key):
    out = []
    for ofs in (0, 100):
        try:
            data = http("https://api.tomtom.com/search/2/poiSearch/%s.json?" % urllib.parse.quote(kw)
                        + urllib.parse.urlencode({"key": key, "lat": place["lat"], "lon": place["lon"],
                                                  "radius": place["radius"], "limit": 100, "ofs": ofs}))
        except urllib.error.HTTPError as ex:
            raise RuntimeError(_api_error(ex))
        res = data.get("results", [])
        for r in res:
            p, a = r.get("poi") or {}, r.get("address") or {}
            out.append(lead(p.get("name", ""), "TomTom", phone=p.get("phone", ""), website=p.get("url", ""),
                            address=a.get("freeformAddress", ""), city=a.get("municipality") or place["name"],
                            category=(p.get("categories") or [""])[0]))
        if len(res) < 100:
            break
    return out


def _api_error(ex):
    try:
        body = ex.read().decode("utf-8", "ignore")
    except Exception:
        body = ""
    msg = ""
    try:
        j = json.loads(body)
        e = j.get("error")
        msg = (e.get("message") if isinstance(e, dict) else "") or j.get("error_description") \
            or j.get("errorText") or j.get("detailedError", {}).get("message", "") or (e if isinstance(e, str) else "")
    except Exception:
        msg = body[:120]
    if ex.code in (401, 403) or "API key" in msg or "apiKey" in msg:
        return "key not accepted. Check the key in Settings (%s)" % msg
    if ex.code == 429:
        return "free limit reached for now, try again later"
    return "error %s: %s" % (ex.code, msg)


# ------------------------------------------------------------------ run everything
def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def merge(results):
    """Combine the same business found by several sources; keep every bit of contact info."""
    merged, by_name, by_phone = [], {}, {}
    for r in results:
        if not r["company"]:
            continue
        nk = _norm(r["company"])
        pk = re.sub(r"\D", "", r["phone"])[-9:] if len(re.sub(r"\D", "", r["phone"])) >= 8 else ""
        hit = by_name.get(nk) or (by_phone.get(pk) if pk else None)
        if hit is None:
            hit = dict(r)
            merged.append(hit)
        else:
            for k, v in r.items():
                if k == "source":
                    if v not in hit["source"]:
                        hit["source"] += " + " + v
                elif v and not hit.get(k):
                    hit[k] = v
        by_name[nk] = hit
        if pk:
            by_phone[pk] = hit
    merged.sort(key=lambda x: -(bool(x["phone"]) + bool(x["email"]) + bool(x["website"])))
    return merged


def search(keyword, city, sources, keys):
    """sources: list like ["osm","google","here","tomtom"]. Returns (results, notes)."""
    if not keyword.strip() or not city.strip():
        raise ValueError("Type a business type and a city.")
    place = geocode(city)
    kw = keyword.strip()
    jobs = {}
    if "osm" in sources:
        jobs["OpenStreetMap"] = lambda: osm_search(kw, place)
    if "google" in sources and keys.get("google"):
        jobs["Google Maps"] = lambda: google_search(kw, place, keys["google"], city)
    if "here" in sources and keys.get("here"):
        jobs["HERE"] = lambda: here_search(kw, place, keys["here"])
    if "tomtom" in sources and keys.get("tomtom"):
        jobs["TomTom"] = lambda: tomtom_search(kw, place, keys["tomtom"])
    if not jobs:
        raise ValueError("Pick at least one source. Sources that need a key must have it saved in Settings.")

    results, notes, lock = [], [], threading.Lock()

    def run(name, fn):
        t0 = time.time()
        try:
            r = fn()
            if name == "OpenStreetMap" and not r:
                r = nominatim_search(kw, place)
            msg = "%s: %d found" % (name, len(r))
        except Exception as ex:
            r = []
            if name == "OpenStreetMap":
                try:
                    r = nominatim_search(kw, place)
                    msg = "OpenStreetMap: map servers busy, used backup search (%d found)" % len(r)
                except Exception as ex2:
                    msg = "OpenStreetMap: failed (%s)" % ex2
            else:
                msg = "%s: %s" % (name, ex)
        with lock:
            results.extend(r)
            notes.append("%s · %.0fs" % (msg, time.time() - t0))

    threads = [threading.Thread(target=run, args=(n, f)) for n, f in jobs.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(90)
    return merge(results), notes
