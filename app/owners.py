"""Finds the owner's name on a lead's own website (free). Strict on purpose: a wrong name is worse than 'Hi there'."""
import json
import re
import urllib.parse
from html import unescape

import crawler

FIRST = set("""aaron abby abigail adam adrian aidan alan albert alejandro alex alexa alexander alexandra alexis alice alicia alison allan allen allison alyssa amanda amber amelia amy ana andrea andrew andy angel angela angie anita ann anna anne annette annie anthony antonio april ariel arthur ashley audrey austin barbara barry beatrice becky ben benjamin bernard beth bethany betty beverly bill billy blake bob bobby bonnie brad bradley brandon brenda brendan brent brett brian brianna bridget brittany brooke bruce bryan bryce caitlin caleb cameron candice carl carla carlos carmen carol carolina caroline carolyn carrie casey catherine cathy chad charlene charles charlie charlotte chelsea cheryl chloe chris christian christina christine christopher cindy claire clare clark claudia clayton cody colin colleen connor constance corey courtney craig cristina crystal curtis cynthia daisy dale damian dan dana daniel daniela danielle danny darren dave david dawn dean deanna debbie deborah debra denise dennis derek derrick diana diane diego dominic don donald donna doris dorothy doug douglas drew duncan dustin dylan ed eddie edgar eduardo edward edwin eileen elaine eleanor elena eli elizabeth ella ellen elliot elliott emily emma eric erica erik erika erin ethan eugene eva evan evelyn faith fiona frances francesca francis francisco frank fred frederick gabriel gabriela gail gareth gary gavin gemma gene george georgia gerald gerard gina glen glenn gloria gordon grace graham grant greg gregory guy hailey hannah harold harriet harry hayden hazel heather hector heidi helen henry holly howard hugh hugo ian imogen irene iris isaac isabel isabella ivan jack jackie jackson jacob jacqueline jade jake james jamie jan jane janet janice jared jasmine jason javier jay jean jeanette jeff jeffrey jen jenna jennifer jenny jeremy jerry jesse jessica jill jim jimmy jo joan joanna joanne jodie joe joel john johnny jon jonathan jordan jorge jose joseph josh joshua joy joyce juan judith judy julia julian juliana julie juliet justin karen karl karla kate katherine kathleen kathryn kathy katie kay kayla keith kelly kelsey ken kendra kenneth kenny kerry kevin kim kimberly kirk kirsten kirsty kristen kristi kristin kristina kristy kurt kyle lance larry laura lauren laurie lawrence leah lee leigh leo leon leonard leslie liam lillian lily linda lindsay lindsey lisa liz logan lori lorraine louis louise lucas lucy luis luke lydia lynn madison malcolm manuel marc marcus margaret maria marie marilyn mario marion mark marsha martha martin marvin mary mason matt matthew maureen max megan melanie melinda melissa meredith michael michele michelle miguel mike miranda mitchell molly monica morgan nadia nancy naomi natalie natasha nathan neil nicholas nick nicola nicole nigel nina noah noel nora norman olivia omar oliver oscar owen pablo paige pam pamela patricia patrick patty paul paula pedro peggy penny pete peter phil philip phillip phoebe phyllis polly priya rachel rafael ralph ramon randy raymond rebecca regina renee ricardo richard rick ricky rita rob robert roberta roberto robin robyn rodney roger ron ronald rosa rose rosemary rosie ross roy ruben russell ruth ryan sabrina sally sam samantha samuel sandra sandy sara sarah scott sean sebastian sergio seth shannon sharon shaun shawn sheila shelby shelley sheri sherry shirley sidney simon sofia sonia sophia sophie spencer stacey stacy stanley stella stephanie stephen steve steven stewart stuart sue summer susan suzanne sydney sylvia tamara tammy tanya tara taylor ted teresa terri terry theresa thomas tiffany tim timothy tina toby todd tom tommy toni tony tracey tracy travis trevor tricia trevor tyler valerie vanessa vera veronica vicki vicky victor victoria vincent virginia vivian walter wanda warren wayne wendy wesley whitney will william yvonne zach zachary zoe""".split())
TITLE = r"(?:co-?\s?owner|owner(?:\s*(?:/|&|and)\s*\w+)?|co-?\s?founder|founder(?:\s*(?:/|&|and)\s*[\w ]{2,20})?|founding partner|managing director|principal(?: designer)?|president|ceo|chief executive(?: officer)?|proprietor)"
NAME = r"([A-Z][a-z]{1,14}(?:\s[A-Z]\.?)?\s(?:[A-Z]'|Mc|Mac|De|Van )?[A-Z][a-z]{1,17})"
SEP = r"\s*(?:[|,:–—-]|\bis (?:the|our)\b|\bthe\b|\bour\b|\band\b)?\s*(?:\|\s*){0,2}"
AFTER = re.compile(NAME + SEP + r"(?i:" + TITLE + r")\b")
BEFORE = re.compile(r"\b(?i:" + TITLE + r")" + SEP + NAME)
NOTLAST = re.compile(r"^(Design|Designs|Interiors?|Homes?|Group|Team|Roofing|Heating|Landscap\w*|Realty|Street|Road|Avenue|Our|The|"
                     r"Read|View|Meet|About|Contact|Company|Services?|Owner|Founder|Principal|President|Director|Lead|Senior|And|Is|Was|"
                     r"Has|With|From|Construction|Properties|Property|Estates?|Air|Cooling|Studio|Park|County|City|Beach|Review|Google)$")
PAGES = re.compile(r"about|team|our-story|meet|founder|owner|who-we-are|people|staff", re.I)


def _text(html):
    html = re.sub(r"<(script|style|noscript|svg)\b.*?</\1>", " ", html or "", flags=re.S | re.I)
    t = unescape(re.sub(r"<[^>]+>", " | ", html)).replace("\xa0", " ")
    t = re.sub(r"(\s*\|\s*)+", " | ", t)
    return re.sub(r"[ \t\r\n]+", " ", t)


def _ok(name):
    p = name.split()
    return len(p) >= 2 and p[0].lower() in FIRST and not NOTLAST.match(p[-1])


def _ld(html):
    for raw in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html or "", re.S | re.I):
        try:
            todo = [json.loads(raw.strip())]
        except Exception:
            continue
        while todo:
            x = todo.pop()
            if isinstance(x, list):
                todo += x
            elif isinstance(x, dict):
                f = x.get("founder") or x.get("founders")
                for y in (f if isinstance(f, list) else [f]):
                    n = y.get("name") if isinstance(y, dict) else y
                    if isinstance(n, str) and _ok(n.strip()):
                        return n.strip()
                todo += [v for v in x.values() if isinstance(v, (dict, list))]
    return ""


def find(lead):
    local = (lead.get("email") or "").split("@")[0].lower()
    if local in FIRST:
        return {"name": local.title(), "why": "their email address", "url": ""}
    m = re.match(r"^([a-z]+)[._]([a-z]{2,})$", local)
    if m and m.group(1) in FIRST:
        return {"name": (m.group(1) + " " + m.group(2)).title(), "why": "their email address", "url": ""}
    site = lead.get("website") or ""
    if not site:
        return None
    url, html = crawler._fetch(site if site.startswith("http") else "https://" + site)
    if not html:
        return None
    pages, host = [(url, html)], crawler._host(url)
    links = []
    for href in re.findall(r'href=["\']([^"\'#]+)', html, re.I):
        u = urllib.parse.urljoin(url, unescape(href).strip())
        if crawler._host(u) == host and PAGES.search(urllib.parse.urlparse(u).path) and u not in links \
                and len(urllib.parse.urlparse(u).path) < 45 and not re.search(r"/(news|blogs?|articles?|posts?|press|stories|property|listings?)/|\d{4}", u, re.I) \
                and not re.search(r"\.(pdf|jpe?g|png|webp|css|js|svg)(\?|$)", u, re.I):
            links.append(u)
    for u in sorted(links, key=len)[:3]:
        a, b = crawler._fetch(u)
        if b:
            pages.append((a, b))
    votes = {}
    for u, h in pages:
        n = _ld(h)
        if n:
            votes.setdefault(n, [0, u])[0] += 3
        t = _text(h)
        for rx in (AFTER, BEFORE):
            for x in rx.finditer(t):
                n = x.group(1)
                around = t[max(0, x.start() - 90):x.end() + 60].lower()
                if _ok(n) and not re.search(r"review|testimonial|client|customer|homeowner|home owner|property owner|business owner", around):
                    votes.setdefault(n, [0, u])[0] += 1
    if not votes:
        return None
    best = sorted(votes.items(), key=lambda v: -v[1][0])
    if len(best) > 1 and best[0][1][0] == best[1][1][0]:
        return None  # two people equally likely: don't guess
    return {"name": best[0][0], "why": "named as owner on their website", "url": best[0][1][1]}
