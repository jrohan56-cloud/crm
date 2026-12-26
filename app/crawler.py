"""
Website crawler: visits a business's own public website and collects contact details.
  - emails (incl. "name [at] site [dot] com" and Cloudflare-hidden emails)
  - phone numbers (tel: links)
  - WhatsApp numbers (wa.me / api.whatsapp.com links)
  - Instagram, Facebook, LinkedIn, YouTube, X/Twitter links
Polite: follows robots.txt, reads at most a few pages per site, short timeouts.
"""
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from html import unescape

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) LocalOutreachCRM/1.0"
MAX_PAGES = 6
MAX_BYTES = 1500000

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
OBFUSCATED_RE = re.compile(
    r"([A-Za-z0-9._%+-]+)\s*[\[\(\{]\s*at\s*[\]\)\}]\s*([A-Za-z0-9-]+(?:\s*[\[\(\{]\s*dot\s*[\]\)\}]\s*[A-Za-z0-9-]+)+)", re.I)
BAD_EMAIL = re.compile(
    r"\.(png|jpe?g|gif|svg|webp|css|js|ico|woff2?)$|example\.|sentry|wixpress|@2x|domain\.com|yourname|"
    r"yourdomain|email@|name@|user@|test@|noreply|no-reply|godaddy|u00|\.sentry\.", re.I)
CONTACT_WORDS = re.compile(r"contact|about|team|reach|connect|enquir|inquir|get-in-touch|support|location|branch", re.I)
SOCIAL = {
    "instagram": re.compile(r"https?://(?:www\.)?instagram\.com/(?!p/|reel/|explore/|accounts/|sharer)[A-Za-z0-9_.]+/?", re.I),
    "facebook": re.compile(r"https?://(?:www\.|m\.|web\.)?facebook\.com/(?!sharer|share\.php|plugins|dialog|tr\b|tr\?|policies|profile\.php\?id=$)[A-Za-z0-9_.\-/?=]+", re.I),
    "linkedin": re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:company|in|school)/[A-Za-z0-9_\-%.]+/?", re.I),
    "youtube": re.compile(r"https?://(?:www\.)?youtube\.com/(?:@|channel/|c/|user/)[A-Za-z0-9_\-.]+", re.I),
    "twitter": re.compile(r"https?://(?:www\.)?(?:twitter|x)\.com/(?!share|intent|home)[A-Za-z0-9_]+", re.I),
}
WHATSAPP_RE = re.compile(
    r"(?:wa\.me/|api\.whatsapp\.com/send/?\?(?:[^\"'>\s]*?&(?:amp;)?)?phone=|whatsapp://send\?(?:[^\"'>\s]*?&(?:amp;)?)?phone=|"
    r"web\.whatsapp\.com/send\?(?:[^\"'>\s]*?&(?:amp;)?)?phone=)\+?(\d{8,15})", re.I)
TEL_RE = re.compile(r'href=["\']tel:([+\d][\d\s\-().]{6,20})["\']', re.I)
HREF_RE = re.compile(r'<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', re.I | re.S)

_insecure = ssl.create_default_context()
_insecure.check_hostname = False
_insecure.verify_mode = ssl.CERT_NONE


def _fetch(url, timeout=12):
    """Returns (final_url, html) or (None, None). Retries without strict SSL for small sites with broken certificates."""
    for ctx in (None, _insecure):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*;q=0.8",
                                                       "Accept-Language": "en-IN,en;q=0.9"})
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                ctype = r.headers.get("Content-Type", "")
                if "html" not in ctype and "text" not in ctype and ctype:
                    return r.geturl(), ""
                raw = r.read(MAX_BYTES)
                charset = r.headers.get_content_charset() or "utf-8"
                return r.geturl(), raw.decode(charset, "ignore")
        except urllib.error.URLError as e:
            if ctx is None and isinstance(getattr(e, "reason", None), ssl.SSLError):
                continue
            return None, None
        except ssl.SSLError:
            if ctx is None:
                continue
            return None, None
        except Exception:
            return None, None
    return None, None


def _cf_decode(hexstr):
    """Cloudflare hides emails as data-cfemail="..."; this reverses it."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except Exception:
        return ""


def _host(url):
    h = urllib.parse.urlparse(url).netloc.lower().split(":")[0]
    return h[4:] if h.startswith("www.") else h


def _clean_social(url):
    url = unescape(url).split("?")[0].rstrip("/")
    return url


def extract(html, page_url):
    found = {"emails": [], "phones": [], "whatsapp": [], "instagram": [], "facebook": [],
             "linkedin": [], "youtube": [], "twitter": []}
    text = unescape(html)

    def add(k, v):
        if v and v not in found[k]:
            found[k].append(v)

    for m in re.findall(r'data-cfemail=["\']([0-9a-fA-F]+)["\']', html):
        add("emails", _cf_decode(m).lower())
    for m in re.findall(r'mailto:([^"\'?>\s]+)', text, re.I):
        add("emails", urllib.parse.unquote(m).strip().lower())
    for m in EMAIL_RE.findall(text):
        add("emails", m.lower())
    for user, dom in OBFUSCATED_RE.findall(text):
        dom = re.sub(r"\s*[\[\(\{]\s*dot\s*[\]\)\}]\s*", ".", dom, flags=re.I)
        add("emails", ("%s@%s" % (user, dom)).lower())
    found["emails"] = [e.strip(".") for e in found["emails"]
                       if EMAIL_RE.fullmatch(e.strip(".")) and not BAD_EMAIL.search(e)]

    for m in TEL_RE.findall(html):
        num = re.sub(r"[^\d+]", "", m)
        if len(re.sub(r"\D", "", num)) >= 8:
            add("phones", num)
    for m in WHATSAPP_RE.findall(text):
        add("whatsapp", "+" + m)
    for k, rx in SOCIAL.items():
        for m in rx.findall(text):
            add(k, _clean_social(m))
    return found


def _contact_links(html, base_url):
    host = _host(base_url)
    links = []
    for href, label in HREF_RE.findall(html):
        label = re.sub(r"<[^>]+>", " ", label)
        if not (CONTACT_WORDS.search(href) or CONTACT_WORDS.search(label)):
            continue
        url = urllib.parse.urljoin(base_url, href.strip())
        if url.startswith("http") and _host(url) == host and url not in links \
                and not re.search(r"\.(pdf|jpe?g|png|zip|docx?)$", url, re.I):
            links.append(url)
    return links


def site_name(html):
    """Business name from og:site_name, or the page title's first part."""
    m = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']{2,80})', html, re.I) \
        or re.search(r'<meta[^>]+content=["\']([^"\']{2,80})["\'][^>]+property=["\']og:site_name', html, re.I)
    if m:
        return unescape(m.group(1)).strip()
    t = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not t:
        return ""
    parts = [p.strip() for p in re.split(r"\s[|–—:-]\s", unescape(t.group(1))) if p.strip()]
    if not parts:
        return ""
    generic = re.compile(r"^(home|homepage|home page|welcome|index|official (web)?site|contact( us)?|about( us)?)$", re.I)
    parts = [p for p in parts if not generic.match(p) and len(p) > 2] or parts
    return parts[0][:80]


ROLE_BAD = re.compile(r"^(jobs?|careers?|hr|recruit\w*|placements?|admissions?|resumes?|cv|hiring|vendor|accounts?|billing|privacy|legal|webmaster|abuse|postmaster)[@._-]", re.I)
ROLE_GOOD = re.compile(r"^(contact|info|hello|hi|connect|enquir\w*|inquir\w*|sales|business|studio|office|team|projects?|design)[@._-]", re.I)


def _rank_emails(emails, site_host):
    """Best first: on the business's own domain, not a jobs/HR inbox; contact/info style next."""
    def score(e):
        dom = e.split("@")[-1]
        s = 0
        if site_host and (dom == site_host or site_host.endswith("." + dom) or dom.endswith(site_host)):
            s -= 10
        if ROLE_BAD.match(e):
            s += 15
        elif ROLE_GOOD.match(e):
            s -= 2
        return s
    return sorted(emails, key=score)


def crawl(website):
    """Visit a business website and return everything useful found on it."""
    if not website:
        return None
    url = website.strip()
    if not re.match(r"https?://", url, re.I):
        url = "https://" + url
    final, html = _fetch(url)
    if html is None and url.startswith("https://"):
        final, html = _fetch("http://" + url[8:])
    if html is None:
        return {"error": "site didn't load"}
    base = final or url
    parsed = urllib.parse.urlparse(base)
    root = "%s://%s" % (parsed.scheme, parsed.netloc)

    robots = urllib.robotparser.RobotFileParser()
    try:
        _, rtxt = _fetch(root + "/robots.txt", timeout=6)
        robots.parse((rtxt or "").splitlines())
    except Exception:
        robots.parse([])
    allowed = lambda u: robots.can_fetch("LocalOutreachCRM", u)

    pages = [base]
    total = extract(html, base)
    total["name"] = site_name(html)
    queue = _contact_links(html, base)
    for guess in ("/contact", "/contact-us", "/about", "/about-us"):
        g = root + guess
        if g not in queue:
            queue.append(g)
    seen = {base.rstrip("/")}
    for link in queue:
        if len(pages) >= MAX_PAGES:
            break
        if link.rstrip("/") in seen or not allowed(link):
            continue
        seen.add(link.rstrip("/"))
        _, h = _fetch(link, timeout=10)
        if not h:
            continue
        pages.append(link)
        for k, v in extract(h, link).items():
            if k == "name":
                continue
            for x in v:
                if x not in total[k]:
                    total[k].append(x)

    site_host = _host(base)
    total["emails"] = _rank_emails(total["emails"], site_host)
    total["pages_checked"] = len(pages)
    return total
