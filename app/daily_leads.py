"""Daily autopilot: find small businesses that could use a lead-generation service, and add them
to the CRM as "New" leads. ONLY leads with an email address are saved.

Targets: interior designers, outdoor living contractors, short-term rental (Airbnb) owners and
managers, real estate agents, and HVAC & roofing contractors in Singapore, the USA and the UK.

Each run:
  1. works through the next few searches in a rotating list (segment x city), so every day is new ground
  2. skips chains and big brands (same name/website showing up many times, or a known national brand)
  3. visits each remaining business's website (CRM's own crawler, respects robots.txt)
  4. saves the lead ONLY if an email was found on it, plus phone and social links
It never emails or messages anyone. Runs on its own (no browser, no Claude, no approvals).

  python3 daily_leads.py            # normal daily run
  python3 daily_leads.py --dry-run  # do everything except save to the CRM
"""
import json, os, random, re, sys, traceback, urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder
sys.path.insert(0, HERE)
import crm, crawler, sources, verifier  # noqa: E402  (crm import does not start the server)

TARGET_NEW_PER_RUN = 40      # stop once this many new leads WITH email are saved
MAX_SEARCHES_PER_RUN = 16    # but never run more searches than this in one day
MAX_PER_SEARCH = 8           # spread leads across segments and cities
CRAWL_THREADS = 6
ONLY_SOURCE = ""             # set with --source; empty = best available source
STATE = os.path.join(DATA, "daily_leads_state.json")
LOG = os.path.join(DATA, "daily_leads.log")

SEGMENTS = {
    "Interior Design": ["interior designer", "interior design studio", "interior decorator",
                        "interior design firm", "residential interior designer"],
    "Outdoor Living": ["outdoor living contractor", "landscaping contractor", "landscape design build",
                       "hardscaping contractor", "deck builder", "patio contractor", "pergola contractor",
                       "outdoor kitchen contractor", "screened porch builder", "sunroom contractor",
                       "garden designer", "pool builder", "pool construction company"],
    "Airbnb / Short-term Rental": ["vacation rental management", "short term rental management",
                                   "holiday let management", "Airbnb host"],
    "Real Estate": ["real estate agent", "real estate agency", "estate agent"],
    "HVAC & Roofing": ["HVAC contractor", "air conditioning contractor", "heating and cooling company",
                       "roofing contractor", "roofer", "roof repair company"],
    # Only the industries you serve (edit INDUSTRIES / the search list below). Spas, clinics, gyms, salons and other local businesses were
    # removed on 2026-11-29 at his request: don't add them back.
}
CITIES = {
    "Singapore": ["Singapore"],
    "USA": ["New York, USA", "Los Angeles, USA", "Miami, USA", "Austin, USA", "Chicago, USA", "Dallas, USA",
            "Houston, USA", "San Diego, USA", "Atlanta, USA", "Seattle, USA", "Phoenix, USA", "Nashville, USA",
            "Denver, USA", "Orlando, USA", "Charlotte, USA", "Tampa, USA",
            # added 2026-12-02: weight the search toward the US (best fit, and emails land in their morning)
            "Boston, USA", "Scottsdale, USA", "Las Vegas, USA", "Raleigh, USA", "Salt Lake City, USA",
            "San Jose, USA", "Sacramento, USA", "Philadelphia, USA", "Park City, USA", "Naples, USA"],
    "UK": ["London, UK", "Manchester, UK", "Birmingham, UK", "Bristol, UK", "Leeds, UK", "Edinburgh, UK",
           "Glasgow, UK", "Liverpool, UK", "Brighton, UK", "Cardiff, UK"],
}
# Singapore bans home stays under 3 months: target co-living / serviced-apartment operators instead
SG_OVERRIDE = {"Airbnb / Short-term Rental": ["co-living", "serviced apartments"],
               "Real Estate": ["property agent", "real estate agency"],
               "Outdoor Living": ["landscape contractor", "landscape design", "decking contractor"]}
# "estate agent" is UK wording, "realtor"/"real estate agent" US
UK_ONLY, US_ONLY = {"estate agent", "holiday let management"}, {"vacation rental management", "real estate agent"}

BIG_BRANDS = re.compile(
    r"starbucks|mcdonald|subway|costa coffee|pret a manger|greggs|dunkin|tim hortons|caffe nero|"
    r"anytime fitness|planet fitness|puregym|the gym group|24 hour fitness|equinox|la fitness|gold'?s gym|"
    r"great clips|supercuts|toni ?& ?guy|regis|sport clips|aspen dental|bupa|mydentist|"
    r"keller williams|re/?max|coldwell banker|century 21|sotheby|compass|foxtons|savills|knight frank|"
    r"purplebricks|propnex|era realty|huttons|vacasa|evolve|awning|airbnb inc|marriott|hilton|hyatt|"
    r"home depot|lowe'?s|b&q|ikea|homebase|walmart|target|tesco|sainsbury|"
    r"\bhunters\b|connells|your move|reeds rains|winkworth|chestertons|hamptons|dexters|haart|"
    r"martin ?& ?co|belvoir|leaders|douglas elliman|berkshire hathaway|exp realty|redfin|zillow", re.I)
FREE_MAIL = ("gmail.", "yahoo.", "hotmail.", "outlook.", "aol.", "icloud.", "live.", "btinternet.",
             "me.com", "msn.", "protonmail.", "googlemail.")
BAD_PREFIX = re.compile(r"^(dataprotection|data\.protection|privacy|gdpr|dpo|legal|compliance|noreply|no-reply|"
                        r"donotreply|careers?|jobs?|recruit\w*|hr|webmaster|postmaster|abuse|press|media)@", re.I)
# words that don't prove relevance on their own; the other words of a search must appear in the result
GENERIC = {"studio", "clinic", "contractor", "agency", "agent", "company", "management", "designer",
           "design", "builder", "firm", "host", "shop", "salon", "term", "short", "rental", "let"}
SYNONYMS = {"gym": ["gym", "fitness", "crossfit"], "dental": ["dent", "orthodon", "smile"],
            "estate": ["estate", "realt", "propert", "homes", "lettings", "realty"],
            "real": ["estate", "realt", "propert", "homes", "realty"], "realtor": ["realt", "estate", "propert", "homes"],
            "hair": ["hair", "barber", "salon"], "beauty": ["beauty", "nail", "lash", "brow", "spa", "aesthetic"],
            "cafe": ["cafe", "café", "coffee", "espresso"], "landscaping": ["landscap", "garden", "lawn", "tree"],
            "landscape": ["landscap", "garden"], "garden": ["garden", "landscap"], "deck": ["deck"],
            "patio": ["patio", "paving", "deck", "outdoor"], "pergola": ["pergola", "awning", "canopy", "outdoor"],
            "outdoor": ["outdoor", "patio", "landscap", "garden", "deck", "backyard", "yard", "exterior", "living"], "kitchen": ["kitchen", "outdoor"],
            "vacation": ["vacation", "rental", "stay", "host", "bnb", "holiday"], "airbnb": ["airbnb", "bnb", "host", "stay"],
            "holiday": ["holiday", "let", "stay", "cottage"], "interior": ["interior", "design", "decor", "home"],
            "property": ["propert", "estate", "realt", "homes"], "co-living": ["living", "coliv", "residen"],
            "serviced": ["serviced", "apartment", "residen", "suites"], "decking": ["deck"],
            "yoga": ["yoga", "pilates"], "physiotherapy": ["physio", "rehab", "sports"],
            "barbershop": ["barber", "hair"], "chiropractor": ["chiro", "spine", "back"],
            "med": ["med", "aesthetic", "skin", "laser", "clinic"], "spa": ["spa", "aesthetic", "skin", "laser"],
            "personal": ["personal", "fitness", "pt", "train"], "trainer": ["train", "fitness", "coach"],
            "plumber": ["plumb", "heating"], "electrician": ["electr"], "hvac": ["hvac", "heating", "cooling", "air", "furnace"],
            "roofing": ["roof"], "roofer": ["roof"], "roof": ["roof"], "repair": [],
            "air": ["air", "hvac", "cool", "aircon", "heat", "climate"], "conditioning": [],
            "heating": ["heat", "hvac", "air", "furnace", "boiler"], "cooling": [], "and": [], "cleaning": ["clean", "maid", "janitor"], "service": [],
            "pest": ["pest", "termite", "exterminat"], "control": [], "accountant": ["account", "cpa", "tax", "bookkeep"],
            "law": ["law", "legal", "solicitor", "attorney"], "wedding": ["wedding", "bride", "photo"],
            "photographer": ["photo"], "veterinary": ["vet", "animal", "pet"],
            "living": [], "build": [], "residential": [], "hardscaping": ["hardscap", "paving", "patio", "stone", "landscap"],
            "screened": ["screen", "porch", "patio", "deck"], "porch": ["porch", "patio", "deck", "screen"],
            "sunroom": ["sunroom", "patio", "conservator", "glass", "enclosure"], "decorator": ["decor", "interior", "design"],
            "swimming": ["pool"], "pool": ["pool"], "construction": []}
# never save these even if a search returns them (food, drink and retail are not service businesses)
NOT_SERVICE = re.compile(r"restaurant|cafe|café|coffee|bakery|bar\b|pub\b|food|fast_food|deli|pizza|sushi|"
                         r"grill|kitchen|bistro|clothes|clothing|fashion|boutique|shoe|jewel|supermarket|"
                         r"convenience|grocery|liquor|wine|plumb|barber|swim ?school|swim lesson|swim club|aquatic|academy|heater", re.I)  # no plumbers/barbers (user's choice)

# never save places that aren't businesses buying services (list lives in crm.py so the email autopilot uses it too)
NOT_TARGET = crm.NOT_TARGET


def relevant(r, kw):
    hay = " ".join([r.get("company", ""), r.get("category", ""), domain(r.get("website", ""))]).lower()
    if re.search(r"\.(gov|edu|mil)(\.[a-z]{2})?$|\.gov\.|\.ac\.uk$", domain(r.get("website", ""))):
        return False  # government / schools / universities are not clients
    if NOT_TARGET.search(r.get("company", "")) or NOT_TARGET.search(r.get("category", "")):
        return False
    if NOT_SERVICE.search(r.get("category", "")) or (
            NOT_SERVICE.search(r.get("company", "")) and "kitchen" not in kw.lower()):
        return False
    words = [w for w in re.split(r"[\s/]+", kw.lower()) if w and w not in GENERIC]
    return all(any(s in hay for s in SYNONYMS.get(w, [w[:5]])) or not SYNONYMS.get(w, [w[:5]])
               for w in words) if words else True


def good_email(email, site):
    """Accept an email only if it's on the business's own domain or a common free provider."""
    email = email.lower().strip().replace("@www.", "@")
    if BAD_PREFIX.search(email) or not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}", email):
        return None
    edom, sdom = email.split("@")[1], domain(site)
    root = lambda d: ".".join(d.split(".")[-3:] if re.search(r"\.(co|com|org|net)\.[a-z]{2}$", d) else d.split(".")[-2:])
    if edom.startswith(FREE_MAIL) or root(edom) == root(sdom) or root(edom).split(".")[0] in sdom:
        return email
    return None


def all_searches():
    combos = []
    for country, cities in CITIES.items():
        for city in cities:
            for seg, kws in SEGMENTS.items():
                if country == "Singapore":
                    kws = SG_OVERRIDE.get(seg, kws)
                for kw in kws:
                    if (kw in UK_ONLY and country != "UK") or (kw in US_ONLY and country != "USA"):
                        continue
                    combos.append((seg, country, city, kw))
    random.Random(42).shuffle(combos)  # fixed order, mixed so each day spans segments and countries
    return combos


def log(msg):
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M"), msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def search(kw, city, keys):
    """Use the best map source with a key in CRM Settings: Google, then TomTom, then free OpenStreetMap."""
    place = sources.geocode(city)
    if ONLY_SOURCE == "osm":
        return sources.osm_search(kw, place, limit=150), "OpenStreetMap"
    for key_name, label, fn in (
            ("google_places_key", "Google Maps", lambda k: sources.google_search(kw, place, k, city)),
            ("tomtom_api_key", "TomTom", lambda k: sources.tomtom_search(kw, place, k)),
            ("here_api_key", "HERE", lambda k: sources.here_search(kw, place, k))):
        if ONLY_SOURCE and ONLY_SOURCE != label.split()[0].lower():
            continue
        if ONLY_SOURCE and not keys.get(key_name):
            raise RuntimeError("no %s key in CRM Settings" % label)
        if ONLY_SOURCE:  # a forced source must not quietly fall back to another one
            return fn(keys[key_name]), label
        if keys.get(key_name):
            try:
                res = fn(keys[key_name])
                if res:
                    return res, label
            except Exception as ex:
                log("   %s search failed (%s), trying next source" % (label, ex))
    return sources.osm_search(kw, place, limit=150), "OpenStreetMap"


def domain(url):
    return re.sub(r"^www\.", "", urllib.parse.urlparse(url if "//" in url else "https://" + url).netloc.lower())


def small_independents(results):
    """Keep businesses with a website that look small/independent (likely buyers of lead gen)."""
    with_site = [r for r in results if r.get("website") and r.get("company")]
    names = Counter(re.sub(r"\W+", "", r["company"].lower()) for r in with_site)
    doms = Counter(domain(r["website"]) for r in with_site)
    keep = []
    for r in with_site:
        d = domain(r["website"])
        if BIG_BRANDS.search(r["company"]) or BIG_BRANDS.search(d):
            continue
        if names[re.sub(r"\W+", "", r["company"].lower())] > 1 or doms[d] > 1:
            continue  # several branches in one city = a chain
        if any(x in d for x in ("facebook.com", "instagram.com", "linktr.ee", "yelp.", "google.", "booksy.",
                                "fresha.", "vagaro.", "squareup.", "opentable.", "zillow.", "rightmove.")):
            continue  # no real website of their own: can't find an email on it
        keep.append(r)
    return keep


def crawl(r):
    try:
        return r, crawler.crawl(r["website"])
    except Exception:
        return r, None


def main(dry=False):
    crm.init_db()
    keys = crm.settings()
    combos = all_searches()
    state = json.load(open(STATE)) if os.path.exists(STATE) else {"next": 0, "runs": 0}
    pos = state["next"] % len(combos)
    log("Run %d starting at search #%d of %d%s" % (state["runs"] + 1, pos, len(combos), " (dry run)" if dry else ""))
    saved, checked, searches, no_email, dups, bounced = 0, 0, 0, 0, 0, 0
    with ThreadPoolExecutor(CRAWL_THREADS) as pool:
        while saved < TARGET_NEW_PER_RUN and searches < MAX_SEARCHES_PER_RUN:
            seg, country, city, kw = combos[pos]
            pos, searches = (pos + 1) % len(combos), searches + 1
            try:
                results, src = search(kw, city, keys)
            except Exception as ex:
                log("   %s in %s: search failed (%s)" % (kw, city, ex))
                continue
            cands = [r for r in small_independents(results) if relevant(r, kw) and not crm.find_duplicate(r)]
            n_new = 0
            for r, info in pool.map(crawl, cands[:MAX_PER_SEARCH * 4]):
                if n_new >= MAX_PER_SEARCH or saved >= TARGET_NEW_PER_RUN:
                    break
                checked += 1
                emails = [e for e in (good_email(x, r["website"]) for x in ((info or {}).get("emails") or [])) if e]
                if not emails:
                    no_email += 1
                    continue
                # free mailbox check: use the first email that won't bounce
                check = None
                for e in emails[:3]:
                    check = verifier.verify(e)
                    if check["status"] != "invalid":
                        break
                if not check or check["status"] == "invalid":
                    bounced += 1
                    continue
                email = check["email"]
                r = dict(r, email=email)
                if crm.find_duplicate(r):
                    dups += 1
                    continue
                social = {k: (info.get(k) or [""])[0] for k in ("instagram", "facebook", "linkedin", "whatsapp")}
                if not r.get("phone") and info.get("phones"):
                    r["phone"] = info["phones"][0]
                signals = []
                if email.split("@")[1].startswith(FREE_MAIL):
                    signals.append("uses a free email address")
                if not (social["instagram"] or social["facebook"] or social["linkedin"]):
                    signals.append("no social media found on website")
                notes = ["Found by daily autopilot: '%s' in %s on %s (%s)"
                         % (kw, city, datetime.now().strftime("%Y-%m-%d"), src)]
                if signals:
                    notes.append("Lead-gen need signals: " + "; ".join(signals))
                if len(emails) > 1:
                    notes.append("Other emails on website: " + ", ".join(emails[1:4]))
                tags = [seg, country, "auto-daily"] + (["weak-online-presence"] if signals else [])
                city_txt = r.get("city") or city.split(",")[0]
                lead = dict(r, **{k: v for k, v in social.items() if v},
                            status="New", category=seg, tags=", ".join(tags),
                            source="Daily autopilot (%s)" % src, notes="\n".join(notes),
                            city=city_txt if country in city_txt else "%s, %s" % (city_txt, country))
                lid = None if dry else crm.add_lead(lead)
                if lid:
                    crm.q("UPDATE leads SET email_status=?, email_check=?, email_checked_at=? WHERE id=?",
                          (check["status"], check["reason"], crm.now(), lid), commit=True)
                if dry or lid:
                    n_new += 1
                    saved += 1
                else:
                    dups += 1
            log("   %-30s %-12s %3d found, %3d small w/ site, %2d saved with email  [%s]"
                % (kw[:30], city.split(",")[0], len(results), len(cands), n_new, src))
    if not dry:
        json.dump({"next": pos, "runs": state["runs"] + 1,
                   "last_run": datetime.now().isoformat(timespec="seconds")}, open(STATE, "w"))
    log("Done: %d searches, %d websites checked, %d new leads saved (all with email), "
        "%d had no email, %d emails would bounce, %d duplicates" % (searches, checked, saved, no_email, bounced, dups))


if __name__ == "__main__":
    try:
        if "--segments" in sys.argv:  # e.g. --segments "Interior Design,Outdoor Living" for a focused run
            want = [x.strip().lower() for x in sys.argv[sys.argv.index("--segments") + 1].split(",")]
            SEGMENTS = {k: v for k, v in SEGMENTS.items() if k.lower() in want}
            SG_OVERRIDE = {k: v for k, v in SG_OVERRIDE.items() if k in SEGMENTS}
        if "--source" in sys.argv:  # google | tomtom | here | osm: use only this source for this run
            ONLY_SOURCE = sys.argv[sys.argv.index("--source") + 1].lower()
        if "--target" in sys.argv:  # e.g. --target 80 for a bigger one-off run
            n = int(sys.argv[sys.argv.index("--target") + 1])
            TARGET_NEW_PER_RUN, MAX_SEARCHES_PER_RUN = n, max(MAX_SEARCHES_PER_RUN, n // 2)
        main(dry="--dry-run" in sys.argv)
        if "--dry-run" not in sys.argv and "--no-email" not in sys.argv:
            # Email autopilot (only if turned on in CRM Settings; never twice a day; respects the daily limit)
            crm.autopilot_run(report=log, topup=crm.autopilot_settings()["autopilot_last"] == crm.today())
    except Exception:
        log("CRASH:\n" + traceback.format_exc())
        sys.exit(1)
