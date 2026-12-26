#!/usr/bin/env python3
"""Prospector: finds FRESH leads in your industries around the clock, on the server.

Every few minutes it:
  1. takes the next search (industry x city) and gets businesses from the map sources (TomTom, then OpenStreetMap)
     - optional: if a Tavily key is saved in Settings, it also finds owners / marketing managers on LinkedIn
       through web search (LinkedIn itself is never opened or logged into from the server)
  2. checks the business is still alive: the website loads, isn't parked or for sale, and shows a 2024+ year
     (old map listings were full of retired owners and closed firms)
  3. crawls the website (unlimited): emails, phones, WhatsApp, Instagram, Facebook, LinkedIn links, owner's name
  4. checks the email won't bounce, then saves the lead with everything found
  5. people with a personal LinkedIn profile go to the LinkedIn connect queue (sent at max 25 a day, by hand)

It never emails or messages anyone itself. Switch: More -> Automations -> "Find new leads 24/7" (prospector_on).
"""
import json, os, re, sys, time, random, traceback, urllib.parse
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder
sys.path.insert(0, HERE)
import crm, crawler, owners, verifier, daily_leads as dl, webfinder  # noqa: E402

STATE = os.path.join(DATA, "prospector_state.json")
LOG = os.path.join(DATA, "prospector.log")
PAUSE_BETWEEN_SEARCHES = 240   # seconds: about 360 map searches a day, well inside TomTom's free 2,500
PER_SEARCH = 12                # websites crawled per search
THIS_YEAR = datetime.now().year
FRESH_FROM = THIS_YEAR - 2     # a site showing 2024 or later counts as alive
PARKED = re.compile(r"domain (is )?for sale|buy this domain|parked (free|domain)|this domain (may be|is) for sale|"
                    r"sedoparking|hugedomains|dan\.com|domain has expired|account (has been )?suspended|"
                    r"site not found|website (is )?coming soon|under construction|no longer (in business|trading|operating)|"
                    r"permanently closed|we have closed|has retired|have retired", re.I)
YEAR = re.compile(r"(?:©|&copy;|&#169;|copyright)\s*(?:\d{4}\s*(?:-|–|&ndash;)\s*)?(20[0-3]\d)", re.I)
DATED = re.compile(r"\b(20[2-3]\d)-(0[1-9]|1[0-2])-[0-3]\d|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2},? (20[2-3]\d)", re.I)
ROLE = re.compile(r"owner|founder|co-founder|ceo|president|principal|director|partner|proprietor|"
                  r"marketing|growth|brand|business development|sales manager|managing", re.I)
# the website must say it does the work (map data mixes in shops, showrooms and suppliers)
SEG_WORDS = {
    "Interior Design": r"interior design|interior designer|interior architect|interiors studio|space planning|home staging|design services|full[- ]service design",
    "Outdoor Living": r"landscap|hardscap|patio|decking|deck build|pergola|outdoor living|outdoor kitchen|pool build|pool construction|screened porch|sunroom|garden design|retaining wall|pavers",
    "Airbnb / Short-term Rental": r"vacation rental|short[- ]term rental|holiday let|airbnb|property management|serviced apartment|co-?living|guest(s)? stay",
    "Real Estate": r"real estate|realtor|estate agent|homes for sale|property agent|listings|buy(ing)? a home|sell(ing)? your home|lettings",
    "HVAC & Roofing": r"hvac|air condition|heating|cooling|furnace|heat pump|roof",
}
SHOP = re.compile(r"add to cart|add to bag|shopping cart|/cart\b|shop now|free shipping|checkout", re.I)
SERVICE = re.compile(r"consultation|our services|free (quote|estimate)|get a quote|request a quote|book a call|our process|portfolio|projects", re.I)
LI_PEOPLE_TITLES = '(owner OR founder OR "marketing manager" OR "marketing director" OR principal OR president)'


def log(msg):
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M"), msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def setting(k, d=""):
    r = crm.q("SELECT value FROM settings WHERE key=?", (k,), one=True)
    return r["value"] if r and r["value"] not in (None, "") else d


def put(k, v):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)), commit=True)


def freshness(website, seg=""):
    """('alive'|'old'|'dead'|'parked'|'not in industry'|'shop', newest year seen). Reads the home page once."""
    url = website if re.match(r"https?://", website, re.I) else "https://" + website
    final, html = crawler._fetch(url, timeout=12)
    if html is None and url.startswith("https://"):
        final, html = crawler._fetch("http://" + url[8:], timeout=12)
    if html is None:
        return "dead", 0
    if len(re.sub(r"<[^>]+>|\s+", "", html)) < 300 or PARKED.search(html[:80000]):
        return "parked", 0
    years = [int(y) for y in YEAR.findall(html)]
    for m in DATED.finditer(html):
        years.append(int(m.group(1) or m.group(3)))
    years = [y for y in years if y <= THIS_YEAR]
    newest = max(years) if years else 0
    if newest and newest < FRESH_FROM:
        return "old", newest
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    if seg in SEG_WORDS and not re.search(SEG_WORDS[seg], text, re.I):
        return "not in industry", newest
    if SHOP.search(text) and not SERVICE.search(text):
        return "shop", newest
    return "alive", newest


def person_li(links):
    for u in links or []:
        if "linkedin.com/in/" in u:
            return u.split("?")[0].rstrip("/")
    return ""


def company_li(links):
    for u in links or []:
        if "linkedin.com/company/" in u:
            return u.split("?")[0].rstrip("/")
    return ""


def enrich(r, seg, country, city, kw, via):
    """Freshness gate + full website crawl. Returns a lead dict to save, or (None, reason)."""
    state, year = freshness(r["website"], seg)
    if state != "alive":
        return None, state
    info = crawler.crawl(r["website"]) or {}
    if info.get("error"):
        return None, "dead"
    emails = [e for e in (dl.good_email(x, r["website"]) for x in info.get("emails") or []) if e]
    check = None
    for e in emails[:3]:
        check = verifier.verify(e)
        if check["status"] != "invalid":
            break
    email = check["email"] if check and check["status"] != "invalid" else ""
    lead = dict(r)
    lead["email"] = email or r.get("email", "")
    if not lead.get("phone") and info.get("phones"):
        lead["phone"] = info["phones"][0]
    for k in ("instagram", "facebook", "whatsapp"):
        if not lead.get(k) and info.get(k):
            lead[k] = info[k][0]
    li_person = lead.get("linkedin") if "/in/" in (lead.get("linkedin") or "") else person_li(info.get("linkedin"))
    li_company = company_li(info.get("linkedin"))
    lead["linkedin"] = li_person or li_company
    if not lead.get("name"):
        try:
            o = owners.find(lead)
        except Exception:
            o = None
        if o:
            lead["name"] = o["name"]
    if not (lead["email"] or li_person or lead.get("phone")):
        return None, "no contact"
    notes = [lead.get("notes") or "",
             "Found by Prospector: '%s' in %s on %s (%s)" % (kw, city.split(",")[0], crm.today(), via),
             "Website alive%s" % (", newest year shown %d" % year if year else "")]
    if len(emails) > 1:
        notes.append("Other emails on website: " + ", ".join(emails[1:4]))
    if li_company and li_person:
        notes.append("Company LinkedIn: " + li_company)
    if info.get("youtube"):
        notes.append("YouTube: " + info["youtube"][0])
    tags = [seg, country, "prospector", "site-alive"] + (["li-connect"] if li_person else [])
    city_txt = lead.get("city") or city.split(",")[0]
    lead.update(status="New", category=seg, tags=", ".join(tags), source="Prospector (%s)" % via,
                notes="\n".join(n for n in notes if n),
                city=city_txt if country in city_txt else "%s, %s" % (city_txt, country))
    lead["_check"] = check if email else None
    return lead, "saved"


def save(lead):
    check = lead.pop("_check", None)
    if crm.find_duplicate(lead):
        return None
    lid = crm.add_lead(lead)
    if lid:
        if check:
            crm.q("UPDATE leads SET email_status=?, email_check=?, email_checked_at=? WHERE id=?",
                  (check["status"], check["reason"], crm.now(), lid), commit=True)
        crm.log(lid, "system", "Lead found", lead["source"])
    return lid


def map_round(state, pool):
    combos = dl.all_searches()
    pos = state.get("next", len(combos) // 2) % len(combos)  # starts half-way: the daily finder covers the start
    seg, country, city, kw = combos[pos]
    state["next"] = (pos + 1) % len(combos)
    try:
        results, src = dl.search(kw, city, crm.settings())
    except Exception as ex:
        log("   %s in %s: search failed (%s)" % (kw, city, ex))
        return
    cands = [r for r in dl.small_independents(results) if dl.relevant(r, kw) and not crm.find_duplicate(r)]
    random.shuffle(cands)
    tally = {}
    for lead, why in pool.map(lambda r: safe_enrich(r, seg, country, city, kw, src), cands[:PER_SEARCH]):
        if lead and save(lead):
            why = "saved"
        elif lead:
            why = "duplicate"
        tally[why] = tally.get(why, 0) + 1
    state["crawled"] = state.get("crawled", 0) + sum(tally.values())
    state["saved"] = state.get("saved", 0) + tally.get("saved", 0)
    log("   %-28s %-12s %3d found, %2d checked: %s  [%s]" % (kw[:28], city.split(",")[0], len(results),
        sum(tally.values()), ", ".join("%d %s" % (v, k) for k, v in sorted(tally.items())) or "nothing new", src))


def safe_enrich(r, *a):
    try:
        return enrich(r, *a)
    except Exception as ex:
        return None, "error"


def people_round(state, pool):
    """Owners / marketing people on LinkedIn, found through Tavily web search (free 1,000 searches a month)."""
    keys = crm.settings()
    if not keys.get("tavily_api_key"):
        return
    day = crm.today()
    if state.get("li_day") != day:
        state["li_day"], state["li_used"] = day, 0
    if state["li_used"] >= int(setting("prospector_web_daily", "30")):
        return
    combos = dl.all_searches()
    pos = state.get("li_next", 0) % len(combos)
    seg, country, city, kw = combos[pos]
    state["li_next"] = pos + 1
    s = webfinder.Searcher({"tavily": keys["tavily_api_key"]})
    try:
        res = s.search('site:linkedin.com/in %s "%s" %s' % (LI_PEOPLE_TITLES, kw, city.split(",")[0]))
        state["li_used"] += 1
    except Exception as ex:
        log("   LinkedIn search failed: %s" % ex)
        return
    found = 0
    for x in res:
        p = webfinder.parse_linkedin(x, seg, city)
        if not p or not p["company"] or not ROLE.search(p.get("notes", "")):
            continue
        if " at " in p["company"]:  # "Co-Founder and Director at The Corner Shop" -> "The Corner Shop"
            p["company"] = p["company"].rsplit(" at ", 1)[1].strip()
        p["company"] = re.sub(r"\s*\|.*$|,\s*%s.*$|\s*\(.*$|[™®]" % re.escape(city.split(",")[0]), "", p["company"]).strip(" .)-")
        if not p["company"] or GENERIC_CO.search(p["company"]) or len(p["company"]) > 60 \
                or p["company"].strip().lower() in ("linkedin", p["name"].strip().lower()) \
                or re.search(r"marketing|digital|agency|media|seo\b|advertis|leads?\b|software|consult", p["company"], re.I):
            continue  # "Self-employed", "Real Estate Professional", half a sentence: not a company
        if not re.search(SEG_WORDS.get(seg, "."), "%s %s %s" % (p["company"], p.get("notes", ""), x.get("snippet", "")), re.I):
            continue  # their job isn't in this industry (search engines mix in software, parts makers...)
        if crm.q("SELECT id FROM leads WHERE linkedin LIKE ?", ("%" + p["linkedin"].split("/in/")[1][:40] + "%",), one=True):
            continue
        # find the company's own website (one more search), then crawl it like any other lead
        if state["li_used"] >= int(setting("prospector_web_daily", "30")):
            break
        site = guess_sites(p["company"], city)  # free first
        hits = []
        if not site:
            try:
                hits = s.search('"%s" %s %s' % (p["company"], kw, city.split(",")[0]))
                state["li_used"] += 1
            except Exception:
                pass
        key = [w for w in re.findall(r"[a-z0-9]+", p["company"].lower()) if w not in STOPWORDS and len(w) > 2][:2]
        for h in hits if not site and key else []:
            u = h["url"]
            if webfinder._skip(u) or re.search(r"linkedin\.|tavily\.|facebook\.|instagram\.|yelp\.|bbb\.org|angi\.|houzz\.|zillow\.", u):
                continue
            _, html = crawler._fetch(u, timeout=10)
            if html and names_company(html, p["company"]):  # the page must name their company
                site = u
                break
        if site:
            root = urllib.parse.urlparse(site)
            p["website"] = "%s://%s" % (root.scheme, root.netloc)
            lead, why = safe_enrich(p, seg, country, city, kw, "LinkedIn + website")
        else:
            lead, why = None, "no website"
        if not lead:  # keep the person anyway: LinkedIn shows they hold this job now, so they're current
            p.update(status="New", category=seg, tags=", ".join([seg, country, "prospector", "li-connect"]),
                     source="Prospector (LinkedIn)", city="%s, %s" % (city.split(",")[0], country),
                     notes=p["notes"] + "\nFound by Prospector on LinkedIn search, %s. Website: %s" % (crm.today(), why))
            p.pop("_check", None)
            lead = p
        if save(lead):
            found += 1
    log("   LinkedIn people: %-22s %-12s %d new" % (kw[:22], city.split(",")[0], found))


GENERIC_CO = re.compile(r"^(self[- ]?employed|freelanc\w*|independent|retired|real estate (professional|agent|broker)|realtor|"
                        r"residential|commercial|various|n/?a|confidential|stealth|entrepreneur|consultant|owner)\b", re.I)
STOPWORDS = {"llc", "inc", "ltd", "co", "company", "corp", "the", "and", "of", "group", "services", "service", "limited"}


def names_company(html, company):
    """True if the page contains the whole company name (spaces and punctuation ignored)."""
    words = [w for w in re.findall(r"[a-z0-9]+", company.lower().replace("&", " and ")) if w not in STOPWORDS]
    want = "".join(words).replace("and", "")
    if len(want) < 5:
        return False
    page = re.sub(r"[^a-z0-9]", "", re.sub(r"&amp;", "and", html.lower()).replace("&", "and")).replace("and", "")
    return want in page


def guess_sites(company, city=""):
    """Free website finder for a company name: try the usual domain shapes, keep one whose page names the company."""
    words = [w for w in re.findall(r"[a-z0-9]+", company.lower().replace("&", " and ")) if w not in STOPWORDS]
    if not words:
        return ""
    stems = list(dict.fromkeys(["".join(words), "-".join(words), "".join(words[:2]), "".join(words) + "llc"]))
    tlds = [".co.uk", ".com", ".uk"] if re.search(r"\bUK\b|England|Scotland|Wales", city) else [".com", ".net", ".co", ".us"]
    key = [w for w in words if len(w) > 2][:2] or words[:1]
    for stem in stems:
        for tld in tlds:
            final, html = crawler._fetch("https://" + stem + tld, timeout=8)
            if html and names_company(html, company) and not PARKED.search(html[:80000]):
                u = urllib.parse.urlparse(final or "https://" + stem + tld)
                return "%s://%s" % (u.scheme, u.netloc)
    return ""


def linkedin_round(pool):
    """People added from LinkedIn (no website yet): find their company site and crawl it for every contact detail."""
    rows = crm.q("SELECT * FROM leads WHERE tags LIKE '%li-enrich%' AND tags NOT LIKE '%li-enriched%' "
                 "AND COALESCE(website,'')='' LIMIT 10")
    for r in rows:
        r = dict(r)
        site = guess_sites(r["company"], r["city"])
        found = []
        if site:
            info = crawler.crawl(site) or {}
            emails = [e for e in (dl.good_email(x, site) for x in info.get("emails") or []) if e]
            email = ""
            for e in emails[:3]:
                c = verifier.verify(e)
                if c["status"] != "invalid":
                    email = c["email"]
                    crm.q("UPDATE leads SET email_status=?, email_check=?, email_checked_at=? WHERE id=?",
                          (c["status"], c["reason"], crm.now(), r["id"]), commit=True)
                    break
            upd = {"website": site}
            if email and not r["email"]:
                upd["email"] = email; found.append("email")
            for k, col in (("phones", "phone"), ("instagram", "instagram"), ("facebook", "facebook"), ("whatsapp", "whatsapp")):
                if info.get(k) and not r[col]:
                    upd[col] = info[k][0]; found.append(col)
            crm.q("UPDATE leads SET %s WHERE id=?" % ",".join(k + "=?" for k in upd), list(upd.values()) + [r["id"]], commit=True)
        tags = r["tags"] + ", li-enriched"
        note = "Website %s%s" % (site or "not found", (": found " + ", ".join(found)) if found else "")
        crm.q("UPDATE leads SET tags=?, notes=? WHERE id=?", (tags, (r["notes"] + "\n" if r["notes"] else "") + note, r["id"]), commit=True)
        crm.log(r["id"], "system", "Contact details searched", note)
        log("   LinkedIn lead %s (%s): %s" % (r["name"], r["company"], note))


def main():
    crm.init_db()
    log("Prospector started")
    with ThreadPoolExecutor(6) as pool:
        while True:
            if setting("prospector_on", "1") != "1":
                time.sleep(300)
                continue
            state = json.load(open(STATE)) if os.path.exists(STATE) else {}
            try:
                map_round(state, pool)
                linkedin_round(pool)
                people_round(state, pool)
            except Exception:
                log("ERROR:\n" + traceback.format_exc())
            state["last"] = datetime.now().isoformat(timespec="seconds")
            json.dump(state, open(STATE, "w"))
            time.sleep(PAUSE_BETWEEN_SEARCHES)


def status():
    s = json.load(open(STATE)) if os.path.exists(STATE) else {}
    n = crm.q("SELECT COUNT(*) n FROM leads WHERE source LIKE 'Prospector%'", one=True)["n"]
    today = crm.q("SELECT COUNT(*) n FROM leads WHERE source LIKE 'Prospector%' AND created_at LIKE ?",
                  (crm.today() + "%",), one=True)["n"]
    li = crm.q("SELECT COUNT(*) n FROM leads WHERE source LIKE 'Prospector%' AND linkedin LIKE '%/in/%'", one=True)["n"]
    return {"on": setting("prospector_on", "1") == "1", "total": n, "today": today, "with_linkedin": li,
            "websites_checked": s.get("crawled", 0), "last": s.get("last", ""),
            "web_search": bool(crm.settings().get("tavily_api_key"))}


if __name__ == "__main__":
    if "--once" in sys.argv:
        crm.init_db()
        st = {}
        with ThreadPoolExecutor(6) as p:
            map_round(st, p)
            linkedin_round(p)
            people_round(st, p)
        print(st)
    elif "--linkedin" in sys.argv:
        crm.init_db()
        linkedin_round(None)
    elif "--status" in sys.argv:
        print(json.dumps(status(), indent=1))
    else:
        main()
