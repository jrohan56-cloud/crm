"""
Web lead finder (works like the lead finders in Instantly / Apollo, but live):
  1. runs several web searches through a search provider (Serper, Tavily or Brave)
  2. skips directories (Justdial, IndiaMART...) and follows links inside "Top 10 ..." list articles
  3. visits each business's own website and pulls name, email, phone, WhatsApp, socials
  4. optional "people" mode: reads public LinkedIn profiles that appear in search results
     (name, job title, company) - LinkedIn itself is never opened or logged into
Results are added to the job as they are found so the screen can show them live.
"""
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import crawler

UA = "LocalOutreachCRM/1.0 (personal use)"

# Sites that list other businesses or are social networks / marketplaces / news.
# We never crawl these as "the business" (and their terms often forbid scraping).
SKIP_DOMAINS = [
    "justdial.", "indiamart.", "sulekha.", "tradeindia.", "exportersindia.", "yellowpages", "asklaila.", "grotal.",
    "yelp.", "facebook.", "fb.com", "instagram.", "linkedin.", "twitter.", "x.com", "youtube.", "youtu.be",
    "pinterest.", "tiktok.", "threads.net", "whatsapp.", "wikipedia.", "wikimedia.", "google.", "goo.gl", "bing.",
    "quora.", "reddit.", "medium.com", "amazon.", "flipkart.", "meesho.", "zomato.", "swiggy.", "dineout.",
    "practo.", "lybrate.", "credihealth.", "magicbricks.", "99acres.", "housing.com", "nobroker.", "makaan.",
    "squareyards.", "commonfloor.", "tripadvisor.", "booking.com", "makemytrip.", "goibibo.", "agoda.", "airbnb.",
    "urbancompany.", "urbanclap.", "houzz.", "glassdoor.", "naukri.", "indeed.", "ambitionbox.", "shine.com",
    "crunchbase.", "zaubacorp.", "tofler.", "thecompanycheck.", "falconebiz.", "economictimes.", "timesofindia.",
    "hindustantimes.", "ndtv.", "indiatimes.", "livemint.", "news18.", "thehindu.", "forbes.", "clutch.co",
    "goodfirms.", "designrush.", "sortlist.", "upwork.", "fiverr.", "threebestrated.", "mouthshut.", "wedmegood.",
    "weddingwire.", "weddingz.", "shaadisaga.", "homify.", "trustpilot.", "g2.com", "capterra.", "bbb.org",
    "mapquest.", "foursquare.", "waze.", "apple.com", "play.google", "github.", "blogspot.", "wordpress.com",
    "wix.com", "gov.in", "nic.in", ".gov", "bizapedia.", "dnb.com", "zoominfo.", "apollo.io", "rocketreach.",
    "lusha.", "signalhire.", "contactout.", "fundoodata.", "startupindia.", "yourstory.", "inc42.", "tracxn.",
    "afthemes.", "themeforest.", "envato.", "elementor.", "wordpress.org", "wpengine.", "godaddy.", "hostinger.",
    "bluehost.", "w3.org", "schema.org", "gravatar.", "cloudflare.", "jquery.", "getbootstrap.", "fontawesome.",
    "addtoany.", "sharethis.", "mailchimp.", "hubspot.", "zoho.", "shopify.", "squarespace.", "webflow.",
    "themegrill.", "themeisle.", "wpastra.", "generatepress.", "oceanwp.", "siteground.", "slideshare.", "issuu.",
    "scribd.", "wa.me", "t.me", "telegram.", "bit.ly", "linktr.ee", "maps.app", "goo.gl", "tinyurl.",
]


def _base(domain):
    """blog.cindrebay.com and cindrebay.com belong to the same site."""
    parts = domain.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])
LIST_TITLE = re.compile(r"^\s*(top|best|\d+\s+(best|top)|list of|\d+\+?\s)", re.I)
COUNTRY_GL = {"91": "in", "1": "us", "44": "gb", "971": "ae", "61": "au", "65": "sg", "64": "nz",
              "27": "za", "49": "de", "33": "fr", "966": "sa", "974": "qa", "60": "my", "63": "ph", "234": "ng"}


def _post(url, body, headers, timeout=30):
    h = {"User-Agent": UA, "Content-Type": "application/json"}
    h.update(headers)
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _get(url, headers, timeout=30):
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers)
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _err(ex):
    if isinstance(ex, urllib.error.HTTPError):
        if ex.code in (401, 403):
            return "search key not accepted - check it in Settings"
        if ex.code in (402, 429, 432, 433):
            return "free search credits used up or rate limit hit - try later or add another provider's key"
        try:
            return "search error %s: %s" % (ex.code, ex.read().decode("utf-8", "ignore")[:150])
        except Exception:
            return "search error %s" % ex.code
    return "search error: %s" % ex


class Searcher:
    """One interface over Serper (Google results), Tavily and Brave. Uses whichever keys are saved."""

    def __init__(self, keys, country_code=""):
        self.keys = {k: v for k, v in keys.items() if v}
        self.gl = COUNTRY_GL.get(re.sub(r"\D", "", country_code or ""), "")
        self.used = 0
        self.order = [p for p in ("serper", "tavily", "brave") if p in self.keys]

    def available(self):
        return bool(self.order)

    def search(self, query, page=1):
        """Returns list of {title, url, snippet}. Falls through to the next provider if one fails."""
        last = None
        for p in list(self.order):
            try:
                res = getattr(self, "_" + p)(query, page)
                self.used += 1
                return res
            except Exception as ex:
                last = _err(ex)
                if "credits" in last or "not accepted" in last:
                    self.order.remove(p)  # don't keep hitting a dead provider
        raise RuntimeError(last or "no search provider")

    def _serper(self, q, page):
        body = {"q": q, "num": 20, "page": page}
        if self.gl:
            body["gl"] = self.gl
        d = _post("https://google.serper.dev/search", body, {"X-API-KEY": self.keys["serper"]})
        return [{"title": r.get("title", ""), "url": r.get("link", ""), "snippet": r.get("snippet", "")}
                for r in d.get("organic", [])]

    def _tavily(self, q, page):
        if page > 1:
            return []
        d = _post("https://api.tavily.com/search", {"query": q, "max_results": 20, "search_depth": "basic"},
                  {"Authorization": "Bearer " + self.keys["tavily"]})
        return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", "")}
                for r in d.get("results", [])]

    def _brave(self, q, page):
        params = {"q": q, "count": 20, "offset": page - 1}
        if self.gl:
            params["country"] = self.gl
        d = _get("https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode(params),
                 {"X-Subscription-Token": self.keys["brave"]})
        return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", "")}
                for r in (d.get("web") or {}).get("results", [])]


def _domain(url):
    h = urllib.parse.urlparse(url).netloc.lower().split(":")[0]
    return h[4:] if h.startswith("www.") else h


def _skip(url):
    d = _domain(url)
    return not d or any(s in d for s in SKIP_DOMAINS) or re.search(r"\.(pdf|docx?|xlsx?)$", url, re.I)


def _clean_title(t):
    t = re.split(r"\s[|–—-]\s|\s::\s", t or "")[0]
    return re.sub(r"\s+", " ", t).strip()[:80]


def _outbound_links(page_url):
    """From a 'Top 20 ...' article, collect links to the businesses it mentions."""
    _, html = crawler._fetch(page_url, timeout=12)
    if not html:
        return []
    own = _base(_domain(page_url))
    links = []
    for href, _label in crawler.HREF_RE.findall(html):
        u = urllib.parse.urljoin(page_url, href.strip())
        if u.startswith("http") and _base(_domain(u)) != own and not _skip(u):
            root = "%s://%s" % (urllib.parse.urlparse(u).scheme, urllib.parse.urlparse(u).netloc)
            if root not in links:
                links.append(root)
    return links[:40]


def parse_linkedin(result, kw, loc):
    """'Priya Shah - Founder - Studio Nine | LinkedIn' -> name/title/company."""
    url = result["url"].split("?")[0]
    if "linkedin.com/in/" not in url:
        return None
    title = re.sub(r"\s*\|\s*LinkedIn.*$", "", result["title"] or "", flags=re.I)
    parts = [p.strip() for p in re.split(r"\s[-–—]\s", title) if p.strip()]
    if not parts or len(parts[0]) > 60:
        return None
    name = re.sub(r"[,(].*$", "", parts[0]).strip()
    job = parts[1] if len(parts) > 1 else ""
    company = parts[2] if len(parts) > 2 else ""
    if not company and " at " in job:
        job, company = job.split(" at ", 1)
    return {"name": name, "company": company.strip(), "email": "", "phone": "", "website": "",
            "profile_url": "", "linkedin": url, "address": "", "city": loc.split(",")[0].strip(),
            "category": kw, "source": "Web search (LinkedIn result)",
            "notes": ("Title: " + job.strip()) if job else "", "whatsapp": "", "instagram": "", "facebook": ""}


def run(job, keyword, location, titles, mode, max_leads, keys, country_code):
    """Fills job['results'] as leads are found. mode: companies | people | both."""
    kw, loc = keyword.strip(), location.strip()
    s = Searcher(keys, country_code)
    job.update({"phase": "Searching the web", "results": [], "notes": [], "searches": 0,
                "sites_total": 0, "sites_done": 0})
    lock = threading.Lock()
    seen_people = set()

    def note(msg):
        with lock:
            if msg not in job["notes"]:
                job["notes"].append(msg)

    def add(lead):
        with lock:
            job["results"].append(lead)

    # ---------------- people (LinkedIn profiles that appear in search results)
    if mode in ("people", "both"):
        tl = [t.strip() for t in re.split(r",|/|\bor\b", titles or "") if t.strip()] or ["founder", "owner", "director"]
        tq = " OR ".join('"%s"' % t for t in tl[:5])
        queries = ['site:linkedin.com/in (%s) "%s" "%s"' % (tq, kw, loc.split(",")[0]),
                   'site:linkedin.com/in (%s) %s %s' % (tq, kw, loc)]
        for q in queries:
            for page in (1, 2):
                if job.get("cancel"):
                    break
                try:
                    res = s.search(q, page)
                except Exception as ex:
                    note(str(ex))
                    break
                job["searches"] = s.used
                for r in res:
                    p = parse_linkedin(r, kw, loc)
                    if p and p["linkedin"] not in seen_people:
                        seen_people.add(p["linkedin"])
                        add(p)
                if not res:
                    break

    # ---------------- companies (find websites, then crawl them)
    if mode in ("companies", "both") and not job.get("cancel"):
        job["phase"] = "Searching the web"
        queries = ["%s in %s" % (kw, loc), "best %s in %s" % (kw, loc), "%s %s contact" % (kw, loc),
                   '%s %s "email"' % (kw, loc), "top %s companies %s" % (kw, loc), "%s near %s phone" % (kw, loc)]
        candidates, titles_by_root, lists = [], {}, []
        want = int(max_leads * 1.6) + 5
        for q in queries:
            if job.get("cancel") or len(candidates) >= want:
                break
            for page in (1, 2):
                try:
                    res = s.search(q, page)
                except Exception as ex:
                    note(str(ex))
                    break
                job["searches"] = s.used
                for r in res:
                    u = r["url"]
                    if not u:
                        continue
                    if LIST_TITLE.search(r["title"] or "") and not _skip(u):
                        lists.append(u)  # a "Top 10" article on a blog: follow its links instead
                        continue
                    if _skip(u):
                        continue
                    pu = urllib.parse.urlparse(u)
                    root = "%s://%s" % (pu.scheme, pu.netloc)
                    if root not in candidates:
                        candidates.append(root)
                        titles_by_root[root] = _clean_title(r["title"])
                if len(candidates) >= want or not res:
                    break
        for lu in lists[:5]:
            if job.get("cancel") or len(candidates) >= want:
                break
            job["phase"] = "Reading 'top businesses' articles"
            for root in _outbound_links(lu):
                if root not in candidates:
                    candidates.append(root)
        candidates = candidates[:want]
        job["sites_total"] = len(candidates)
        job["phase"] = "Visiting business websites"
        found = [0]

        def visit(root):
            if job.get("cancel") or found[0] >= max_leads:
                return
            try:
                r = crawler.crawl(root)
            except Exception:
                r = None
            with lock:
                job["sites_done"] += 1
            if not r or r.get("error"):
                return
            if not (r["emails"] or r["phones"] or r["whatsapp"]):
                return
            name = r.get("name") or titles_by_root.get(root) or _domain(root)
            with lock:
                if found[0] >= max_leads:
                    return
                found[0] += 1
            add({"name": "", "company": name, "email": (r["emails"] or [""])[0],
                 "phone": (r["phones"] or [""])[0], "whatsapp": (r["whatsapp"] or [""])[0],
                 "instagram": (r["instagram"] or [""])[0], "facebook": (r["facebook"] or [""])[0],
                 "linkedin": (r["linkedin"] or [""])[0], "website": root, "profile_url": "",
                 "address": "", "city": loc.split(",")[0].strip(), "category": kw, "source": "Web search",
                 "notes": ("Other emails on website: " + ", ".join(r["emails"][1:4])) if len(r["emails"]) > 1 else ""})

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(visit, candidates))

    job["searches"] = s.used
    if not job["results"] and not job["notes"]:
        note("Nothing found. Try a broader business type or a bigger city.")
    job["phase"] = "Done"
    job["finished"] = True
