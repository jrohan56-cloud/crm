#!/usr/bin/env python3
"""Forms and landing pages (More → Forms & pages), served to the public at https://<server>:8443/f/<link>.

A page = headline, text, bullet points, optional picture, and a form. Each answer becomes a lead (or updates the one with
the same email or phone), you get a phone alert, and workflows can start on it ("A form is filled in").
Spam guards: hidden trap field, a signed time stamp (bots that post in under 3 s are dropped), 8 posts an hour per visitor.
The CRM itself stays private: only /f/... pages and their posts are public.
"""
import hashlib
import os
import hmac
import html
import json
import re
import secrets
import time
import urllib.parse
from datetime import datetime

import crm

PUBLIC = (os.environ.get("CRM_PUBLIC_URL") or "http://localhost:8766").rstrip("/")   # your public address (see INSTALL.md)
BASIC = [("name", "Your name", "text"), ("email", "Email", "email"), ("phone", "Phone / WhatsApp", "tel"), ("company", "Company", "text"),
         ("city", "City", "text"), ("message", "What do you need help with?", "textarea")]
_hits = {}


def init():
    crm.q("""CREATE TABLE IF NOT EXISTS forms (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, name TEXT, on_ INTEGER DEFAULT 1,
             headline TEXT DEFAULT '', body TEXT DEFAULT '', bullets TEXT DEFAULT '', image TEXT DEFAULT '', fields TEXT DEFAULT '[]',
             questions TEXT DEFAULT '[]', button TEXT DEFAULT 'Send', thanks TEXT DEFAULT '', after TEXT DEFAULT 'thanks',
             category TEXT DEFAULT '', tags TEXT DEFAULT '', views INTEGER DEFAULT 0, created TEXT, updated TEXT)""", commit=True)
    crm.q("""CREATE TABLE IF NOT EXISTS form_subs (id INTEGER PRIMARY KEY AUTOINCREMENT, form_id INTEGER, at TEXT, data TEXT,
             lead_id INTEGER, who TEXT DEFAULT '')""", commit=True)


def secret():
    s = crm.settings().get("forms_secret")
    if not s:
        s = secrets.token_hex(16)
        crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('forms_secret',?)", (s,), commit=True)
    return s


def link(slug):
    return "%s/f/%s" % (PUBLIC, slug)


# ------------------------------------------------------------------ building them (from the CRM)
def clean(f):
    name = (f.get("name") or "").strip()[:80]
    if not name:
        raise ValueError("Give the form a name (only you see it).")
    fields = []
    for k, label, kind in BASIC:
        x = next((y for y in f.get("fields") or [] if y.get("key") == k), None)
        if x and x.get("on"):
            fields.append({"key": k, "label": (x.get("label") or label).strip()[:80], "kind": kind, "req": bool(x.get("req"))})
    if not any(x["key"] in ("email", "phone") for x in fields):
        raise ValueError("Ask for an email or a phone number, or you can't get back to them.")
    qs = []
    for q in f.get("questions") or []:
        t = (q.get("label") or "").strip()[:120]
        if not t:
            continue
        opts = [o.strip()[:60] for o in re.split(r"[\n,]", q.get("options") or "") if o.strip()][:12]
        qs.append({"label": t, "kind": q.get("kind") if q.get("kind") in ("text", "choice", "yesno") else "text", "options": opts,
                   "req": bool(q.get("req"))})
    after = f.get("after") if f.get("after") in ("thanks", "book") else "thanks"
    img = (f.get("image") or "").strip()
    if img and not img.startswith("https://"):
        raise ValueError("The picture link must start with https://")
    return dict(name=name, headline=(f.get("headline") or "").strip()[:140], body=(f.get("body") or "").strip()[:1500],
                bullets=(f.get("bullets") or "").strip()[:1000], image=img[:500], fields=json.dumps(fields), questions=json.dumps(qs),
                button=(f.get("button") or "Send").strip()[:40], thanks=(f.get("thanks") or "").strip()[:500], after=after,
                category=(f.get("category") or "").strip()[:60], tags=re.sub(r"\s*,\s*", ",", (f.get("tags") or "").strip())[:120])


def save(f):
    d = clean(f)
    cols = list(d)
    if f.get("id"):
        crm.q("UPDATE forms SET %s, updated=? WHERE id=?" % ", ".join("%s=?" % c for c in cols), [d[c] for c in cols] + [crm.now(), int(f["id"])], commit=True)
        return int(f["id"])
    slug = re.sub(r"[^a-z0-9]+", "-", d["name"].lower()).strip("-")[:30] + "-" + secrets.token_hex(2)
    return crm.q("INSERT INTO forms(%s, slug, created, updated) VALUES(%s)" % (", ".join(cols), ",".join("?" * (len(cols) + 3))),
                 [d[c] for c in cols] + [slug, crm.now(), crm.now()], commit=True)


def as_dict(r):
    d = dict(r)
    d["fields"], d["questions"], d["on"] = json.loads(d["fields"] or "[]"), json.loads(d["questions"] or "[]"), bool(d.pop("on_"))
    d["link"] = link(d["slug"])
    d["subs"] = crm.q("SELECT COUNT(*) n FROM form_subs WHERE form_id=?", (d["id"],), one=True)["n"]
    return d


def overview():
    return {"forms": [as_dict(r) for r in crm.q("SELECT * FROM forms ORDER BY id DESC")], "basic": BASIC,
            "categories": [r["category"] for r in crm.q("SELECT category FROM leads WHERE category<>'' GROUP BY 1 ORDER BY COUNT(*) DESC")]}


def subs(form_id):
    return [dict(r, data=json.loads(r["data"])) for r in crm.q("SELECT * FROM form_subs WHERE form_id=? ORDER BY id DESC LIMIT 200", (int(form_id),))]


def toggle(form_id, on):
    crm.q("UPDATE forms SET on_=? WHERE id=?", (1 if on else 0, int(form_id)), commit=True)


def delete(form_id):
    crm.q("DELETE FROM forms WHERE id=?", (int(form_id),), commit=True)


TEMPLATE = {"name": "Free ad plan", "headline": "Get more enquiries from Facebook and Instagram",
            "body": "Tell me about your business and I'll send you a free plan: the first ad I'd run, who it would reach, and what it would cost.",
            "bullets": "A plan made for your area, not a template\nNo fee if we don't reach the number we agree",
            "fields": [{"key": "name", "on": True, "req": True}, {"key": "email", "on": True, "req": True}, {"key": "phone", "on": True},
                       {"key": "company", "on": True, "req": True}, {"key": "city", "on": True}],
            "questions": [{"label": "What kind of business is it?", "kind": "choice",
                           "options": "Interior design, Outdoor living, Short-term rental, Real estate, HVAC or roofing, Other", "req": True},
                          {"label": "Are you running Facebook or Instagram ads now?", "kind": "yesno"}],
            "button": "Send me the plan", "thanks": "Thanks! I'll send your plan within one working day. Want to talk it through? Pick a time below.",
            "after": "thanks"}


# ------------------------------------------------------------------ the public page
def esc(s):
    return html.escape(str(s or ""), quote=True)


def stamp():
    t = str(int(time.time()))
    return t + "." + hmac.new(secret().encode(), t.encode(), hashlib.sha256).hexdigest()[:16]


def stamp_ok(s):
    try:
        t, sig = s.split(".")
        good = hmac.compare_digest(sig, hmac.new(secret().encode(), t.encode(), hashlib.sha256).hexdigest()[:16])
        return good and 3 <= time.time() - int(t) <= 86400
    except Exception:
        return False


CSS = """*{box-sizing:border-box}body{margin:0;font:16px/1.55 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f5f7fb;color:#111}
.w{max-width:560px;margin:0 auto;padding:28px 18px 48px}h1{font-size:28px;line-height:1.2;margin:0 0 12px}.lead{color:#374151;margin:0 0 16px;white-space:pre-line}
ul{padding:0;margin:0 0 20px;list-style:none}li{padding:6px 0 6px 28px;position:relative}li:before{content:'✓';position:absolute;left:4px;color:#16a34a;font-weight:700}
img.hero{width:100%;border-radius:14px;margin:0 0 18px;display:block}form{background:#fff;border-radius:16px;padding:20px;box-shadow:0 2px 14px rgba(0,0,0,.07)}
label{display:block;font-weight:600;margin:12px 0 4px;font-size:14px}input,select,textarea{width:100%;font:inherit;padding:11px 12px;border:1px solid #d1d5db;border-radius:10px;background:#fff}
textarea{min-height:90px}button{margin-top:18px;width:100%;padding:14px;border:0;border-radius:12px;background:#2563eb;color:#fff;font:600 17px inherit;cursor:pointer}
.hp{position:absolute;left:-5000px}.err{background:#fee2e2;color:#991b1b;padding:10px 12px;border-radius:10px;margin-bottom:10px}.ok{background:#fff;border-radius:16px;padding:24px;text-align:center}
.small{color:#6b7280;font-size:12px;margin-top:12px;text-align:center}a.btn{display:inline-block;margin-top:14px;padding:13px 20px;border-radius:12px;background:#2563eb;color:#fff;text-decoration:none;font-weight:600}"""


def page_html(title, inner):
    return ("<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>%s</title><meta name=robots content=noindex><style>%s</style></head><body><div class=w>%s</div></body></html>" % (esc(title), CSS, inner)).encode()


def get_form(slug):
    r = crm.q("SELECT * FROM forms WHERE slug=? AND on_=1", (slug,), one=True)
    return as_dict(r) if r else None


def page(slug, errors="", values=None):
    f = get_form(slug)
    if not f:
        return None
    if not errors:
        crm.q("UPDATE forms SET views=views+1 WHERE id=?", (f["id"],), commit=True)
    v = values or {}
    parts = []
    if f["image"]:
        parts.append("<img class=hero src='%s' alt=''>" % esc(f["image"]))
    if f["headline"]:
        parts.append("<h1>%s</h1>" % esc(f["headline"]))
    if f["body"]:
        parts.append("<p class=lead>%s</p>" % esc(f["body"]))
    bl = [b for b in f["bullets"].split("\n") if b.strip()]
    if bl:
        parts.append("<ul>%s</ul>" % "".join("<li>%s</li>" % esc(b) for b in bl))
    fs = ["<form method=post action='/f/%s'>" % esc(slug)]
    if errors:
        fs.append("<div class=err>%s</div>" % esc(errors))
    for x in f["fields"]:
        req = " required" if x["req"] else ""
        name = "f_" + x["key"]
        fs.append("<label for=%s>%s%s</label>" % (name, esc(x["label"]), " *" if x["req"] else ""))
        if x["kind"] == "textarea":
            fs.append("<textarea id=%s name=%s%s>%s</textarea>" % (name, name, req, esc(v.get(name))))
        else:
            fs.append("<input id=%s name=%s type=%s%s value='%s' autocomplete=%s>" % (
                name, name, x["kind"], req, esc(v.get(name)), {"name": "name", "email": "email", "phone": "tel", "company": "organization",
                                                              "city": "address-level2"}.get(x["key"], "off")))
    for i, q in enumerate(f["questions"]):
        name, req = "q_%d" % i, " required" if q["req"] else ""
        fs.append("<label for=%s>%s%s</label>" % (name, esc(q["label"]), " *" if q["req"] else ""))
        if q["kind"] == "text":
            fs.append("<input id=%s name=%s%s value='%s'>" % (name, name, req, esc(v.get(name))))
        else:
            opts = q["options"] if q["kind"] == "choice" else ["Yes", "No"]
            fs.append("<select id=%s name=%s%s><option value=''>Choose…</option>%s</select>" % (name, name, req, "".join(
                "<option%s>%s</option>" % (" selected" if v.get(name) == o else "", esc(o)) for o in opts)))
    fs.append("<input class=hp name=website tabindex=-1 autocomplete=off aria-hidden=true>")
    fs.append("<input type=hidden name=t value='%s'>" % stamp())
    fs.append("<button type=submit>%s</button><p class=small>Your details are only used to reply to you.</p></form>" % esc(f["button"]))
    return page_html(f["headline"] or f["name"], "".join(parts + fs))


def thanks_html(f, lead):
    from funnel import BOOK
    book = BOOK + "?" + urllib.parse.urlencode({k: v for k, v in (("name", lead.get("name") or ""), ("email", lead.get("email") or "")) if v})
    msg = f["thanks"] or "Thanks! I'll get back to you within one working day."
    inner = "<div class=ok><h1>✅ Sent</h1><p class=lead>%s</p><a class=btn href='%s' rel=noopener>Pick a time for a call</a></div>" % (esc(msg), esc(book))
    return page_html("Thank you", inner), (book if f["after"] == "book" else "")


def submit(slug, form, visitor):
    """(status, html bytes, redirect url). Never raises on bad input: the visitor just sees the form again."""
    f = get_form(slug)
    if not f:
        return 404, None, ""
    one = lambda k: (form.get(k) or [""])[0].strip()
    if one("website"):
        return 200, thanks_html(f, {})[0], ""           # a bot filled the trap: say thanks, keep nothing
    vh = hashlib.sha256((secret() + visitor).encode()).hexdigest()[:16]
    now = time.time()
    _hits[vh] = [t for t in _hits.get(vh, []) if now - t < 3600] + [now]
    if len(_hits[vh]) > 8 or not stamp_ok(one("t")):
        return 429, page(slug, "Please wait a moment and try again.", {k: v[0] for k, v in form.items()}), ""
    vals = {k: v[0].strip()[:1000] for k, v in form.items() if k.startswith(("f_", "q_"))}
    data, missing = {}, []
    for x in f["fields"]:
        val = vals.get("f_" + x["key"], "")
        if x["req"] and not val:
            missing.append(x["label"])
        data[x["label"]] = val
    for i, q in enumerate(f["questions"]):
        val = vals.get("q_%d" % i, "")
        if q["req"] and not val:
            missing.append(q["label"])
        if q["kind"] != "text" and val and val not in (q["options"] if q["kind"] == "choice" else ["Yes", "No"]):
            val = ""
        data[q["label"]] = val
    email, phone = vals.get("f_email", ""), re.sub(r"[^\d+]", "", vals.get("f_phone", ""))
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", email, re.I):
        missing.append("a valid email")
    if not email and not (phone and len(re.sub(r"\D", "", phone)) >= 8):
        missing.append("an email or phone number")
    if missing:
        return 400, page(slug, "Please fill in: " + ", ".join(missing), vals), ""
    lead = find_or_add(f, vals, email, phone, data)
    crm.q("INSERT INTO form_subs(form_id,at,data,lead_id,who) VALUES(?,?,?,?,?)",
          (f["id"], crm.now(), json.dumps(data), lead["id"], vals.get("f_name") or email or phone), commit=True)
    answers = "; ".join("%s: %s" % (k, v) for k, v in data.items() if v)
    crm.log(lead["id"], "form", "Form submitted", "%s | %s" % (f["name"], answers[:400]))
    try:
        import updates
        updates.tell("📝 New form: %s" % (vals.get("f_company") or vals.get("f_name") or email or phone), "%s · %s" % (f["name"], answers[:160]),
                     "#lead=%d" % lead["id"], person=True)
    except Exception:
        pass
    body, go = thanks_html(f, lead)
    return 200, body, go


def find_or_add(f, vals, email, phone, data):
    digits = re.sub(r"\D", "", phone)
    lead = None
    if email:
        for l in crm.q("SELECT * FROM leads WHERE lower(email) LIKE ?", ("%" + email.lower() + "%",)):
            if email.lower() in re.split(r"[;,\s]+", (l["email"] or "").lower()):
                lead = l
                break
    if not lead and len(digits) >= 8:
        for l in crm.q("SELECT * FROM leads WHERE whatsapp<>'' OR phone<>''"):
            if digits[-9:] and digits[-9:] in re.sub(r"\D", "", (l["whatsapp"] or "") + " " + (l["phone"] or "")):
                lead = l
                break
    note = "Form '%s' %s:\n%s" % (f["name"], datetime.now().strftime("%Y-%m-%d"), "\n".join("%s: %s" % (k, v) for k, v in data.items() if v))
    if lead:
        upd = {"notes": ((lead["notes"] or "") + "\n\n" + note).strip()[-6000:]}
        for k in ("name", "company", "city", "email"):
            if not (lead[k] or "") and vals.get("f_" + k):
                upd[k] = vals["f_" + k]
        if phone and not (lead["whatsapp"] or ""):
            upd["whatsapp"] = phone
        if lead["status"] in ("Lost",) and not lead["do_not_contact"]:
            upd["status"] = "Replied"
        tags = [t for t in (lead["tags"] or "").split(",") if t.strip()] + [t for t in f["tags"].split(",") if t.strip()]
        upd["tags"] = ",".join(dict.fromkeys(tags))
        crm.q("UPDATE leads SET %s WHERE id=?" % ", ".join("%s=?" % k for k in upd), list(upd.values()) + [lead["id"]], commit=True)
        return dict(crm.q("SELECT * FROM leads WHERE id=?", (lead["id"],), one=True))
    lid = crm.add_lead({"name": vals.get("f_name", ""), "company": vals.get("f_company", ""), "email": email, "whatsapp": phone, "phone": phone,
                        "city": vals.get("f_city", ""), "category": f["category"], "tags": f["tags"], "source": "Form: " + f["name"],
                        "status": "Replied", "notes": note})
    if not lid:   # the CRM saw the same person under the same name and company: use exactly that lead, never a guess
        r = crm.q("SELECT id FROM leads WHERE lower(name)=? AND lower(company)=? ORDER BY id DESC LIMIT 1",
                  (vals.get("f_name", "").strip().lower(), vals.get("f_company", "").strip().lower()), one=True)
        if not r and len(digits) >= 7:
            r = next(({"id": x["id"]} for x in crm.q("SELECT id, phone FROM leads WHERE phone<>''")
                      if re.sub(r"\D", "", x["phone"]).endswith(digits[-9:])), None)
        if not r:
            raise ValueError("couldn't save the lead")
        lid = r["id"]
        crm.q("UPDATE leads SET notes=trim(COALESCE(notes,'') || char(10) || char(10) || ?) WHERE id=?", (note, lid), commit=True)
    return dict(crm.q("SELECT * FROM leads WHERE id=?", (lid,), one=True))
