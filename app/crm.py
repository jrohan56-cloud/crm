#!/usr/bin/env python3
"""
Outreach CRM - a simple local CRM.
Runs entirely on your computer. No installs needed (uses only built-in Python).
Start it by double-clicking "Start CRM.command", then use it in your browser.
"""
import traceback
import csv
import functools
import errno
import socket
import gzip
import io
import json
import os
import re
import smtplib
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, date, timedelta
import base64
import hashlib
import hmac
import ipaddress
import secrets
import subprocess
import html as htmllib
import mimetypes
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import brand
import crawler
import localtime
import verifier
import warmup
import sources
import webfinder

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("CRM_DB") or os.path.join(HERE, "crm_data.db")
DATA = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder
PORT = int(os.environ.get("CRM_PORT") or 8765)
UA = "LocalOutreachCRM/1.0 (personal use)"
STAGES = ["New", "Contacted", "Replied", "Meeting", "Proposal", "Won", "Lost"]

db_lock = threading.Lock()
send_lock = threading.Lock()  # one email sender at a time
jobs = {}


# ---------------------------------------------------------------- database
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def keep(fn):
    """Runs a background worker forever: if it ever crashes, it is logged and started again a minute later."""
    def run():
        while True:
            try:
                fn()
                return
            except Exception:
                print("worker %s.%s crashed, starting it again in 60 s" % (fn.__module__, fn.__name__), flush=True)
                traceback.print_exc()
            time.sleep(60)
    return run


def init_db():
    with db_lock:
        c = db()
        c.execute("PRAGMA journal_mode=WAL")  # reading and saving no longer block each other
        c.executescript(
            """
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT DEFAULT '', company TEXT DEFAULT '', email TEXT DEFAULT '',
            phone TEXT DEFAULT '', website TEXT DEFAULT '', profile_url TEXT DEFAULT '',
            address TEXT DEFAULT '', city TEXT DEFAULT '', category TEXT DEFAULT '',
            source TEXT DEFAULT '', status TEXT DEFAULT 'New', tags TEXT DEFAULT '',
            notes TEXT DEFAULT '', do_not_contact INTEGER DEFAULT 0,
            deal_value REAL DEFAULT 0, next_follow_up TEXT DEFAULT '',
            created_at TEXT, last_contacted TEXT DEFAULT '', won_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, channel TEXT, subject TEXT DEFAULT '', body TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER, channel TEXT,
            action TEXT, detail TEXT, created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER, title TEXT,
            due TEXT DEFAULT '', done INTEGER DEFAULT 0, created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS scheduled (
            id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER, template_id INTEGER,
            send_on TEXT, state TEXT DEFAULT 'waiting', detail TEXT DEFAULT ''
        );
        """
        )
        if c.execute("SELECT COUNT(*) FROM templates").fetchone()[0] == 0:
            c.executemany(
                "INSERT INTO templates(name,channel,subject,body) VALUES(?,?,?,?)",
                [
                    ("Intro email", "email", "Quick question for {company}",
                     "Hi {first_name},\n\nI came across {company} and wanted to reach out. "
                     "I help businesses like yours get more customers.\n\n"
                     "Would you be open to a quick 10-minute call this week?\n\nThanks,\n{my_name}"),
                    ("Follow-up email", "email", "Re: Quick question for {company}",
                     "Hi {first_name},\n\nJust bumping this up in case it got buried. "
                     "Would a short call this week work for you?\n\nThanks,\n{my_name}"),
                    ("Last follow-up email", "email", "Should I close your file?",
                     "Hi {first_name},\n\nI haven't heard back, so I'll assume now isn't the right time. "
                     "If that changes, just reply to this email.\n\nAll the best,\n{my_name}"),
                    ("Intro WhatsApp", "whatsapp", "",
                     "Hi {first_name}, this is {my_name}. I came across {company} and had an idea "
                     "that could help you get more customers. Would you be open to a quick chat?"),
                    ("Follow-up WhatsApp", "whatsapp", "",
                     "Hi {first_name}, just following up on my last message. Is this a good time to talk?"),
                    ("Meeting reminder WhatsApp", "whatsapp", "",
                     "Hi {first_name}, looking forward to our call. Let me know if the time still works for you."),
                    ("Thank you (won) WhatsApp", "whatsapp", "",
                     "Hi {first_name}, thank you for choosing us! Welcome aboard. I'll be in touch with next steps."),
                ],
            )
        defaults = {
            "my_name": "", "smtp_email": "", "smtp_password": "",
            "smtp_host": "smtp.gmail.com", "smtp_port": "465",
            "email_delay_seconds": "45", "daily_email_limit": "50",
            "country_code": "", "currency": "₹",
            "google_places_key": "", "here_api_key": "", "tomtom_api_key": "",
            "serper_api_key": "", "tavily_api_key": "", "brave_api_key": "",
            "email_footer": "If you'd rather not hear from me, just reply 'unsubscribe'.",
        }
        for k, v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        have = {r[1] for r in c.execute("PRAGMA table_info(leads)")}
        for col in ("whatsapp", "instagram", "facebook", "linkedin", "email_status", "email_check", "email_checked_at", "thread_msgid", "thread_subject"):
            if col not in have:
                c.execute("ALTER TABLE leads ADD COLUMN %s TEXT DEFAULT ''" % col)
        # email templates: call-to-action button + attachments (JSON list of {file, name, size})
        have_t = {r[1] for r in c.execute("PRAGMA table_info(templates)")}
        for col, default in (("cta_text", "''"), ("cta_url", "''"), ("attachments", "'[]'"), ("plain", "0")):
            if col not in have_t:
                c.execute("ALTER TABLE templates ADD COLUMN %s TEXT DEFAULT %s" % (col, default))
        c.commit()
        c.close()


def q(sql, args=(), one=False, commit=False):
    with db_lock:
        c = db()
        try:
            cur = c.execute(sql, args)
            if commit:
                c.commit()
                return cur.lastrowid
            rows = [dict(r) for r in cur.fetchall()]
            return (rows[0] if rows else None) if one else rows
        finally:
            c.close()  # always: a failed save that stayed open locked the whole CRM


def settings():
    return {r["key"]: r["value"] for r in q("SELECT key,value FROM settings")}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def today():
    return date.today().strftime("%Y-%m-%d")


def not_sent(e):
    """True only when it is certain that nothing left this server (no internet, login refused): safe to try again later."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    if isinstance(e, (urllib.error.URLError, socket.gaierror, ConnectionRefusedError, smtplib.SMTPConnectError, smtplib.SMTPAuthenticationError)):
        return True
    return isinstance(e, OSError) and e.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN)


def mailbox_problem(e):
    """The mailbox itself can't send now (connection, login, Google's daily limit), so every other email would fail too."""
    return not_sent(e) or isinstance(e, (smtplib.SMTPServerDisconnected, smtplib.SMTPSenderRefused)) \
        or bool(re.search(r"5\.4\.5|4\.7\.|sending limit|rate limit|too many", str(e), re.I))


def after_sending(*steps):
    """The message is out: saving that must never look like a failed send, or it would go out twice."""
    for fn in steps:
        for wait in (1, 5, 0):
            try:
                fn()
                break
            except Exception as e:
                print("saving after a send failed: %s" % e, flush=True)
                time.sleep(wait)


def after_restart():
    """Called once when the CRM starts: clears what a stop in the middle of sending left behind."""
    q("UPDATE scheduled SET state='sent', detail='The CRM restarted while this was being sent' WHERE state='sending'", commit=True)
    _free_busy()


def _free_busy():
    """A sending run that no longer exists doesn't block the next one."""
    v = ((q("SELECT value FROM settings WHERE key='autopilot_busy'", one=True) or {}).get("value") or "")
    pid = v.split("pid")[-1].strip() if "pid" in v else ""
    if v and pid.isdigit():
        alive = bool(_running) if int(pid) == os.getpid() else os.name != "nt"   # Windows has no harmless way to ask
        if alive and int(pid) != os.getpid():
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                alive = False
            except OSError:
                pass
        if not alive:
            q("UPDATE settings SET value='' WHERE key='autopilot_busy' AND value=?", (v,), commit=True)


_running = set()


def log(lead_id, channel, action, detail=""):
    q("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
      (lead_id, channel, action, detail, now()), commit=True)


LEAD_FIELDS = [
    "name", "company", "email", "phone", "website", "profile_url", "address", "city",
    "category", "source", "status", "tags", "notes", "do_not_contact", "deal_value", "next_follow_up",
    "whatsapp", "instagram", "facebook", "linkedin",
]


def find_duplicate(lead):
    email = (lead.get("email") or "").strip().lower()
    phone = re.sub(r"\D", "", lead.get("phone") or "")
    if email and q("SELECT id FROM leads WHERE lower(email)=?", (email,), one=True):
        return True
    if len(phone) >= 7:
        for r in q("SELECT phone FROM leads WHERE phone!=''"):
            if re.sub(r"\D", "", r["phone"]).endswith(phone[-9:]):
                return True
    name = (lead.get("name") or "").strip().lower()
    comp = (lead.get("company") or "").strip().lower()
    if (name or comp) and q("SELECT id FROM leads WHERE lower(name)=? AND lower(company)=?",
                            (name, comp), one=True):
        return True
    return False


def clean_lead(d):
    vals = {f: d.get(f, "") for f in LEAD_FIELDS if f in d}
    if "do_not_contact" in vals:
        vals["do_not_contact"] = 1 if vals["do_not_contact"] in (1, "1", True, "true") else 0
    if "deal_value" in vals:
        try:
            vals["deal_value"] = float(str(vals["deal_value"]).replace(",", "") or 0)
        except ValueError:
            vals["deal_value"] = 0
    return vals


def add_lead(lead):
    if find_duplicate(lead):
        return None
    vals = clean_lead(lead)
    vals["status"] = vals.get("status") or "New"
    cols = list(vals.keys()) + ["created_at"]
    return q("INSERT INTO leads(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
             list(vals.values()) + [now()], commit=True)


def set_status(lid, status):
    lead = q("SELECT status FROM leads WHERE id=?", (lid,), one=True)
    if not lead or lead["status"] == status:
        return
    q("UPDATE leads SET status=?, won_at=? WHERE id=?",
      (status, today() if status == "Won" else "", lid), commit=True)
    log(lid, "system", "Stage changed", "%s → %s" % (lead["status"], status))
    if status in ("Replied", "Meeting", "Proposal", "Won", "Lost"):
        n = q("SELECT COUNT(*) n FROM scheduled WHERE lead_id=? AND state='waiting'", (lid,), one=True)["n"]
        if n:
            q("UPDATE scheduled SET state='cancelled', detail='Lead moved to %s' WHERE lead_id=? AND state='waiting'"
              % status, (lid,), commit=True)
            log(lid, "system", "Auto follow-ups stopped", "Lead is now %s" % status)


def mark_contacted(lid):
    lead = q("SELECT status FROM leads WHERE id=?", (lid,), one=True)
    q("UPDATE leads SET last_contacted=? WHERE id=?", (now(), lid), commit=True)
    if lead and lead["status"] == "New":
        set_status(lid, "Contacted")


# ---------------------------------------------------------------- templates
class SafeDict(dict):
    def __missing__(self, key):
        return ""


COMPANY_SUFFIX = re.compile(
    r"[\s,]+(l\.?l\.?c\.?|inc\.?|incorporated|ltd\.?|limited|pte\.?\s*ltd\.?|pty\.?\s*ltd\.?|"
    r"co\.?|corp\.?|corporation|plc|llp|l\.?p\.?|gmbh|s\.?a\.?)$", re.I)


@functools.lru_cache(maxsize=8000)
def clean_company(name):
    """'Sunny Side Interiors, LLC' -> 'Sunny Side Interiors'; 'Smith | Jones law' -> 'Smith'."""
    n = re.split(r"\s+[|–—]\s+|\s+-\s+", (name or "").strip())[0].strip()
    for _ in range(2):
        if re.search(r"&\s*co\.?$", n, re.I):  # "Smith & Co" is the name itself, keep it
            break
        n = COMPANY_SUFFIX.sub("", n).strip(" ,.")
    return n.rstrip(".") if re.search(r"&\s*co\.$", n, re.I) else n


NICHE = {"roofing": "roofing companies", "interior design": "interior designers", "real estate": "real estate agents",
         "outdoor living": "outdoor living contractors", "hvac & roofing": "HVAC and roofing companies",
         "airbnb / short-term rental": "short-term rental hosts", "local business": "local businesses"}


def niche_of(category):
    """'Interior Design' -> 'interior designers', used as {niche} in messages."""
    c = (category or "").strip()
    if not c:
        return "businesses like yours"
    return NICHE.get(c.lower()) or (c.lower() + " businesses")


HOOK = {  # {hook}: one line on the result this niche actually wants
    "roofing": "Most roofers I speak to don't need more names on a list, they need homeowners who actually want someone on the roof.",
    "interior design": "Most design studios I speak to live on referrals. They're great clients, but you can't turn them up when the diary goes quiet.",
    "real estate": "The agents I work with want seller leads: homeowners thinking of listing in the next few months, before they've picked an agent.",
    "outdoor living": "January and February is when homeowners plan their spring patio, deck and pergola projects, so the contractors who show up now get first pick.",
    "hvac & roofing": "Most HVAC and roofing companies I speak to have plenty of repair calls but want more full replacement jobs.",
    "airbnb / short-term rental": "The rental managers I speak to want more property owners handing them homes to manage, without relying on word of mouth.",
}
IDEA = {  # {idea}: one concrete ad idea for the niche
    "roofing": "booking homeowners around {town} for a roof inspection, after three questions: do they own the home, how old is the roof, and when do they want someone out",
    "interior design": "a 20-second before-and-after of one finished room, shown to homeowners within about 20 miles of {town} who have recently moved or are renovating",
    "real estate": "a free \"what's my home worth in {town}\" valuation form, shown to homeowners nearby, which brings in sellers months before they list",
    "outdoor living": "a short video of one finished backyard, with a form asking for budget and timeline, so you only quote people ready for spring",
    "hvac & roofing": "a \"free replacement quote\" form for homes with older systems or roofs around {town}, with 3 questions so you skip the time-wasters",
    "airbnb / short-term rental": "an ad aimed at local property owners showing what a managed rental could earn them, with a free income estimate form",
}


QUESTION = {  # {question}: an easy, real question to open with
    "roofing": "Could you take on a few more roof inspections this month?",
    "interior design": "Where do most of your new design projects come from at the moment, referrals or online?",
    "real estate": "Are most of your new listings coming from people you already know, or do you get sellers from online too?",
    "outdoor living": "Is your spring calendar filling up already, or is there still room for a few good projects?",
    "hvac & roofing": "Are you getting as many full replacement jobs as you'd like, or is it mostly repairs at the moment?",
    "airbnb / short-term rental": "How do you usually find new property owners to work with, word of mouth or something else?",
}


def niche_text(table, lead):
    return table.get((lead.get("category") or "").strip().lower(), "")


def ads_line(lead):
    """One true sentence about the lead's Meta ads, from the nightly Ad Library check (tags no-meta-ads / runs-meta-ads)."""
    tags = {t.strip() for t in (lead.get("tags") or "").split(",")}
    co = clean_company(lead.get("company")) or "your business"
    town = (lead.get("city") or "").split(",")[0].strip() or "your area"
    niche = niche_of(lead.get("category"))
    if "no-meta-ads" in tags:
        return ("I checked the Meta Ad Library and %s isn't running any Facebook or Instagram ads right now, "
                "so people in %s scrolling those apps aren't seeing your work." % (co, town))
    if "runs-meta-ads" in tags:
        return ("I saw %s is already running Facebook/Instagram ads, so you know the channel can work. "
                "The question is whether they turn into booked jobs at a good cost." % co)
    return ""  # no Ad Library fact: the opener starts with {hook} instead


def render(text, lead, s):
    name = (lead.get("name") or "").strip()
    first = name.split()[0] if name else ""
    city = lead.get("city") or ""
    data = SafeDict(
        name=name or "there", first_name=first or "there",
        company=clean_company(lead.get("company")) or name or "your business",
        city=city, category=lead.get("category") or "",
        town=city.split(",")[0].strip() or "your area", niche=niche_of(lead.get("category")),
        my_name=s.get("my_name") or "",
        ads_line=ads_line(lead),
        hook=niche_text(HOOK, lead) or "More enquiries from Facebook and Instagram can be switched on when you need them, unlike referrals.",
        hello="Hi %s," % first if first else "Hi %s team," % (clean_company(lead.get("company")) or "there"),
        question=niche_text(QUESTION, lead) or "Where do most of your new customers come from at the moment, referrals or online?",
        idea=(niche_text(IDEA, lead) or "a short video of one real project, shown only to people near {town}, with a 3-question form").replace(
            "{town}", city.split(",")[0].strip() or "you"),
        button="{button}",  # kept for the email builder to turn into the call-to-action button
    )
    text = brand.sign(text or "")   # [[OWNER]], [[BOOK]] ... from More -> Brand & setup
    # also accept {{First Name}} / {{Company}} style fill-ins (as used by other email tools)
    text = re.sub(r"\{\{\s*([A-Za-z][A-Za-z _]*?)\s*\}\}",
                  lambda m: "{%s}" % m.group(1).strip().lower().replace(" ", "_"), text or "")
    try:
        return re.sub(r"\n{3,}", "\n\n", text.format_map(data))  # an empty fill-in leaves no gap
    except (ValueError, IndexError):
        return text


# ---------------------------------------------------------------- rich emails
# Message text supports: [link text](https://...), **bold**, lines starting with "* " or "- " (bullets),
# and {button} where the call-to-action button should go (otherwise it goes after the message).
ATTACH_DIR = os.path.join(DATA, "attachments")
MAX_ATTACHMENT = 10 * 1024 * 1024  # 10 MB per file (Gmail's total limit is 25 MB)
LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
BULLET_RE = re.compile(r"^\s*(?:[*\-•])\s+(.*)$")


def _inline_html(line):
    out, pos = [], 0
    for m in LINK_RE.finditer(line):
        out.append(_bare_links(htmllib.escape(line[pos:m.start()])))
        out.append('<a href="%s" style="color:#1a56db;font-weight:600;text-decoration:underline">%s</a>'
                   % (htmllib.escape(m.group(2), quote=True), htmllib.escape(m.group(1))))
        pos = m.end()
    out.append(_bare_links(htmllib.escape(line[pos:])))
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", "".join(out))


def _bare_links(escaped):
    return re.sub(r"(https?://[^\s<]+[^\s<.,;:!?)])",
                  r'<a href="\1" style="color:#1a56db;text-decoration:underline">\1</a>', escaped)


def button_html(text, url):
    return ('<table role="presentation" cellspacing="0" cellpadding="0" style="margin:18px 0"><tr>'
            '<td style="border-radius:8px;background:#1a56db">'
            '<a href="%s" style="display:inline-block;padding:12px 24px;font-family:Arial,Helvetica,sans-serif;'
            'font-size:15px;font-weight:bold;color:#ffffff;text-decoration:none;border-radius:8px">%s</a>'
            '</td></tr></table>' % (htmllib.escape(url, quote=True), htmllib.escape(text)))


def email_html(body, cta_text="", cta_url="", footer=""):
    """Turn the template text into a clean, personal-looking HTML email."""
    cta = button_html(cta_text or "Book a call", cta_url) if cta_url else ""
    parts, para, bullets = [], [], []

    def flush():
        if bullets:
            parts.append('<ul style="margin:6px 0 14px;padding-left:22px">%s</ul>'
                         % "".join('<li style="margin:4px 0">%s</li>' % b for b in bullets))
            bullets.clear()
        if para:
            parts.append('<p style="margin:0 0 14px">%s</p>' % "<br>".join(para))
            para.clear()

    for raw in (body or "").replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        if line.strip() == "{button}":
            flush()
            parts.append(cta)
            continue
        b = BULLET_RE.match(line)
        if b:
            if para:
                flush()
            bullets.append(_inline_html(b.group(1)))
        elif not line.strip():
            flush()
        else:
            if bullets:
                flush()
            para.append(_inline_html(line).replace("{button}", ""))
    flush()
    html = "".join(parts)
    if cta and "{button}" not in (body or ""):
        html += cta
    if footer:
        html += ('<p style="margin:22px 0 0;font-size:12px;color:#888">%s</p>' % _inline_html(footer))
    return ('<!doctype html><html><body style="margin:0;padding:0">'
            '<div style="max-width:600px;padding:8px 4px;font-family:Arial,Helvetica,sans-serif;font-size:15px;'
            'line-height:1.55;color:#222">%s</div></body></html>' % html)


def email_text(body, cta_text="", cta_url="", footer=""):
    """Plain-text copy of the same email (sent alongside the HTML for email apps that prefer it)."""
    cta = ("%s: %s" % (cta_text or "Book a call", cta_url)) if cta_url else ""
    txt = LINK_RE.sub(lambda m: "%s (%s)" % (m.group(1), m.group(2)), body or "")
    txt = re.sub(r"\*\*(.+?)\*\*", r"\1", txt)
    txt = txt.replace("{button}", cta) if "{button}" in txt else (txt + ("\n\n" + cta if cta else ""))
    return txt + ("\n\n--\n" + footer if footer else "")


def plain_preview(text):
    return ('<pre style="white-space:pre-wrap;font:15px/1.55 Arial,Helvetica,sans-serif;margin:8px;color:#222">%s</pre>'
            % htmllib.escape(text))


def template_files(t):
    try:
        return json.loads((t or {}).get("attachments") or "[]")
    except ValueError:
        return []


def save_attachment(name, data_b64):
    raw = base64.b64decode(data_b64.split(",", 1)[-1])
    if len(raw) > MAX_ATTACHMENT:
        raise ValueError("That file is %.1f MB. Keep attachments under 10 MB." % (len(raw) / 1048576))
    os.makedirs(ATTACH_DIR, exist_ok=True)
    clean = re.sub(r"[^A-Za-z0-9._ -]", "_", os.path.basename(name or "file"))[:120] or "file"
    stored = "%d_%s" % (int(time.time() * 1000), clean)
    with open(os.path.join(ATTACH_DIR, stored), "wb") as f:
        f.write(raw)
    return {"file": stored, "name": clean, "size": len(raw)}


LEAD_COUNTRY_CODE = [(r"\b(USA|United States)\b", "1"), (r"\b(UK|United Kingdom|England|Scotland|Wales)\b", "44"),
                     (r"\bSingapore\b", "65"), (r"\bCanada\b", "1"), (r"\bAustralia\b", "61"), (r"\bIndia\b", "91"),
                     (r"\b(UAE|United Arab Emirates|Dubai)\b", "971")]


def wa_number(phone, cc, place=""):
    """Full international number for wa.me links. A number written without +country code gets the code of the
    lead's own country (from its city/address, e.g. "New York, USA" -> 1), else the default from Settings."""
    digits = re.sub(r"\D", "", phone or "")
    for rx, code in LEAD_COUNTRY_CODE:
        if place and re.search(rx, place, re.I):
            cc = code
            break
    if (phone or "").strip().startswith("+") or not cc:
        return digits
    digits = digits.lstrip("0")
    cc = re.sub(r"\D", "", cc)
    return digits if digits.startswith(cc) and len(digits) > 10 else cc + digits


# ---------------------------------------------------------------- lead finder
def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


CRAWL_FIELDS = {"emails": "email", "phones": "phone", "whatsapp": "whatsapp",
                "instagram": "instagram", "facebook": "facebook", "linkedin": "linkedin"}


def enrich_one(lid):
    lead = q("SELECT * FROM leads WHERE id=?", (lid,), one=True)
    if not lead or not lead["website"]:
        return None
    r = crawler.crawl(lead["website"])
    if not r or r.get("error"):
        log(lid, "system", "Website checked", (r or {}).get("error", "nothing found"))
        return False
    updates = {}
    for src, col in CRAWL_FIELDS.items():
        if r.get(src) and not (lead.get(col) or "").strip():
            updates[col] = r[src][0]
    extra = [e for e in r.get("emails", [])[1:4] if e != lead["email"]]
    if extra and "Other emails" not in (lead["notes"] or ""):
        updates["notes"] = ((lead["notes"] or "") + "\nOther emails on website: " + ", ".join(extra)).strip()
    if updates:
        q("UPDATE leads SET %s WHERE id=?" % ",".join("%s=?" % k for k in updates),
          list(updates.values()) + [lid], commit=True)
        shown = [v for k, v in updates.items() if k != "notes"]
        log(lid, "system", "Found on website", ", ".join(shown) or "extra emails")
        return True
    log(lid, "system", "Website checked", "no new contact info (%d pages)" % r.get("pages_checked", 0))
    return False


def enrich_job(job_id, ids):
    from concurrent.futures import ThreadPoolExecutor
    job = jobs[job_id]

    def work(lid):
        if job.get("cancel"):
            return
        lead = q("SELECT company, name FROM leads WHERE id=?", (lid,), one=True)
        job["current"] = (lead or {}).get("company") or (lead or {}).get("name") or ""
        try:
            if enrich_one(lid):
                job["found"] += 1
        except Exception as e:
            log(lid, "system", "Website check failed", str(e)[:200])
        job["done"] += 1

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, ids))
    job["done"] = len(ids)
    job["finished"] = True


# ---------------------------------------------------------------- email
def verify_lead(lid):
    lead = q("SELECT id, email FROM leads WHERE id=?", (lid,), one=True)
    if not lead or not lead["email"]:
        return None
    r = verifier.verify(lead["email"])
    q("UPDATE leads SET email_status=?, email_check=?, email_checked_at=? WHERE id=?",
      (r["status"], r["reason"], now(), lid), commit=True)
    log(lid, "system", "Email checked", "%s: %s" % (r["status"], r["reason"]))
    return r["status"]


def verify_job(job_id, ids):
    from concurrent.futures import ThreadPoolExecutor
    job = jobs[job_id]

    def work(lid):
        if job.get("cancel"):
            return
        try:
            st = verify_lead(lid)
        except Exception:
            st = "unknown"
        with db_lock:
            job["done"] += 1
            if st:
                job[st] = job.get(st, 0) + 1
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(work, ids))
    job["finished"] = True


def email_limit_today(s=None):
    """Daily cap. In warm-up mode it starts low and rises each week, never above your own max."""
    s = s or settings()
    cap = int(s.get("daily_email_limit") or 50)
    if s.get("warmup_on", "1") != "1":
        return cap
    try:
        start = datetime.strptime(s.get("warmup_start") or today(), "%Y-%m-%d").date()
    except ValueError:
        start = date.today()
    weeks = max(0, (date.today() - start).days // 7)
    start_n, step, top = (int(s.get(k) or d) for k, d in (("warmup_from", 10), ("warmup_step", 5), ("warmup_max", 40)))
    return min(cap, top, start_n + step * weeks)


def catchall_ok(s=None):
    """Catch-all / unconfirmed business emails may be sent when the setting is on and bounces stay low
    (stops by itself if 3+ emails bounced in the last 3 days)."""
    s = s or settings()
    if s.get("autopilot_catchall", "1") != "1":
        return False
    since = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    n = q("SELECT COUNT(*) n FROM activity WHERE action='Email bounced' AND created_at>=?", (since,), one=True)["n"]
    return n < 3


def send_skip_reason(lead, s, catchall=None):
    """catchall: pass catchall_ok(s) when checking many leads at once just to count them (it asks the database each time)."""
    if not lead or not lead["email"] or lead["do_not_contact"]:
        return "no email / do not contact"
    if lead.get("email_status") == "invalid":
        return "email would bounce"
    if re.match(r"(do-?not-?reply|no-?reply|careers?|jobs?|hr|billing|accounts?)@", lead["email"].lower()):
        return "not an inbox anyone reads"
    if re.match(r"waiting for the mailbox|couldn't look up|mail server didn't answer", lead.get("email_check") or ""):
        return "email not checked yet"
    if s.get("verified_only", "1") == "1" and lead.get("email_status") != "valid":
        dom = lead["email"].split("@")[-1].lower()
        if lead.get("email_status") in ("unknown", "risky") and not dom.startswith(FREE_MAIL_DOMAINS) \
                and (catchall_ok(s) if catchall is None else catchall):
            return ""
        return "email not verified"
    return ""


def emails_sent_today():
    return q("SELECT COUNT(*) n FROM activity WHERE channel='email' AND action='Email sent' AND created_at LIKE ?",
             (today() + "%",), one=True)["n"]


def smtp_connect(s):
    if not s.get("smtp_email") or not s.get("smtp_password"):
        raise ValueError("Add your email and app password in Settings first.")
    port = int(s.get("smtp_port") or 465)
    host = s.get("smtp_host") or "smtp.gmail.com"
    ctx = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.starttls(context=ctx)
    server.login(s["smtp_email"], s["smtp_password"].replace(" ", ""))
    return server


def build_msg(s, to, subject, body, t=None):
    """Plain email when t is None; otherwise an HTML + text email with button and attachments from template t."""
    footer = s.get("email_footer") or ""
    if t is None:
        msg = MIMEText(body + ("\n\n--\n" + footer if footer else ""), "plain", "utf-8")
    elif str(t.get("plain") or "0") == "1" and not template_files(t):
        # plain text only: looks like a personal email, lands in the inbox more often
        msg = MIMEText(email_text(body, t.get("cta_text") or "", (t.get("cta_url") or "").strip(), footer),
                       "plain", "utf-8")
    else:
        cta_text, cta_url = t.get("cta_text") or "", (t.get("cta_url") or "").strip()
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(email_text(body, cta_text, cta_url, footer), "plain", "utf-8"))
        msg.attach(MIMEText(email_html(body, cta_text, cta_url, footer), "html", "utf-8"))
        files = template_files(t)
        if files:
            mixed = MIMEMultipart("mixed")
            mixed.attach(msg)
            for f in files:
                path = os.path.join(ATTACH_DIR, os.path.basename(f["file"]))
                if not os.path.exists(path):
                    raise ValueError("Attachment '%s' is missing. Re-add it in Templates." % f["name"])
                ctype = (mimetypes.guess_type(f["name"])[0] or "application/octet-stream").split("/")
                with open(path, "rb") as fh:
                    part = MIMEApplication(fh.read(), _subtype=ctype[1], Name=f["name"])
                if ctype[0] != "application":
                    part.replace_header("Content-Type", "%s/%s; name=\"%s\"" % (ctype[0], ctype[1], f["name"]))
                part["Content-Disposition"] = 'attachment; filename="%s"' % f["name"].replace('"', "")
                mixed.attach(part)
            msg = mixed
    msg["Subject"] = subject
    msg["From"] = formataddr((s.get("my_name") or "", s["smtp_email"]))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=s["smtp_email"].split("@")[-1])
    # one-click unsubscribe by email, which Gmail/Outlook show as an "Unsubscribe" link
    msg["List-Unsubscribe"] = "<mailto:%s?subject=unsubscribe>" % s["smtp_email"]
    return msg


def preview_lead():
    """A real lead for previews (prefers one with a first name), else a sample."""
    return (q("SELECT * FROM leads WHERE email!='' AND name!='' ORDER BY id LIMIT 1", one=True)
            or q("SELECT * FROM leads WHERE email!='' ORDER BY id LIMIT 1", one=True)
            or {"name": "Alex Smith", "company": "Smith Interiors", "city": "London", "category": "Interior Design"})


def us_whatsapp_ps(lead):
    """US numbers can't get WhatsApp marketing messages, so US leads get a link to message first (then the chat is free)."""
    try:
        import wa, meta
        on = (q("SELECT value FROM settings WHERE key='us_wa_link'", one=True) or {"value": "1"})["value"] == "1"
        p = wa.phone_of(lead) or ""
        us = wa.is_us(p) or re.search(r"\b(USA|United States)\b", lead.get("city") or "")
        num = re.sub(r"\D", "", meta.cfg().get("meta_phone_number") or "") or __import__("brand").wa_number()
        if not on or not us:
            return ""
        return ("\n\nP.S. If WhatsApp is easier, tap here and I'll send you an example of a lead: "
                "https://wa.me/%s?text=%s" % (num, urllib.parse.quote("Show me an example (ref %d)" % lead["id"])))
    except Exception:
        return ""


def send_one(server, s, lead, t, label, followup=False):
    subject = render(t["subject"], lead, s)
    first_id = lead.get("thread_msgid") or ""
    if followup and first_id:  # reply in the same thread as the first email
        subject = "Re: " + (lead.get("thread_subject") or subject)
    body = render(t["body"], lead, s)
    if not followup:
        body += us_whatsapp_ps(lead)
    msg = build_msg(s, lead["email"], subject, body, t)
    if followup and first_id:
        msg["In-Reply-To"] = first_id
        msg["References"] = first_id
    try:
        server.send_message(msg)
    except smtplib.SMTPServerDisconnected:
        server = smtp_connect(s)
        server.send_message(msg)
    after_sending(lambda: log(lead["id"], "email", "Email sent", label), lambda: mark_contacted(lead["id"]),
                  lambda: followup or q("UPDATE leads SET thread_msgid=?, thread_subject=? WHERE id=?",
                                        (msg["Message-ID"], subject, lead["id"]), commit=True))
    return server


def email_job(job_id, ids, template_id, followups):
    """followups: list of {"template_id":..,"days":..} scheduled if the lead doesn't reply."""
    job = jobs[job_id]
    with send_lock:
        s = settings()
        t = q("SELECT * FROM templates WHERE id=?", (template_id,), one=True)
        delay = max(10, int(s.get("email_delay_seconds") or 45))
        limit = email_limit_today(s)
        try:
            server = smtp_connect(s)
        except Exception as e:
            job["error"] = "Couldn't log in to email: %s" % e
            job["finished"] = True
            return
        for i, lid in enumerate(ids):
            if job.get("cancel"):
                job["error"] = "Stopped by you."
                break
            job["done"] = i
            lead = q("SELECT * FROM leads WHERE id=?", (lid,), one=True)
            if send_skip_reason(lead, s):
                job["skipped"] += 1
                continue
            if emails_sent_today() >= limit:
                job["error"] = "Daily limit of %d emails reached. The rest were not sent." % limit
                break
            job["current"] = lead["email"]
            try:
                server = send_one(server, s, lead, t, t["name"])
                job["sent"] += 1
                day = 0
                for f in followups or []:
                    day += int(f.get("days") or 3)
                    q("INSERT INTO scheduled(lead_id,template_id,send_on) VALUES(?,?,?)",
                      (lid, f["template_id"], (date.today() + timedelta(days=day)).strftime("%Y-%m-%d")),
                      commit=True)
            except Exception as e:
                if mailbox_problem(e):   # not this person's fault: they stay on the list and go out later
                    job["error"] = "Your mailbox stopped sending: %s. The rest go out later." % str(e)[:150]
                    break
                job["failed"] += 1
                log(lid, "email", "Email failed", str(e))
            if i < len(ids) - 1:
                for _ in range(delay):
                    if job.get("cancel"):
                        break
                    time.sleep(1)
        try:
            server.quit()
        except Exception:
            pass
    job["done"] = len(ids)
    job["finished"] = True



# ---------------------------------------------------------------- proposals (leads in the Proposal stage)
PROPOSAL_SUBJECT = "Proposal for {company}: Facebook & Instagram lead generation"
PROPOSAL_BODY = """Hi {first_name},

Thank you again for your time. As promised, I've attached my proposal for {company}.

In short:
- {price} a month management fee, no setup fee. Ad spend is paid by you directly to Meta.
- Qualified leads in the first 30 days, or I refund the first month's fee.
- Strategy, ad creatives, lead forms, follow-up, weekly updates and monthly reporting are all included.
- Month to month after the first 30 days, no long contract.

If it looks good, just reply "approved" and I'll send the first invoice and a short access guide, and we can launch within 7 days.

Happy to go through it on a quick call too: {booking_link}

Best,
[[OWNER]]"""


def proposal_list():
    import proposal
    c = proposal.db()
    c.close()
    rows = q("SELECT l.id, l.name, l.company, l.email, l.email_status, l.do_not_contact, l.category, l.city, "
             "l.thread_subject, p.price, p.ad_budget, p.areas, p.goals, p.lead_target, p.contact, "
             "p.company p_company, p.notes, p.status p_status, p.sent_at, p.sent_to "
             "FROM leads l LEFT JOIN proposals p ON p.lead_id=l.id WHERE l.status='Proposal' ORDER BY l.id")
    for r in rows:
        dft = proposal.details(r, {})
        r["d_contact"], r["d_company"], r["d_ad_budget"] = dft["contact"], dft["company"], dft["ad_budget"]
        r["d_goals"] = "\n".join(dft["goals"])
        r["price"] = r["price"] or "1000"
    s = settings()
    return {"leads": rows, "subject": s.get("proposal_subject") or PROPOSAL_SUBJECT,
            "body": s.get("proposal_body") or PROPOSAL_BODY}


def proposal_save(d):
    import proposal
    c = proposal.db()
    lid = int(d["lead_id"])
    c.execute("INSERT OR IGNORE INTO proposals(lead_id) VALUES(?)", (lid,))
    for k in proposal.FIELDS:
        if k in d:
            c.execute("UPDATE proposals SET %s=? WHERE lead_id=?" % k, (str(d[k] or "").strip(), lid))
    c.execute("UPDATE proposals SET updated_at=? WHERE lead_id=?", (now(), lid))
    c.commit()
    c.close()


def proposal_email(lead, det, s, subject, body):
    fill = lambda t: (t or "").replace("{first_name}", det["contact"]).replace("{name}", det["contact"]) \
        .replace("{company}", det["company"]).replace("{price}", det["price"]) \
        .replace("{booking_link}", s.get("calendly_link") or "[[BOOK]]")
    return fill(subject), fill(body)


def proposal_job(job_id, ids, subject, body):
    import proposal
    job = jobs[job_id]
    with send_lock:
        s = settings()
        try:
            server = smtp_connect(s)
        except Exception as e:
            job.update(error="Couldn't log in to email: %s" % e, finished=True)
            return
        for i, lid in enumerate(ids):
            job["done"] = i
            lead = q("SELECT * FROM leads WHERE id=?", (lid,), one=True)
            if not lead or not lead["email"] or lead["do_not_contact"] or lead.get("email_status") == "invalid":
                job["skipped"] += 1
                continue
            job["current"] = lead["email"]
            try:
                path, det = proposal.build_for(lid)
                subj, text = proposal_email(lead, det, s, subject, body)
                if lead.get("thread_msgid") and lead.get("thread_subject"):
                    subj = "Re: " + lead["thread_subject"]
                msg = MIMEMultipart("mixed")
                msg.attach(MIMEText(text, "plain", "utf-8"))
                with open(path, "rb") as fh:
                    part = MIMEApplication(fh.read(), _subtype="pdf", Name=os.path.basename(path))
                part["Content-Disposition"] = 'attachment; filename="%s"' % os.path.basename(path)
                msg.attach(part)
                msg["Subject"] = subj
                msg["From"] = formataddr((s.get("my_name") or "", s["smtp_email"]))
                msg["To"] = lead["email"]
                msg["Date"] = formatdate(localtime=True)
                msg["Message-ID"] = make_msgid(domain=s["smtp_email"].split("@")[-1])
                if lead.get("thread_msgid"):
                    msg["In-Reply-To"] = lead["thread_msgid"]
                    msg["References"] = lead["thread_msgid"]
                try:
                    server.send_message(msg)
                except smtplib.SMTPServerDisconnected:
                    server = smtp_connect(s)
                    server.send_message(msg)
                c = proposal.db()
                c.execute("INSERT OR IGNORE INTO proposals(lead_id) VALUES(?)", (lid,))
                c.execute("UPDATE proposals SET status='sent', sent_at=?, sent_to=? WHERE lead_id=?",
                          (now(), lead["email"], lid))
                c.commit()
                c.close()
                log(lid, "email", "Proposal sent", "%s/month proposal PDF emailed to %s" % (det["price"], lead["email"]))
                mark_contacted(lid)
                job["sent"] += 1
            except Exception as e:
                job["failed"] += 1
                log(lid, "email", "Proposal failed", str(e))
            if i < len(ids) - 1:
                time.sleep(20)
        try:
            server.quit()
        except Exception:
            pass
    job["done"] = len(ids)
    job["finished"] = True


def followup_worker():
    """Every 10 minutes, sends automatic follow-up emails that are due."""
    started = now()
    for _ in range(60):  # after a restart: read the inbox first, so nobody who already replied gets a follow-up
        time.sleep(30)
        st = settings()
        if st.get("inbox_watch_on", "1") != "1" or (st.get("inbox_status", "")[:16] >= started and "inbox checked" in st.get("inbox_status", "")):
            break
    else:
        print("follow-ups: inbox not checked for 30 minutes, not sending until it is", flush=True)
        raise RuntimeError("inbox not checked yet")
    while True:
        try:
            due = q("SELECT * FROM scheduled WHERE state='waiting' AND send_on<=? ORDER BY send_on, id", (today(),))
            if due:  # only leads whose own clock says Mon-Fri, 8am-5pm right now
                due = [r for r in due if localtime.open_now(
                    q("SELECT city, address FROM leads WHERE id=?", (r["lead_id"],), one=True) or {})]
            if due:
                with send_lock:
                    s = settings()
                    limit = email_limit_today(s)
                    delay = max(10, int(s.get("email_delay_seconds") or 45))
                    server = None
                    for row in due:
                        if emails_sent_today() >= limit:
                            break
                        lead = q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True)
                        t = q("SELECT * FROM templates WHERE id=?", (row["template_id"],), one=True)
                        if not lead or not t or send_skip_reason(lead, s) \
                                or lead["status"] not in ("New", "Contacted"):
                            q("UPDATE scheduled SET state='cancelled', detail='Lead replied or stopped' WHERE id=?",
                              (row["id"],), commit=True)
                            continue
                        if q("SELECT 1 FROM activity WHERE lead_id=? AND action='Email sent' AND created_at>=?",
                             (lead["id"], (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")), one=True):
                            continue  # one email per person every 2 days, also when catching up after a stop
                        q("UPDATE scheduled SET state='sending' WHERE id=?", (row["id"],), commit=True)  # never twice, even after a crash
                        try:
                            server = server or smtp_connect(s)
                            server = send_one(server, s, lead, t, "Auto follow-up: " + t["name"], followup=True)
                        except Exception as e:
                            if mailbox_problem(e):   # try everyone again in 10 minutes
                                n = int((re.match(r"try (\d+)", row["detail"] or "") or [0, 0])[1]) + 1
                                dropped = isinstance(e, smtplib.SMTPServerDisconnected)   # could be this one email: 3 tries, then move on
                                q("UPDATE scheduled SET state=?, detail=? WHERE id=?", ("failed" if dropped and n >= 3 else "waiting",
                                  "%s%s" % ("try %d: " % n if dropped else "", str(e)[:280]), row["id"]), commit=True)
                                break
                            q("UPDATE scheduled SET state='failed', detail=? WHERE id=?", (str(e)[:300], row["id"]), commit=True)
                            log(lead["id"], "email", "Email failed", "Follow-up: %s" % str(e)[:250])
                            continue   # only this address is bad: the people behind it still get theirs
                        after_sending(lambda: q("UPDATE scheduled SET state='sent' WHERE id=?", (row["id"],), commit=True))
                        time.sleep(delay)
                    if server:
                        try:
                            server.quit()
                        except Exception:
                            pass
        except Exception:
            traceback.print_exc()
        time.sleep(600)


# ---------------------------------------------------------------- email autopilot
# never save places that aren't businesses buying services, or that sell supplies instead of doing the work
# (added 2026-11-29 after a memorial garden, a garden club and supply shops got emailed)
NOT_TARGET = re.compile(
    r"memorial|monument|cemetery|church|temple|mosque|museum|botanic|arboretum|\bpark\b|public garden|"
    r"community garden|allotment|garden club|clubs?\b|federation|society|association|council|charity|"
    r"foundation|volunteer|\bschool\b|college|university|library|tourist|attraction|landmark|"
    r"suppl(y|ies)|superstore|wholesale|warehouse|merchant|distributor|\bstore\b|\bshop\b|"
    r"garden cent(re|er)|stationery|\btitle|escrow|inspection|"
    r"careers?\b|recruit|hotel|condo|residences?\b|"
    r"dental|dentist|smile|orthodont|clinic|medical|\bmed ?spa|day spa|salon|barber|beauty|"
    r"\blaw\b|lawyers?|attorneys?|legal|solicitors?|abstract agency|loan|mortgage|underwriting|insurance|"
    r"floral|florist|carpets?\b|jet ski|water sports|outdoor swimming pool|student accommodation|"
    r"workspaces|coworking|plant design|interior green|going digital|marketing|business sales|"
    r"dunelm|s.strene grene|ikea", re.I)


AUTOPILOT_DEFAULTS = {"autopilot_on": "0", "autopilot_hour": "10", "autopilot_template": "",
                      "autopilot_fu1": "", "autopilot_fu1_days": "3", "autopilot_fu2": "", "autopilot_fu2_days": "4",
                      "autopilot_fu3": "", "autopilot_fu3_days": "3", "autopilot_fu4": "", "autopilot_fu4_days": "3",
                      "autopilot_fu5": "", "autopilot_fu5_days": "3",
                      "autopilot_last": "", "autopilot_report": ""}


TOUCH_CHANNELS = ("email", "linkedin", "instagram", "facebook", "whatsapp")


LIST_SKIP = ("thread_msgid", "thread_subject", "email_checked_at", "won_at", "profile_url", "address")
WA_CANDS = {"at": 0, "list": []}


def lead_touches(lead_id=None):
    """Where each lead was contacted: {lead_id: {channel: {n, first, last, what, reply, failed}}}.
    n counts messages, comments, likes and connection requests we sent; reply = they wrote back there."""
    sql = ("SELECT lead_id, channel, action, created_at FROM activity WHERE channel IN (%s) AND lead_id IS NOT NULL"
           % ",".join("?" * len(TOUCH_CHANNELS)))
    args = list(TOUCH_CHANNELS)
    if lead_id:
        sql += " AND lead_id=?"
        args.append(lead_id)
    out = {}
    for r in q(sql + " ORDER BY id", args):
        a = (r["action"] or "").lower()
        c = out.setdefault(r["lead_id"], {}).setdefault(r["channel"], {"n": 0, "first": "", "last": "", "what": "",
                                                                         "reply": False, "failed": 0})
        if "reply received" in a and "auto-reply" not in a:
            c["reply"] = True
        elif "failed" in a or "bounced" in a:
            c["failed"] += 1
        elif "auto-reply" in a or "page post" in a or "accepted" in a:
            continue
        else:
            c["n"] += 1
            c["first"] = c["first"] or r["created_at"][:10]
            c["last"] = r["created_at"][:10]
            c["what"] = r["action"]
    return out


def autopilot_settings(s=None):
    s = s or settings()
    return {k: (s.get(k) if s.get(k) is not None else v) for k, v in AUTOPILOT_DEFAULTS.items()}


def _claim_today(force):
    """Atomically mark today's autopilot as started, so it never runs twice in one day (even from two programs)."""
    with db_lock:
        c = db()
        try:
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('autopilot_last','')")
            if force:
                c.execute("UPDATE settings SET value=? WHERE key='autopilot_last'", (today(),))
                n = 1
            else:
                n = c.execute("UPDATE settings SET value=? WHERE key='autopilot_last' AND value<>?",
                              (today(), today())).rowcount
            c.commit()
        finally:
            c.close()
    return n == 1


def is_roofing(l):
    return (l.get("category") or "").strip().lower() == "roofing"


def autopilot_candidates():
    """New leads with an email that were never emailed, newest first (skips non-target places like supply shops)."""
    roof = settings().get("autopilot_template_roof")  # "Roofing" = the homeowner-appointment offer: only with its own emails
    return [l for l in _autopilot_rows() if (l.get("category") or "").strip().lower() in TARGET_NICHES and (roof or not is_roofing(l))
            and not (NOT_TARGET.search(l.get("company") or "") or NOT_TARGET.search(l.get("category") or ""))]


# only these 5 industries are ever emailed by the autopilot (added 2026-12-09: 10 "Local Business" leads slipped through)
TARGET_NICHES = {"interior design", "outdoor living", "airbnb / short-term rental", "real estate", "hvac & roofing", "roofing"}


def _autopilot_rows():
    return q("SELECT * FROM leads l WHERE status='New' AND email<>'' AND COALESCE(do_not_contact,0)=0 "
             "AND NOT EXISTS (SELECT 1 FROM activity a WHERE a.lead_id=l.id AND a.channel='email' "
             "AND a.action IN ('Email sent','Email failed')) ORDER BY created_at DESC, id DESC")


def autopilot_run(force=False, report=print, topup=False):
    """Email today's share of New leads with the chosen first email, and schedule the follow-ups.
    force=True (the 'Run now' button) runs even if it already ran today; the daily limit still applies."""
    s = settings()
    a = autopilot_settings(s)
    if not force and a["autopilot_on"] != "1":
        return None
    tid = int(a["autopilot_template"] or 0)
    t = q("SELECT * FROM templates WHERE id=? AND channel='email'", (tid,), one=True) if tid else None
    if not t:
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('autopilot_report',?)",
          ("%s: not run, choose a first email in Settings → Email autopilot" % today(),), commit=True)
        return None
    if topup:
        if a["autopilot_last"] != today() or not _claim_busy():
            return None
    else:
        if not _claim_today(force) or not _claim_busy():
            return None
    try:
        return _autopilot_send(s, a, tid, report, topup)
    finally:
        _running.clear()
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('autopilot_busy','')", commit=True)


def first_emails_today():
    return q("SELECT COUNT(*) n FROM activity a WHERE a.action='Email sent' AND a.created_at LIKE ? AND NOT EXISTS "
             "(SELECT 1 FROM activity b WHERE b.lead_id=a.lead_id AND b.action='Email sent' AND b.id<a.id)",
             (today() + "%",), one=True)["n"]


def _claim_busy(force=False):
    """Cross-process guard so two autopilot runs never send at the same time."""
    _free_busy()
    ok = _claim_busy_now(force)
    if ok:
        _running.add(1)
    return ok


def _claim_busy_now(force):
    mine = "%s pid%d" % (now(), os.getpid())
    with db_lock:
        c = db()
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('autopilot_busy','')")
        stale = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
        if force:
            c.execute("UPDATE settings SET value=? WHERE key='autopilot_busy'", (mine,))
            n = 1
        else:
            n = c.execute("UPDATE settings SET value=? WHERE key='autopilot_busy' AND (value='' OR value<?)",
                          (mine, stale)).rowcount
        c.commit()
        c.close()
    return n == 1


def _autopilot_send(s, a, tid, report, topup):
    daily_new = int(s.get("autopilot_daily") or 45)
    room = max(0, min(email_limit_today(s) - emails_sent_today(), daily_new - first_emails_today()))
    picked, verified = [], 0
    # verified emails first, then unchecked, then catch-all ones (newest first within each group)
    rank = {"valid": 0, "": 1, None: 1}
    everyone, share, used = autopilot_candidates(), {}, {}
    for l in everyone:
        share[localtime.region(l)] = share.get(localtime.region(l), 0) + 1
    for r in q("SELECT l.city, l.address FROM activity a JOIN leads l ON l.id=a.lead_id WHERE a.action='Email sent' "
               "AND a.detail NOT LIKE 'Auto follow-up%' AND a.created_at LIKE ?", (today() + "%",)):
        used[localtime.region(r)] = used.get(localtime.region(r), 0) + 1
    # people we can greet by name go first within each group
    for lead in sorted((l for l in everyone if localtime.open_now(l)),
                       key=lambda l: (not is_roofing(l), rank.get(l.get("email_status"), 2), not (l.get("name") or "").strip())):
        if len(picked) >= room:
            break
        reg = localtime.region(lead)
        if used.get(reg, 0) >= max(5, round(daily_new * share[reg] / max(1, len(everyone)))):
            continue  # keep room for the other countries, whose day starts later
        if not lead.get("email_status"):  # never checked: check it now so bad addresses aren't sent
            lead["email_status"] = verify_lead(lead["id"]) or ""
            verified += 1
        if not send_skip_reason(lead, s):
            picked.append(lead["id"])
            used[reg] = used.get(reg, 0) + 1
    if topup and not picked:
        return None
    def _fus(suffix):
        out = []
        for i in range(1, 6):
            v = s.get("autopilot_fu%d%s" % (i, suffix)) or ""
            if v and q("SELECT 1 FROM templates WHERE id=? AND channel='email'", (int(v),), one=True):
                out.append({"template_id": int(v), "days": int(a["autopilot_fu%d_days" % i] or 3)})
        return out
    # A/B test (added 2026-12-09): odd lead ids get set B ("50 leads in 30 days") when autopilot_template_b is set
    tid_b = int(s.get("autopilot_template_b") or 0)
    if not (tid_b and q("SELECT 1 FROM templates WHERE id=? AND channel='email'", (tid_b,), one=True)):
        tid_b = 0
    roofers = {l["id"] for l in everyone if is_roofing(l)}
    roof_ids, picked_all = [i for i in picked if i in roofers], picked
    picked = [i for i in picked if i not in roofers]
    groups = [(tid, _fus(""), [i for i in picked if not (tid_b and i % 2)])]
    if roof_ids:
        groups.insert(0, (int(s["autopilot_template_roof"]), _fus("_roof"), roof_ids))
    if tid_b:
        groups.append((tid_b, _fus("_b"), [i for i in picked if i % 2]))
    picked = picked_all
    jid = "autopilot-" + now()
    j = {"total": len(picked), "done": 0, "sent": 0, "skipped": 0, "failed": 0, "finished": False,
         "current": "", "error": ""}
    for g_tid, g_fus, g_ids in groups:
        if not g_ids:
            continue
        sub = jid + "-%d" % g_tid
        jobs[sub] = {"total": len(g_ids), "done": 0, "sent": 0, "skipped": 0, "failed": 0, "finished": False,
                     "current": "", "error": ""}
        email_job(sub, g_ids, g_tid, g_fus)
        for k in ("done", "sent", "skipped", "failed"):
            j[k] += jobs[sub][k]
        j["error"] = j["error"] or jobs[sub]["error"]
    j["finished"] = True
    jobs[jid] = j
    msg = "%s: %ssent %d of %d planned (room left today %d)%s%s" % (
        now(), "top-up: " if topup else "", j["sent"], len(picked), room, ", %d failed" % j["failed"] if j["failed"] else "",
        " - " + j["error"] if j["error"] else "")
    if not picked:
        msg = "%s: nothing to send (%s)" % (now(), "daily limit already used" if room == 0 else
                                             "no New leads with a verified email")
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('autopilot_report',?)", (msg,), commit=True)
    report("Email autopilot: " + msg)
    return j


def autopilot_worker():
    """Checks every 10 minutes; once a day, after the chosen hour, runs the autopilot."""
    time.sleep(60)
    while True:
        try:
            a = autopilot_settings()
            if a["autopilot_on"] == "1" and datetime.now().hour >= int(a["autopilot_hour"] or 10):
                # first run of the day, then top-ups (e.g. after the lead finder adds new leads)
                autopilot_run(topup=a["autopilot_last"] == today())
        except Exception:
            traceback.print_exc()
        time.sleep(600)


# ---------------------------------------------------------------- inbox watch: replies, bookings, bounces
FREE_MAIL_DOMAINS = ("gmail.", "googlemail.", "yahoo.", "hotmail.", "outlook.", "live.", "icloud.", "me.com", "aol.",
                     "msn.", "proton", "gmx.", "mail.com", "ymail.", "btinternet.", "sky.com")
AUTO_REPLY = re.compile(r"^\s*(automatic reply|auto(matic)?[- ]?(reply|response)|out of (the )?office|ooo\b|"
                        r"away from|on (annual )?leave|thank you for (your|contacting)|thanks for (your|contacting)|"
                        r"we('ve| have) received|.*contact details have (been )?(updated|changed)|"
                        r".*(no longer|has left)|.*ticket|.*\[?auto)", re.I)
STOP_WORDS = re.compile(r"\bunsubscribe\b|remove me|take me off|stop emailing|don'?t (email|contact)|do not (email|contact)", re.I)


def _imap_host(s):
    h = (s.get("smtp_host") or "smtp.gmail.com").lower()
    return "imap.gmail.com" if "gmail" in h or "google" in h else h.replace("smtp.", "imap.", 1)


def _msg_text(msg):
    out = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_type() in ("text/plain", "text/html") and not part.get_filename():
            raw = part.get_payload(decode=True) or b""
            try:
                txt = raw.decode(part.get_content_charset() or "utf-8", "ignore")
            except LookupError:   # a made-up alphabet name
                txt = raw.decode("utf-8", "ignore")
            # in plain text <name@company.com> is an address, not a web tag
            out.append(re.sub(r"<[^>]+>", " ", txt) if part.get_content_type() == "text/html" else re.sub(r"<(?![^<>\s]+@)[^>]+>", " ", txt))
    return " ".join(out)


ADDRESS = re.compile(r"[a-z0-9._%+'\-]+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)+")
_inbox_tries = {}


def _strip_quote(text):
    """Only the new part of a reply (drop the quoted original, so our own 'unsubscribe' footer isn't matched)."""
    m = re.search(r"\n\s*On .{5,200}wrote:|\n-{2,}\s*Original Message|\n>|\nFrom:\s", text)
    return text[:m.start()] if m else text


def inbox_check():
    """Reads your inbox (read-only) for replies from leads, Calendly bookings and bounced emails.
    Returns True if the inbox could be checked."""
    import email as emaillib
    import imaplib
    from email.header import decode_header, make_header
    from email.utils import parseaddr
    s = settings()
    if not s.get("smtp_email") or not s.get("smtp_password"):
        return False
    since = (date.today() - timedelta(days=21)).strftime("%d-%b-%Y")
    try:
        m = imaplib.IMAP4_SSL(_imap_host(s), 993, ssl_context=ssl.create_default_context(), timeout=30)
        m.login(s["smtp_email"], s["smtp_password"].replace(" ", ""))
        m.select("INBOX", readonly=True)
        typ, data = m.search(None, '(SINCE "%s")' % since)
        ids = data[0].split()
    except Exception as e:
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('inbox_status',?)",
          ("%s: couldn't read your inbox (%s)" % (now(), e),), commit=True)
        return False
    seen = set(json.loads(s.get("inbox_seen") or "[]"))
    leads = q("SELECT id, email, status, do_not_contact FROM leads WHERE email<>''")
    by_email = {}
    for l in leads:
        for e in re.split(r"[;,\s]+", l["email"].lower()):
            if e:
                by_email[e] = l
    by_domain = {}
    for e, l in by_email.items():
        d = e.split("@")[-1]
        if not d.startswith(FREE_MAIL_DOMAINS):
            by_domain.setdefault(d, l)
    counts = {"replies": 0, "booked": 0, "bounced": 0, "stopped": 0}
    me = s["smtp_email"].lower()
    todo = ids[-400:]
    try:  # ask for the ids of all messages in one go, then download only the ones not seen before
        typ, heads = m.fetch(b",".join(todo), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        known = set()
        for h in heads:
            if isinstance(h, tuple):
                mid = (emaillib.message_from_bytes(h[1]).get("Message-ID") or "").strip()
                if mid and mid in seen:
                    known.add(h[0].split()[0])
        todo = [i for i in todo if i not in known]
    except Exception:
        pass
    cur = {}

    def one(i):
        try:
            typ, d = m.fetch(i, "(BODY.PEEK[])")
            msg = emaillib.message_from_bytes(d[0][1])
        except Exception:
            return
        mid = (msg.get("Message-ID") or i.decode()).strip()
        if mid in seen:
            return
        seen.add(mid)
        cur["mid"] = mid
        sender = parseaddr(msg.get("From") or "")[1].lower()
        try:
            subject = str(make_header(decode_header(msg.get("Subject") or "")))
        except Exception:
            subject = msg.get("Subject") or ""
        if sender == me:
            return
        body = _msg_text(msg)
        found = {x.strip(".'") for x in ADDRESS.findall(body.lower())}
        if "calendly.com" in sender:
            if not re.match(r"\s*(new event|new booking|invitee)", subject, re.I):
                return
            for e, l in by_email.items():
                if e in found and l["status"] not in ("Meeting", "Proposal", "Won"):
                    set_status(l["id"], "Meeting")
                    log(l["id"], "meeting", "Meeting booked (Calendly)", subject[:120])
                    counts["booked"] += 1
            return
        if "mailer-daemon" in sender or "postmaster" in sender or (sender not in by_email and re.search(
                r"delivery status|undeliver|delivery (has )?fail|failure notice|returned mail|mail delivery", subject, re.I)):
            if re.search(r"\bdelay", subject, re.I):
                return    # still trying: not a bounce
            for e, l in by_email.items():
                if e in found:
                    q("UPDATE leads SET email_status='invalid', email_check='Bounced' WHERE id=?", (l["id"],), commit=True)
                    q("UPDATE scheduled SET state='cancelled', detail='Email bounced' WHERE lead_id=? AND state='waiting'",
                      (l["id"],), commit=True)
                    log(l["id"], "email", "Email bounced", subject[:120])
                    counts["bounced"] += 1
            return
        l = by_email.get(sender) or by_domain.get(sender.split("@")[-1])
        if not l:
            return
        new_part = _strip_quote(body)
        if AUTO_REPLY.search(subject) or (msg.get("Auto-Submitted") or "no").lower() != "no" \
                or msg.get("X-Autoreply") or msg.get("X-Autorespond") \
                or (msg.get("Precedence") or "").lower() in ("auto_reply", "bulk", "junk", "list"):
            log(l["id"], "email", "Auto-reply received", subject[:120])  # out-of-office etc.: not a real reply
            return
        import convo
        import funnel
        if funnel.classify(new_part[:600]) == "auto":
            log(l["id"], "email", "Auto-reply received", subject[:120])
            return
        log(l["id"], "email", "Email reply received", subject[:120])
        convo.record_in("email", l["id"], new_part.strip()[:1500] or subject, who=sender, source="email:" + mid)
        if STOP_WORDS.search(new_part):
            q("UPDATE leads SET do_not_contact=1 WHERE id=?", (l["id"],), commit=True)
            set_status(l["id"], "Lost")
            log(l["id"], "system", "Asked not to be contacted", "Marked do-not-contact")
            counts["stopped"] += 1
        elif l["status"] in ("New", "Contacted"):
            set_status(l["id"], "Replied")
            counts["replies"] += 1
    for i in todo:
        cur.clear()
        try:
            one(i)
        except Exception as e:   # one odd email never holds up the others; it gets 3 tries
            mid = cur.get("mid")
            print("inbox: couldn't handle one email: %s" % e, flush=True)
            if mid:
                _inbox_tries[mid] = _inbox_tries.get(mid, 0) + 1
                if _inbox_tries[mid] < 3:
                    seen.discard(mid)
    try:
        m.logout()
    except Exception:
        pass
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('inbox_seen',?)", (json.dumps(sorted(seen)[-3000:]),), commit=True)
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('inbox_status',?)",
      ("%s: inbox checked · %d new replies, %d meetings booked, %d bounced, %d unsubscribed" % (
          now(), counts["replies"], counts["booked"], counts["bounced"], counts["stopped"]),), commit=True)
    return True


def lost_sweep():
    """Contacted leads whose last automatic follow-up went out N+ days ago with no reply -> Lost."""
    days = int(settings().get("autopilot_lost_days") or 3)
    cutoff = (date.today() - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = q("SELECT l.id FROM leads l WHERE l.status='Contacted' "
             "AND EXISTS (SELECT 1 FROM scheduled s WHERE s.lead_id=l.id AND s.state='sent') "
             "AND NOT EXISTS (SELECT 1 FROM scheduled s WHERE s.lead_id=l.id AND s.state='waiting') "
             "AND NOT EXISTS (SELECT 1 FROM activity a WHERE a.lead_id=l.id AND a.action='Email reply received') "
             "AND (SELECT MAX(created_at) FROM activity a WHERE a.lead_id=l.id AND a.action='Email sent') < ?",
             (cutoff,))
    for r in rows:
        set_status(r["id"], "Lost")
        log(r["id"], "system", "No reply", "No reply %d days after the last follow-up" % days)
    return len(rows)


def _calendly(path, token):
    url = path if path.startswith("http") else "https://api.calendly.com" + path
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "User-Agent": UA,
                                               "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def calendly_check():
    """Looks at your Calendly bookings (read-only). A lead who booked moves to Meeting and stays there."""
    import urllib.error
    s = settings()
    token = (s.get("calendly_token") or "").strip()
    if not token:
        return None
    try:
        me = _calendly("/users/me", token)["resource"]
        since = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events = _calendly("/scheduled_events?user=%s&min_start_time=%s&count=100&status=active&sort=start_time:asc"
                           % (urllib.parse.quote(me["uri"], safe=""), since), token)["collection"]
    except urllib.error.HTTPError as e:
        msg = "Calendly token was refused, make a new one" if e.code in (401, 403) else "Calendly error %s" % e.code
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('calendly_status',?)", ("%s: %s" % (now(), msg),), commit=True)
        return None
    except Exception as e:
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('calendly_status',?)",
          ("%s: couldn't reach Calendly (%s)" % (now(), e),), commit=True)
        return None
    by_email = {}
    for l in q("SELECT id, email, status FROM leads WHERE email<>''"):
        for e in re.split(r"[;,\s]+", l["email"].lower()):
            if e:
                by_email[e] = l
    booked = 0
    for ev in events:
        try:
            invitees = _calendly(ev["uri"] + "/invitees?count=50", token)["collection"]
        except Exception:
            continue
        when = (ev.get("start_time") or "")[:16].replace("T", " ")
        for inv in invitees:
            l = by_email.get((inv.get("email") or "").lower())
            if not l:
                continue
            # each booking sets the date once; a date you cleared with Done must not come back
            key = "calendly:%s:%s" % (ev["uri"].rsplit("/", 1)[-1], l["id"])
            seen = q("SELECT mark FROM funnel_state WHERE key=?", (key,), one=True)
            if not seen or seen["mark"] != when:
                q("INSERT OR REPLACE INTO funnel_state(key,until,mark,updated_at) VALUES(?,'',?,?)", (key, when, now()), commit=True)
                if when[:10] >= today() or l["status"] not in ("Meeting", "Proposal", "Won", "Lost"):
                    q("UPDATE leads SET next_follow_up=? WHERE id=?", (when[:10], l["id"]), commit=True)
            if l["status"] not in ("Meeting", "Proposal", "Won"):
                set_status(l["id"], "Meeting")
                log(l["id"], "meeting", "Meeting booked (Calendly)", "%s · %s UTC" % (ev.get("name") or "", when))
                l["status"] = "Meeting"
                booked += 1
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('calendly_status',?)",
      ("%s: connected as %s · %d recent/upcoming bookings checked · %d new meetings" % (
          now(), me.get("email") or me.get("name") or "you", len(events), booked),), commit=True)
    return booked


def inbox_worker():
    """Every 10 minutes: check the inbox, then mark leads Lost that never replied after the last follow-up."""
    time.sleep(30)
    turn = 0
    while True:
        try:
            if turn % 4 == 0:
                calendly_check()
            turn += 1
            if settings().get("inbox_watch_on", "1") == "1" and inbox_check():
                lost_sweep()  # only after a successful inbox check, so a reply is never missed
        except Exception as e:
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('inbox_status',?)",
              ("%s: inbox check error (%s)" % (now(), e),), commit=True)
        time.sleep(180)  # replies are worth most in the first minutes


# ---------------------------------------------------------------- CSV import
COLUMN_HINTS = {
    "email": ["email", "e-mail", "mail"],
    "whatsapp": ["whatsapp"],
    "phone": ["phone", "mobile", "contact number", "tel"],
    "company": ["company", "organization", "organisation", "business", "account"],
    "website": ["website", "site", "domain", "web"],
    "linkedin": ["linkedin"],
    "instagram": ["instagram"],
    "facebook": ["facebook"],
    "profile_url": ["profile", "url"],
    "city": ["city", "location", "town"],
    "address": ["address", "street"],
    "category": ["industry", "category", "type"],
    "notes": ["notes", "note", "comment", "title", "position", "job"],
}


def import_csv(text, source):
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    headers = reader.fieldnames or []
    lower = {h: h.lower().strip() for h in headers}
    first = next((h for h in headers if lower[h] in ("first name", "firstname", "first_name")), None)
    last = next((h for h in headers if lower[h] in ("last name", "lastname", "last_name", "surname")), None)
    full = next((h for h in headers if lower[h] in ("name", "full name", "fullname", "full_name",
                                                    "contact name", "contact")), None)
    used = {x for x in (first, last, full) if x}
    mapping = {}
    for field, hints in COLUMN_HINTS.items():
        for h in headers:
            if h in used or h in mapping.values():
                continue
            if any(hint in lower[h] for hint in hints):
                mapping[field] = h
                break
    added = dup = 0
    for row in reader:
        lead = {f: (row.get(h) or "").strip() for f, h in mapping.items()}
        if full:
            lead["name"] = (row.get(full) or "").strip()
        elif first or last:
            lead["name"] = ("%s %s" % (row.get(first) or "", row.get(last) or "")).strip()
        if not any(lead.get(k) for k in ("name", "company", "email", "phone")):
            continue
        lead["source"] = source or "CSV import"
        if add_lead(lead):
            added += 1
        else:
            dup += 1
    return {"added": added, "duplicates": dup, "mapping": mapping}


# ---------------------------------------------------------------- dashboard
def dashboard():
    leads = q("SELECT status, deal_value, won_at, created_at, next_follow_up FROM leads")
    by_stage = {st: {"count": 0, "value": 0} for st in STAGES}
    for l in leads:
        st = l["status"] if l["status"] in by_stage else "New"
        by_stage[st]["count"] += 1
        by_stage[st]["value"] += l["deal_value"] or 0
    month = today()[:7]
    open_stages = ("Contacted", "Replied", "Meeting", "Proposal")
    t = today()
    return {
        "stages": STAGES, "by_stage": by_stage, "total": len(leads),
        "won_this_month": sum(1 for l in leads if l["status"] == "Won" and (l["won_at"] or "")[:7] == month),
        "won_value_this_month": sum(l["deal_value"] or 0 for l in leads
                                    if l["status"] == "Won" and (l["won_at"] or "")[:7] == month),
        "pipeline_value": sum(l["deal_value"] or 0 for l in leads if l["status"] in open_stages),
        "new_this_week": sum(1 for l in leads
                             if (l["created_at"] or "") >= (date.today() - timedelta(days=7)).strftime("%Y-%m-%d")),
        "followups_due": sum(1 for l in leads if l["next_follow_up"] and l["next_follow_up"] <= t
                             and l["status"] not in ("Won", "Lost")),
        "tasks_due": q("SELECT COUNT(*) n FROM tasks WHERE done=0 AND due!='' AND due<=?", (t,), one=True)["n"],
        "emails_today": emails_sent_today(),
        "scheduled_waiting": q("SELECT COUNT(*) n FROM scheduled WHERE state='waiting'", one=True)["n"],
        "replied_rate": round(100.0 * sum(by_stage[s]["count"] for s in ("Replied", "Meeting", "Proposal", "Won"))
                              / max(1, len(leads) - by_stage["New"]["count"])),
    }


# ---------------------------------------------------------------- $10k/month goal tracker
GOAL_DEFAULTS = {
    "goal_amount": "10000",      # monthly recurring revenue target ($)
    "goal_fee": "1000",          # average monthly management fee per client ($)
    "goal_months": "6",          # months to reach the goal
    "goal_close": "25",          # % of sales calls that become clients
    "goal_book": "30",           # % of replies that book a call
    "goal_reply": "4",           # % of outreach messages that get a reply
    "goal_workdays": "22",       # working days per month
    "goal_habits": json.dumps([
        "Reply to every new reply within 2 hours",
        "Clean up today's autopilot leads (remove bad fits)",
        "Do every follow-up due today (Today page)",
        "Post on LinkedIn: a tip, result or case study",
        "Check client campaigns and send each client an update",
    ]),
}
WEEKDAYS = (0, 1, 2, 3, 4)


def _act_counts(day_prefix):
    rows = q("SELECT channel, action, detail FROM activity WHERE created_at LIKE ?", (day_prefix + "%",))
    c = {"email": 0, "followups": 0, "linkedin": 0, "whatsapp": 0, "social": 0, "calls": 0, "replies": 0, "booked": 0, "won": 0}
    for r in rows:
        a, d = r["action"] or "", r["detail"] or ""
        if a in ("Email sent", "Email sent (outside CRM)"):
            c["followups" if d.startswith("Auto follow-up") else "email"] += 1
        elif a == "LinkedIn message sent":
            c["linkedin"] += 1
        elif a == "WhatsApp sent":
            c["whatsapp"] += 1
        elif a == "LinkedIn connection request":
            c["linkedin"] += 1
        elif (r["channel"] == "social" and a.startswith("Message sent on")) or \
                a in ("Instagram DM sent", "Facebook message sent"):
            c["social"] += 1
        elif r["channel"] in ("call", "meeting"):
            c["calls"] += 1
        elif a == "WhatsApp reply received" or (a == "Stage changed" and d.endswith("→ Replied")):
            c["replies"] += 1
        if a == "Stage changed" and d.endswith("→ Meeting"):
            c["booked"] += 1
        if a == "Stage changed" and d.endswith("→ Won"):
            c["won"] += 1
    c["outreach"] = c["email"] + c["linkedin"] + c["whatsapp"] + c["social"]
    return c



# ---------------- Boost mode: 100 people a day across every channel ----------------
BOOST_DEFAULTS = {"boost_on": "1", "boost_target": "100"}
BOOST_FIRST_TOUCH = {   # first contact with a person, by channel
    "email": ("Email sent", "Email sent (outside CRM)"),
    "linkedin": ("LinkedIn connection request", "LinkedIn message sent"),
    "instagram": ("Instagram DM sent",),
    "facebook": ("Facebook message sent",),
}
BOOST_PLAN = {"email": 40, "linkedin": 25, "instagram": 20, "facebook": 20}
AUTOPILOT_DIR = DATA
BOOST_PILOTS = [  # (channel, label, folder, state file, time)
    ("instagram", "Instagram", "InstagramAutopilot", "", "6:00 PM"),
    ("linkedin", "LinkedIn", "LinkedInAutopilot", "state.json", "6:30 PM"),
    ("facebook", "Facebook", "FacebookAutopilot", "state.json", "7:00 PM"),
    ("replies", "Replies & comments", "SocialInbox", "", "9 AM, 9 PM, 12 AM, 3 AM"),
    ("report", "End-of-day report (no AI)", "Reports", "", "11:50 PM"),
]


def boost_settings(s=None):
    s = s or settings()
    return {k: s.get(k) or v for k, v in BOOST_DEFAULTS.items()}


_left = {"at": 0, "data": None}


def boost_data():
    s = settings()
    b = boost_settings(s)
    t = today()
    target = max(1, int(b["boost_target"] or 100))
    rows = q("SELECT lead_id, channel, action, detail FROM activity WHERE created_at LIKE ?", (t + "%",))
    people, per = set(), {k: set() for k in BOOST_FIRST_TOUCH}
    for r in rows:
        a, d = r["action"] or "", r["detail"] or ""
        for ch, acts in BOOST_FIRST_TOUCH.items():
            if a in acts and not (ch == "email" and d.startswith("Auto follow-up")):
                key = r["lead_id"] or ("x%d" % len(people))
                per[ch].add(key)
                people.add((ch, key) if not r["lead_id"] else key)
        if r["channel"] == "social" and a.startswith("Message sent on"):
            ch = "instagram" if "nstagram" in a else "facebook" if "acebook" in a else "linkedin" if "inked" in a else ""
            if ch:
                per[ch].add(r["lead_id"]); people.add(r["lead_id"])
    plan = {k: round(v * target / 100.0) for k, v in BOOST_PLAN.items()}
    # how many leads each channel still has to work with
    fresh = time.time() - _left["at"] < 600
    catchall = None if fresh else catchall_ok(s)
    left = _left["data"] if fresh else {
        "email": sum(1 for l in autopilot_candidates() if not send_skip_reason(l, s, catchall) or not l.get("email_status")),
        "linkedin": q("SELECT COUNT(*) n FROM leads WHERE linkedin!='' AND do_not_contact=0 AND status IN ('New','Contacted') "
                      "AND id NOT IN (SELECT lead_id FROM activity WHERE channel='linkedin' AND lead_id IS NOT NULL)", one=True)["n"],
        "instagram": q("SELECT COUNT(*) n FROM leads WHERE instagram!='' AND do_not_contact=0 AND status IN ('New','Contacted') "
                       "AND id NOT IN (SELECT lead_id FROM activity WHERE action='Instagram DM sent' AND lead_id IS NOT NULL)", one=True)["n"],
        "facebook": q("SELECT COUNT(*) n FROM leads WHERE facebook!='' AND do_not_contact=0 AND status IN ('New','Contacted') "
                      "AND id NOT IN (SELECT lead_id FROM activity WHERE action='Facebook message sent' AND lead_id IS NOT NULL)", one=True)["n"],
    }
    if left is not _left["data"]:
        _left.update(at=time.time(), data=left)  # slow to count, so it is kept for 10 minutes
    pilots = [{"channel": "email", "label": "Email", "time": datetime(2000, 1, 1, int(s.get("autopilot_hour") or 10)).strftime("%I %p daily").lstrip("0"),
               "on": s.get("autopilot_on", "0") == "1", "paused": "", "drafts_today": None}]
    for ch, label, folder, state, when in BOOST_PILOTS:
        p = {"channel": ch, "label": label, "time": when + ("" if when.startswith("every") else " daily"), "on": True, "paused": "", "drafts_today": False}
        try:
            if state:
                st = json.load(open(os.path.join(AUTOPILOT_DIR, folder, state)))
                if (st.get("paused_until") or "") > datetime.now().strftime("%Y-%m-%d %H:%M"):
                    p["paused"] = "%s (until %s)" % (st.get("pause_reason") or "paused", st["paused_until"])
            f = {"report": os.path.join(folder, t + ".md"), "replies": os.path.join(folder, "log", t + ".jsonl")}.get(ch)
            p["drafts_today"] = os.path.exists(os.path.join(AUTOPILOT_DIR, f or os.path.join(folder, "drafts", t + ".md")))
        except Exception:
            pass
        pilots.append(p)
    hist = []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        n = q("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE created_at LIKE ? AND detail NOT LIKE 'Auto follow-up%%' AND action IN (%s)"
              % ",".join("?" * 6), (d + "%", "Email sent", "Email sent (outside CRM)", "LinkedIn connection request",
                                    "LinkedIn message sent", "Instagram DM sent", "Facebook message sent"), one=True)["n"]
        hist.append({"date": d, "people": n})
    return {"on": b["boost_on"] == "1", "target": target, "reached": len(people),
            "channels": {k: {"done": len(per[k]), "plan": plan[k], "left": left[k]} for k in BOOST_FIRST_TOUCH},
            "pilots": pilots, "history": hist,
            "new_leads_today": q("SELECT COUNT(*) n FROM leads WHERE created_at LIKE ?", (t + "%",), one=True)["n"],
            "replies_today": sum(1 for r in rows if "reply received" in (r["action"] or "").lower()
                                 and "Auto-reply" not in (r["action"] or "")),
            "booked_today": sum(1 for r in rows if (r["action"] or "").startswith("Meeting booked"))}


def goal_data():
    import math
    s = settings()
    g = {k: s.get(k) or v for k, v in GOAL_DEFAULTS.items()}
    num = lambda k: max(0.0001, float(str(g[k]).replace(",", "") or 0))
    goal, fee, months = num("goal_amount"), num("goal_fee"), max(1, num("goal_months"))
    close, book, reply, days = num("goal_close") / 100, num("goal_book") / 100, num("goal_reply") / 100, num("goal_workdays")
    won = q("SELECT deal_value FROM leads WHERE status='Won'")
    mrr = sum((w["deal_value"] or fee) for w in won)
    clients_left = max(0, math.ceil((goal - mrr) / fee))
    per_month = math.ceil(clients_left / months) if clients_left else 0
    calls_m = math.ceil(per_month / close) if per_month else 0
    replies_m = math.ceil(calls_m / book) if calls_m else 0
    touches_m = math.ceil(replies_m / reply) if replies_m else 0
    daily = math.ceil(touches_m / days) if touches_m else 0
    li = min(20, math.ceil(daily * 0.3)) if daily else 0          # LinkedIn: stay under ~100 invites/week
    email_limit = email_limit_today(s)
    em = daily - li
    t = today()
    d0 = date.today()
    week_start = (d0 - timedelta(days=d0.weekday())).strftime("%Y-%m-%d")
    month = t[:7]
    # last 14 days + streak of working days hitting the outreach target
    hist, streak, counting = [], 0, True
    for i in range(0, 60):
        d = d0 - timedelta(days=i)
        c = _act_counts(d.strftime("%Y-%m-%d"))
        if i < 14:
            hist.append({"date": d.strftime("%Y-%m-%d"), "outreach": c["outreach"], "weekday": d.weekday()})
        if d.weekday() not in WEEKDAYS:
            continue
        hit = daily and c["outreach"] >= daily
        if i == 0 and not hit:
            continue  # today isn't over yet
        if counting and hit:
            streak += 1
        elif counting:
            counting = False
    week = {k: 0 for k in ("booked", "calls", "won", "outreach")}
    for i in range(d0.weekday() + 1):
        c = _act_counts((d0 - timedelta(days=i)).strftime("%Y-%m-%d"))
        for k in week:
            week[k] += c[k]
    month_won = q("SELECT COUNT(*) n, COALESCE(SUM(deal_value),0) v FROM leads WHERE status='Won' AND won_at LIKE ?",
                  (month + "%",), one=True)
    pipeline = q("SELECT status, COUNT(*) n FROM leads WHERE status IN ('Replied','Meeting','Proposal') GROUP BY status")
    checks = json.loads(s.get("goal_checks") or "{}")
    return {
        "settings": g, "habits": json.loads(g["goal_habits"]), "checked": checks.get(t, []),
        "mrr": mrr, "clients": len(won), "goal": goal, "fee": fee, "clients_left": clients_left,
        "plan": {"clients_month": per_month, "calls_month": calls_m, "replies_month": replies_m,
                 "touches_month": touches_m, "daily": daily, "daily_email": em, "daily_linkedin": li,
                 "calls_week": math.ceil(calls_m / 4.33) if calls_m else 0, "email_limit": email_limit},
        "today": _act_counts(t), "week": week, "week_start": week_start,
        "due_followups": q("SELECT COUNT(*) n FROM scheduled WHERE state='waiting' AND send_on<=?", (t,), one=True)["n"]
        + q("SELECT COUNT(*) n FROM leads WHERE next_follow_up!='' AND next_follow_up<=? AND status NOT IN ('Won','Lost')",
            (t,), one=True)["n"],
        "new_leads_today": q("SELECT COUNT(*) n FROM leads WHERE created_at LIKE ?", (t + "%",), one=True)["n"],
        "month_won": month_won, "pipeline": {r["status"]: r["n"] for r in pipeline},
        "history": list(reversed(hist)), "streak": streak,
    }


def today_list():
    t = today()
    return {
        "followups": q("SELECT * FROM leads WHERE next_follow_up!='' AND next_follow_up<=? "
                       "AND status NOT IN ('Won','Lost') ORDER BY next_follow_up", (t,)),
        "tasks": q("SELECT t.*, l.name, l.company FROM tasks t LEFT JOIN leads l ON l.id=t.lead_id "
                   "WHERE t.done=0 ORDER BY CASE WHEN t.due='' THEN 1 ELSE 0 END, t.due"),
        "scheduled": q("SELECT s.*, l.name, l.company, l.email, tp.name template FROM scheduled s "
                       "LEFT JOIN leads l ON l.id=s.lead_id LEFT JOIN templates tp ON tp.id=s.template_id "
                       "WHERE s.state='waiting' ORDER BY s.send_on LIMIT 100"),
    }


# ---------------------------------------------------------------- web server
# ---------------------------------------------------------------- phone access (Tailscale + PIN)
TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]
LOGIN_FAILS = {}
TAILSCALE_CLI = ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/usr/local/bin/tailscale",
                 "/opt/homebrew/bin/tailscale"]


def tailscale_ip():
    for cli in TAILSCALE_CLI:
        if os.path.exists(cli):
            try:
                out = subprocess.run([cli, "ip", "-4"], capture_output=True, text=True, timeout=5).stdout.strip()
                if re.fullmatch(r"100\.\d+\.\d+\.\d+", out.splitlines()[0] if out else ""):
                    return out.splitlines()[0]
            except Exception:
                pass
    return ""


def _pin_hash(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200000).hex()


def set_pin(pin):
    salt = secrets.token_hex(16)
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('access_pin_hash',?)", (salt + ":" + _pin_hash(pin, salt),),
      commit=True)
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('session_secret',?)", (secrets.token_hex(32),), commit=True)


def check_pin(pin):
    stored = settings().get("access_pin_hash") or ""
    if ":" not in stored or not pin:
        return False
    salt, h = stored.split(":", 1)
    return hmac.compare_digest(_pin_hash(pin, salt), h)


def session_token():
    s = settings()
    if not s.get("access_pin_hash") or not s.get("session_secret"):
        return ""
    return hmac.new(s["session_secret"].encode(), s["access_pin_hash"].encode(), "sha256").hexdigest()


# ---------------------------------------------------------------- brand (white-label)
BRAND_KEYS = ("brand_name", "brand_short", "brand_color", "brand_color2", "brand_logo", "owner_name", "business_name",
              "business_email", "booking_link", "service", "proof_line", "wa_number", "page_name", "fb_page_id",
              "website", "proof_stats", "case_studies")
SETUP_KEYS = BRAND_KEYS + ("smtp_email", "smtp_password", "smtp_host", "smtp_port", "country_code", "currency",
                           "calendly_link", "calendly_token")


def _hex(c, fallback):
    return c if re.fullmatch(r"#[0-9a-fA-F]{6}", c or "") else fallback


def brand_app(page):
    """app.html with your name, colours and logo (set in More -> Brand & setup or the setup wizard)."""
    b = brand.get()
    name = htmllib.escape(b["brand_name"])
    c1, c2 = _hex(b["brand_color"], "#623cef"), _hex(b["brand_color2"], "#623cef")
    logo = "/logo" if settings().get("brand_logo_data") else b["brand_logo"]
    css = ("<style id='brand'>:root{--accent:%s;--accent2:%s;--accent-soft:color-mix(in srgb,%s 9%%,#fff);--s1:%s}"
           ":root[data-theme=dark]{--accent:color-mix(in srgb,%s 65%%,#fff);--accent2:%s;--accent-soft:color-mix(in srgb,%s 22%%,#171a2b)}%s</style>"
           % (c1, c2, c1, c1, c1, c2, c1,
              (".brand svg{display:none}.brand::before{content:'';width:33px;height:33px;border-radius:8px;background:url(%s) center/contain no-repeat}" % htmllib.escape(logo, True))
              if logo and re.match(r"^(/logo|https://)", logo) else ""))
    page = page.replace("<title>Outreach CRM</title>", "<title>%s</title>" % name, 1)
    page = page.replace("Outreach CRM", name)
    return page.replace("</head>", css + "</head>", 1)


def save_setup(d):
    """First-run wizard and More -> Brand & setup: saves only known keys; secrets left as ******** are kept."""
    for k in SETUP_KEYS:
        if k not in d:
            continue
        v = str(d.get(k) or "").strip()
        if v == "********":
            continue
        if k in ("brand_color", "brand_color2") and v and not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
            raise ValueError("Colours look like #623cef.")
        if k in ("booking_link", "brand_logo", "website") and v and not re.match(r"^https?://", v):
            v = "https://" + v
        q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, v), commit=True)
    if d.get("owner_name"):
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('my_name',?)", (str(d["owner_name"]).strip(),), commit=True)
    if d.get("booking_link") and not d.get("calendly_link"):
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('calendly_link',?)", (settings()["booking_link"],), commit=True)
    logo = str(d.get("logo_data") or "")
    if logo:
        m = re.match(r"^data:(image/(png|jpeg|webp|svg\+xml));base64,([A-Za-z0-9+/=]+)$", logo)
        if not m or len(logo) > 700000:
            raise ValueError("Use a PNG, JPG, WebP or SVG logo under 500 KB.")
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('brand_logo_data',?)", ("%s,%s" % (m.group(1), m.group(3)),), commit=True)
    if d.get("logo_remove"):
        q("DELETE FROM settings WHERE key='brand_logo_data'", commit=True)
    if any(d.get(k) for k in ("meta_token", "meta_app_secret", "meta_app_id", "meta_phone_id", "meta_waba_id")):
        import meta
        meta.save(d)
    if d.get("finish"):
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('setup_done','1')", commit=True)


def brand_setup_page():
    with open(os.path.join(HERE, "setup.html"), encoding="utf-8") as f:
        return f.read()


def setup_code():
    """One-time code that proves you own the server, before any PIN exists. Printed at start and kept in setup_code.txt."""
    code = os.environ.get("CRM_SETUP_CODE") or settings().get("setup_code") or ""
    if not code:
        code = secrets.token_hex(4)
        q("INSERT OR REPLACE INTO settings(key,value) VALUES('setup_code',?)", (code,), commit=True)
    return code


def login_page(error="", pin_set=True):
    body = ('<form method="post" action="/login"><input name="pin" type="password" inputmode="numeric" '
            'autocomplete="current-password" placeholder="PIN" autofocus required>'
            '<button>Open CRM</button></form>' if pin_set else
            '<p>First visit: enter the setup code from the server log (or the file setup_code.txt), '
            'then choose the PIN you will use from now on.</p><form method="post" action="/login">'
            '<input name="code" placeholder="Setup code" autocomplete="off" required autofocus>'
            '<input name="pin" type="password" placeholder="New PIN (6+ characters)" autocomplete="new-password" required>'
            '<button>Save PIN and open</button></form>')
    title = htmllib.escape(brand.get()["brand_name"])
    return ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
            "initial-scale=1'><title>%s</title><style>body{font:16px -apple-system,sans-serif;"
            "background:#12151b;color:#e6e8ec;display:flex;align-items:center;justify-content:center;height:100vh;"
            "margin:0}div{width:min(320px,90vw)}input,button{width:100%%;font-size:18px;padding:12px;margin:6px 0;"
            "border-radius:10px;border:1px solid #2a2f3a;background:#1a1e26;color:#e6e8ec}button{background:#5b8cff;"
            "border:0;color:#fff}p.e{color:#ef6b61}</style></head><body><div><h2>%s</h2>%s%s</div>"
            "</body></html>" % (title, title, "<p class='e'>%s</p>" % htmllib.escape(error) if error else "", body))


PUBLIC_FILES = {"/sw.js": ("sw.js", "text/javascript"), "/manifest.json": ("manifest.json", "application/manifest+json"),
                "/icon.png": ("icon.png", "image/png")}


class Handler(BaseHTTPRequestHandler):
    def out(self, code, body=b""):
        import meta
        return meta.Hook.out(self, code, body)

    def page(self, code, body, go=""):
        import meta
        return meta.Hook.page(self, code, body, go)

    # the server is ~300 ms away: reuse connections, compress, and don't resend unchanged data (2026-12-13)
    protocol_version = "HTTP/1.1"
    timeout = 120  # drop idle connections

    def log_message(self, *a):
        pass

    def send(self, data, code=200, ctype="application/json", headers=None):
        if isinstance(data, bytes):
            body = data
        else:
            body = (json.dumps(data) if ctype == "application/json" else data)
            if "[[" in body:   # brand placeholders in drafts and pages -> your values
                body = brand.sign_json(body) if ctype == "application/json" else brand.sign(body)
            body = body.encode()
        headers = dict(headers or {})
        cache = headers.pop("Cache-Control", "no-store")
        if self.command == "GET" and code == 200:
            etag = '"%s"' % hashlib.sha1(body).hexdigest()
            headers["ETag"] = etag
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                return
        if len(body) > 1000 and "gzip" in (self.headers.get("Accept-Encoding") or "") \
                and ("json" in ctype or ctype.startswith("text/")):
            body = gzip.compress(body, 5)
            headers["Content-Encoding"] = "gzip"
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Vary", "Accept-Encoding")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "ignore") if n else "{}"
        try:
            return json.loads(raw)
        except Exception:
            return {}

    # ---- who may connect: this Mac, or your own devices over Tailscale (with the phone PIN)
    def socket_ip(self):
        ip = self.client_address[0]
        return ip[7:] if ip.startswith("::ffff:") else ip

    def via_https(self):
        """Came through `tailscale serve` (the secure https address). It runs on this machine, so it looks local:
        never treat it as local. It is a Tailscale device and needs the PIN like any other."""
        return self.socket_ip() in ("127.0.0.1", "::1") and bool(
            self.headers.get("X-Forwarded-For") or self.headers.get("X-Forwarded-Host")
            or self.headers.get("Tailscale-User-Login")
            or (self.headers.get("Host") or "").split(":")[0].endswith(".ts.net"))

    def client_ip(self):
        if self.via_https():
            return (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip() or "0.0.0.0"
        return self.socket_ip()

    def local_only(self):
        """True for requests from this Mac itself (also blocks other sites pretending to be the CRM)."""
        return not self.via_https() and self.client_ip() in ("127.0.0.1", "::1") and \
            (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def from_tailnet(self):
        """A device that may sign in with the PIN: your Tailscale devices, or anyone when CRM_REMOTE=1 (VPS / Docker)."""
        if os.environ.get("CRM_REMOTE") == "1":
            return True
        try:
            ip = ipaddress.ip_address(self.client_ip())
        except ValueError:
            return False
        return any(ip in n for n in TAILNET)

    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def allowed(self):
        """Mac: always. Tailscale device: only with a valid PIN session. Anything else (e.g. Wi-Fi): never."""
        if self.local_only():
            return True
        if not self.from_tailnet():
            return False
        tok = session_token()
        return bool(tok) and hmac.compare_digest(self.cookie("crm_session"), tok)

    def public_path(self):
        """CRM_SINGLE_PORT=1 (Railway, Render): public form pages, post pictures and the Meta webhook share the app's port."""
        if os.environ.get("CRM_SINGLE_PORT") != "1":
            return False
        import meta
        p = urllib.parse.urlparse(self.path).path
        return p.startswith("/f/") or p.startswith("/m/") or p == meta.HOOK_PATH

    def do_GET(self):
        """A page asking for something that isn't there gets an error message, never a dropped connection."""
        try:
            return self.do_get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self.send({"error": str(e)[:300] or type(e).__name__}, 400)
            except Exception:
                pass

    def do_get(self):
        u = urllib.parse.urlparse(self.path)
        if self.public_path():
            import meta
            return meta.Hook.do_GET(self)
        if u.path == "/manifest.json":   # app name, colour and icon come from your brand settings
            return self.send(brand.manifest(), ctype="application/json", headers={"Cache-Control": "no-cache"})
        if u.path == "/logo" and settings().get("brand_logo_data"):
            mime, _, b64 = settings()["brand_logo_data"].partition(",")
            return self.send(base64.b64decode(b64), ctype=mime or "image/png", headers={"Cache-Control": "no-cache"})
        if u.path in PUBLIC_FILES and (self.from_tailnet() or self.local_only()):  # app icon and name: nothing private
            name, ctype = PUBLIC_FILES[u.path]
            with open(os.path.join(HERE, name), "rb") as f:
                return self.send(f.read(), ctype=ctype, headers={"Cache-Control": "no-cache"})
        if not self.allowed():
            if self.from_tailnet() and u.path in ("/", "/login"):
                return self.send(login_page(pin_set=bool(settings().get("access_pin_hash"))), ctype="text/html")
            return self.send({"error": "forbidden"}, 403)
        p = urllib.parse.parse_qs(u.query)
        arg = lambda k: (p.get(k) or [""])[0]
        if u.path == "/":
            if settings().get("setup_done") != "1" and arg("skip_setup") != "1":
                return self.send(brand_setup_page(), ctype="text/html", headers={"Cache-Control": "no-store"})
            with open(os.path.join(HERE, "app.html"), "rb") as f:
                return self.send(brand_app(f.read().decode("utf-8")), ctype="text/html", headers={"Cache-Control": "private, no-cache"})
        if u.path == "/api/leads":
            rows = q("SELECT * FROM leads ORDER BY id DESC")
            touch = lead_touches()
            if arg("c") == "1" and rows:
                # the app's list: names only once, no fields the list never shows (opening a lead loads all of it)
                cols = [k for k in rows[0] if k not in LIST_SKIP] + ["touch"]
                cut = {"notes": 160, "email_check": 100}
                return self.send({"_cols": cols, "rows": [[
                    (r[k][:cut[k]] if k in cut and isinstance(r[k], str) else r[k]) if k != "touch" else touch.get(r["id"], {})
                    for k in cols] for r in rows]})
            for r in rows:
                r["touch"] = touch.get(r["id"], {})
            return self.send(rows)
        if u.path == "/api/lead":
            lid = arg("id")
            import videos
            return self.send({
                "video": videos.slug_of(lid),
                "lead": q("SELECT * FROM leads WHERE id=?", (lid,), one=True),
                "touch": lead_touches(int(lid)).get(int(lid), {}) if str(lid).isdigit() else {},
                "activity": q("SELECT * FROM activity WHERE lead_id=? ORDER BY id DESC", (lid,)),
                "tasks": q("SELECT * FROM tasks WHERE lead_id=? ORDER BY done, due", (lid,)),
                "scheduled": q("SELECT s.*, t.name template FROM scheduled s LEFT JOIN templates t "
                               "ON t.id=s.template_id WHERE lead_id=? ORDER BY send_on", (lid,)),
            })
        if u.path == "/api/videos":
            import videos
            return self.send(videos.listing())
        if u.path == "/api/videos/file":
            import videos
            return videos.serve(self, arg("s"), arg("k") or "mp4", arg("dl") == "1")
        if u.path == "/api/remote":
            ts = tailscale_ip()
            return self.send({"pin_set": bool(settings().get("access_pin_hash")), "tailscale_ip": ts,
                              "url": ("http://%s:%d" % (ts, PORT)) if ts else "", "on_mac": self.local_only()})
        if u.path == "/api/templates":
            return self.send(q("SELECT * FROM templates ORDER BY channel, id"))
        if u.path == "/api/setup":
            st = settings()
            return self.send({"brand": brand.get(), "has_logo": bool(st.get("brand_logo_data")),
                              "values": {k: ("********" if k in ("smtp_password", "calendly_token") and st.get(k) else st.get(k) or "")
                                         for k in SETUP_KEYS},
                              "meta_set": bool(st.get("meta_token")), "setup_done": st.get("setup_done") == "1"})
        if u.path == "/api/settings":
            s = settings()
            s.pop("access_pin_hash", None)
            s.pop("session_secret", None)
            for k in ("meta_token", "meta_app_secret", "meta_verify", "zernio_api_key", "smtp_password", "calendly_token", "google_places_key", "here_api_key", "tomtom_api_key",
                      "serper_api_key", "tavily_api_key", "brave_api_key"):
                s[k] = "********" if s.get(k) else ""
            return self.send(s)
        if u.path == "/api/dashboard":
            return self.send(dashboard())
        if u.path == "/api/warmup":
            warmup.init(q, settings)
            return self.send(warmup.stats())
        if u.path == "/api/autopilot":
            s = settings()
            c = autopilot_candidates()
            return self.send({"limit_today": email_limit_today(s), "sent_today": emails_sent_today(),
                              "waiting": len(c), "verified": sum(1 for l in c if l.get("email_status") == "valid"),
                              "unchecked": sum(1 for l in c if not l.get("email_status"))})
        if u.path == "/api/sending":
            s = settings()
            return self.send({"limit_today": email_limit_today(s), "sent_today": emails_sent_today(),
                              "warmup_on": s.get("warmup_on", "1") == "1", "verified_only": s.get("verified_only", "1") == "1",
                              "max": int(s.get("daily_email_limit") or 50)})
        if u.path == "/api/goal":
            return self.send(goal_data())
        if u.path == "/api/social":
            import social
            return self.send(social.status())
        if u.path == "/api/mail":
            import mail
            try:
                return self.send(mail.listing(arg("folder") or "inbox", (arg("q") or "")[:80]))
            except Exception as e:
                return self.send({"error": "Couldn't open your mailbox: %s" % str(e)[:200]})
        if u.path == "/api/mail/read":
            import mail
            try:
                return self.send(mail.read(arg("folder") or "inbox", arg("uid")))
            except Exception as e:
                return self.send({"error": str(e)[:200]})
        if u.path == "/api/mail/compose":
            import mail
            return self.send(mail.compose_for(arg("lead"), arg("template") or None))
        if u.path == "/api/results":
            import results
            try:
                days = max(0, min(3650, int(arg("days") or 30)))
            except ValueError:
                days = 30
            return self.send(results.build(days))
        if u.path == "/api/posts":
            import posts
            return self.send(posts.overview())
        if u.path == "/api/forms":
            import forms
            return self.send(forms.overview())
        if u.path == "/api/forms/subs":
            import forms
            return self.send(forms.subs(arg("id")))
        if u.path == "/api/inbox":
            import inbox
            return self.send(inbox.listing())
        if u.path == "/api/inbox/thread":
            import inbox
            return self.send(inbox.thread(arg("key")))
        if u.path == "/api/workflows":
            import workflows
            return self.send(workflows.overview())
        if u.path == "/api/workflows/runs":
            import workflows
            return self.send(workflows.runs(arg("id")))
        if u.path == "/api/showup":
            import showup
            return self.send(showup.for_lead(arg("lead")))
        if u.path == "/api/linkedin/today":
            import lilist
            return self.send(lilist.today())
        if u.path == "/api/home":
            import updates
            return self.send(updates.home())
        if u.path == "/api/boost":
            return self.send(boost_data())
        if u.path == "/api/funnel":
            import funnel
            return self.send({"stats": funnel.stats(), "queue": funnel.queue()})
        if u.path == "/api/chats":
            import convo
            c = convo.db()
            c.commit()
            c.close()
            st = arg("status")
            rows = q("SELECT t.*, l.company, l.name, l.status lead_status, "
                     "(SELECT COUNT(*) FROM messages m WHERE m.thread_key=t.key) n, "
                     "(SELECT direction FROM messages m WHERE m.thread_key=t.key ORDER BY id DESC LIMIT 1) last_dir "
                     "FROM threads t LEFT JOIN leads l ON l.id=t.lead_id %s ORDER BY t.updated_at DESC LIMIT 300"
                     % ("WHERE t.status=?" if st else ""), (st,) if st else ())
            counts = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM threads GROUP BY status")}
            return self.send({"threads": rows, "counts": counts})
        if u.path == "/api/chat":
            import convo
            c = convo.db()
            t = c.execute("SELECT * FROM threads WHERE key=?", (arg("key"),)).fetchone()
            out = convo.show(c, t, 200) if t else {}
            c.commit()
            c.close()
            return self.send(out)
        if u.path == "/api/report":
            import make_report
            d = arg("date") or today()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                d = today()
            rp = os.path.join(make_report.REPORTS, d + ".md")
            saved = os.path.exists(rp)
            # recent days are always rebuilt from the live data (a snapshot saved mid-day undercounts),
            # and the saved copy is refreshed; older days show the saved copy
            if not saved or d >= (date.today() - timedelta(days=2)).strftime("%Y-%m-%d"):
                text = make_report.build(d)
                if d < today():
                    make_report.save(d, text)
                    saved = True
            else:
                text = open(rp, encoding="utf-8").read()
            dates = sorted({today()} | {f[:-3] for f in os.listdir(make_report.REPORTS) if f.endswith(".md")}
                           if os.path.isdir(make_report.REPORTS) else {today()}, reverse=True)[:30]
            return self.send({"date": d, "final": saved, "text": text, "dates": dates})
        if u.path == "/api/proposals":
            return self.send(proposal_list())
        if u.path == "/api/proposal/pdf":
            import proposal
            path, det = proposal.build_for(int(arg("id")))
            with open(path, "rb") as f:
                return self.send(f.read(), ctype="application/pdf", headers={
                    "Content-Disposition": 'inline; filename="%s"' % os.path.basename(path)})
        if u.path.startswith("/api/wa/") or u.path == "/api/push":
            import meta
            import wa
            import push
            try:
                if u.path == "/api/wa/chats":
                    return self.send(wa.chats())
                if u.path == "/api/wa/chat":
                    return self.send(wa.chat(arg("id")))
                if u.path == "/api/wa/meta":
                    return self.send(meta.status())
                if u.path == "/api/wa/templates":
                    return self.send(wa.templates())
                if u.path == "/api/wa/ring":
                    return self.send(dict(meta.ring_now(), v=int(os.path.getmtime(os.path.join(HERE, "app.html"))), calls=meta.on() and meta.cfg()["meta_calls"] == "1"))
                if u.path == "/api/wa/maycall":
                    p = re.sub(r"[^A-Za-z0-9.]", "", arg("phone"))
                    c = q("SELECT name, last_in_at FROM wa_chats WHERE phone=? ORDER BY last_at DESC LIMIT 1", (p,), one=True) or {}
                    return self.send(dict(meta.may_call(p) if meta.on() else {"call": False, "ask": False}, phone=p, window=wa.window_open(c.get("last_in_at")),
                                          who=((wa.lead_for_phone(p) or {}).get("company") if p.isdigit() else "") or c.get("name") or "+" + p))
                if u.path == "/api/wa/call":
                    return self.send(meta.ring_get(arg("id")))
                if u.path == "/api/wa/media":
                    data, kind = meta.media(arg("id"))
                    safe = kind in ("image/jpeg", "image/png", "image/webp", "audio/ogg", "audio/mpeg", "audio/mp4", "audio/aac",
                                    "video/mp4", "application/pdf")
                    return self.send(data, ctype=kind if safe else "application/octet-stream", headers={
                        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
                        "Content-Disposition": "inline" if safe else "attachment"})
                if u.path == "/api/wa/calls":
                    return self.send(wa.calls_status())
                if u.path == "/api/wa/broadcast":
                    a = wa.audience(arg("cat") or "", arg("status") or "New")
                    return self.send(dict(a, templates=wa.broadcast_templates(), sent_today=wa.sent_today(),
                                          cats=[r["category"] for r in q("SELECT category, COUNT(*) n FROM leads WHERE category<>'' GROUP BY 1 ORDER BY 2 DESC")]))
                if u.path == "/api/wa/quick":
                    import flows
                    return self.send(flows.quick(arg("phone")))
                if u.path == "/api/wa/results":
                    import flows
                    return self.send(flows.results())
                if u.path == "/api/push":
                    return self.send(dict(push.status(), key=push.public_key() if push.ready() else "", updates_on=(settings().get("updates_on") or "1") == "1"))
            except Exception as e:
                return self.send({"error": str(e)[:300]}, 400)
        if u.path == "/api/wa":
            import wa
            wa.db_init()
            c = wa.cfg()
            out = {k: v for k, v in c.items() if k != "zernio_api_key"}
            out["key_set"] = bool(c["zernio_api_key"])
            st = settings()
            out.update(status=st.get("wa_status") or "", last_run=st.get("wa_last_run") or "",
                       sent_today=wa.sent_today(), sent_total=q("SELECT COUNT(*) n FROM activity WHERE action='WhatsApp sent'", one=True)["n"],
                       replies=q("SELECT COUNT(*) n FROM activity WHERE action='WhatsApp reply received'", one=True)["n"])
            if time.time() - WA_CANDS["at"] > 300:   # finding who is next takes a few seconds; once per 5 minutes is enough
                WA_CANDS.update(at=time.time(), list=wa.candidates(500))
            cands = WA_CANDS["list"]
            out["candidates_total"] = len(cands)
            out["candidates"] = [{"id": l["id"], "company": l["company"] or l["name"], "category": l["category"],
                                  "city": l["city"], "wa": l["wa"]} for l in cands[:int(c["wa_daily"] or 20)]]
            out["template_status"] = ""
            if c["zernio_api_key"]:
                try:
                    out["template_status"] = wa.template_status()
                except Exception as e:
                    out["template_status"] = "error: %s" % str(e)[:150]
            return self.send(out)
        if u.path == "/api/today":
            return self.send(today_list())
        if u.path == "/api/activity":
            return self.send(q("SELECT a.*, l.name, l.company FROM activity a LEFT JOIN leads l "
                               "ON l.id=a.lead_id ORDER BY a.id DESC LIMIT 300"))
        if u.path == "/api/job":
            return self.send(jobs.get(arg("id"), {}))
        if u.path == "/api/export":
            out = io.StringIO()
            w = csv.writer(out)
            cols = ["id"] + LEAD_FIELDS + ["created_at", "last_contacted", "won_at"]
            w.writerow(cols)
            for r in q("SELECT * FROM leads ORDER BY id"):
                w.writerow([r[c] for c in cols])
            return self.send(out.getvalue(), ctype="text/csv",
                             headers={"Content-Disposition": "attachment; filename=leads.csv"})
        self.send({"error": "not found"}, 404)

    def login(self):
        ip, now_t = self.client_ip(), time.time()
        fails = [t for t in LOGIN_FAILS.get(ip, []) if now_t - t < 900]
        if len(fails) >= 5:
            return self.send(login_page(error="Too many wrong PINs. Wait 15 minutes."), ctype="text/html")
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(min(n, 2000)).decode("utf-8", "ignore"))
        pin = (form.get("pin") or [""])[0].strip()
        if not settings().get("access_pin_hash"):   # first visit on a server: the setup code proves it's the owner
            code = (form.get("code") or [""])[0].strip()
            if not code or not hmac.compare_digest(code, setup_code()):
                LOGIN_FAILS[ip] = fails + [now_t]
                return self.send(login_page(error="Wrong setup code. Look in the server log or setup_code.txt.", pin_set=False), ctype="text/html")
            if len(pin) < 6:
                return self.send(login_page(error="Choose a PIN of at least 6 characters.", pin_set=False), ctype="text/html")
            set_pin(pin)
        if check_pin(pin):
            LOGIN_FAILS.pop(ip, None)
            return self.send(b"", code=303, ctype="text/html", headers={
                "Location": "/", "Set-Cookie": "crm_session=%s; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict%s"
                % (session_token(), "; Secure" if self.via_https() or self.headers.get("X-Forwarded-Proto") == "https" else "")})
        LOGIN_FAILS[ip] = fails + [now_t]
        return self.send(login_page(error="Wrong PIN. %d tries left." % (4 - len(fails))), ctype="text/html")

    def do_POST(self):
        if self.public_path():
            import meta
            return meta.Hook.do_POST(self)
        if urllib.parse.urlparse(self.path).path == "/login" and self.from_tailnet():
            self.close_connection = True
            return self.login()
        if not self.allowed() or self.headers.get("X-CRM") != "1":
            self.close_connection = True  # the request body was not read
            return self.send({"error": "forbidden"}, 403)
        try:
            return self.route(urllib.parse.urlparse(self.path).path, self.body())
        except Exception as e:
            return self.send({"error": str(e)}, 400)

    def route(self, path, d):
        ok = lambda **kw: self.send(dict(ok=True, **kw))
        if path == "/api/leads/save":
            if d.get("id"):
                old = q("SELECT * FROM leads WHERE id=?", (d["id"],), one=True)
                status = d.pop("status", None)
                vals = clean_lead(d)
                if old and "email" in vals and (vals["email"] or "").strip().lower() != (old["email"] or "").strip().lower():
                    q("UPDATE leads SET email_status='', email_check='' WHERE id=?", (d["id"],), commit=True)
                if vals:
                    q("UPDATE leads SET %s WHERE id=?" % ",".join("%s=?" % f for f in vals),
                      list(vals.values()) + [d["id"]], commit=True)
                if status:
                    set_status(d["id"], status)
                if old and "notes" in vals and vals["notes"] != old["notes"]:
                    log(d["id"], "note", "Notes updated", "")
                return ok()
            rid = add_lead(d)
            if rid:
                log(rid, "system", "Lead added", d.get("source") or "Manual")
            return self.send({"ok": bool(rid), "id": rid, "error": None if rid else "This lead already exists."})
        if path == "/api/leads/add_many":
            new_ids = []
            for l in d.get("leads", []):
                rid = add_lead(l)
                if rid:
                    new_ids.append(rid)
                    log(rid, "system", "Lead added", l.get("source", ""))
            out = {"added": len(new_ids), "duplicates": len(d.get("leads", [])) - len(new_ids)}
            crawl_ids = [i for i in new_ids if q("SELECT website FROM leads WHERE id=?", (i,), one=True)["website"]]
            if d.get("crawl") and crawl_ids:
                jid = str(int(time.time() * 1000))
                jobs[jid] = {"total": len(crawl_ids), "done": 0, "found": 0, "finished": False, "current": ""}
                threading.Thread(target=enrich_job, args=(jid, crawl_ids), daemon=True).start()
                out["job"] = jid
            return self.send(out)
        if path == "/api/leads/delete":
            for i in d.get("ids", []):
                for t in ("leads WHERE id", "activity WHERE lead_id", "tasks WHERE lead_id", "scheduled WHERE lead_id"):
                    q("DELETE FROM %s=?" % t, (i,), commit=True)
            return ok()
        if path == "/api/leads/status":
            for i in d.get("ids", []):
                set_status(i, d["status"])
            return ok()
        if path == "/api/leads/followup":
            for i in d.get("ids", []):
                q("UPDATE leads SET next_follow_up=? WHERE id=?", (d.get("date", ""), i), commit=True)
            return ok()
        if path == "/api/note":
            log(d["lead_id"], d.get("channel") or "note", d.get("action") or "Note", d.get("text", ""))
            if d.get("channel") in ("call", "meeting"):
                mark_contacted(d["lead_id"])
            return ok()
        if path == "/api/tasks/save":
            if d.get("id"):
                q("UPDATE tasks SET title=?, due=?, done=? WHERE id=?",
                  (d["title"], d.get("due", ""), 1 if d.get("done") else 0, d["id"]), commit=True)
                if d.get("done") and d.get("lead_id"):
                    log(d["lead_id"], "task", "Task done", d["title"])
            else:
                q("INSERT INTO tasks(lead_id,title,due,created_at) VALUES(?,?,?,?)",
                  (d.get("lead_id") or None, d["title"], d.get("due", ""), now()), commit=True)
            return ok()
        if path == "/api/tasks/done":
            t = q("SELECT * FROM tasks WHERE id=?", (d["id"],), one=True)
            if t:
                q("UPDATE tasks SET done=1 WHERE id=?", (d["id"],), commit=True)
                if t["lead_id"]:
                    log(t["lead_id"], "task", "Task done", t["title"])
            return ok()
        if path == "/api/tasks/delete":
            q("DELETE FROM tasks WHERE id=?", (d["id"],), commit=True)
            return ok()
        if path == "/api/scheduled/cancel":
            q("UPDATE scheduled SET state='cancelled', detail='Cancelled by you' WHERE id=?", (d["id"],), commit=True)
            return ok()
        if path == "/api/search":
            st = settings()
            keys = {"google": st.get("google_places_key", ""), "here": st.get("here_api_key", ""),
                    "tomtom": st.get("tomtom_api_key", "")}
            results, notes = sources.search(d.get("keyword", ""), d.get("city", ""),
                                            d.get("sources") or ["osm", "google", "here", "tomtom"], keys)
            return self.send({"results": results, "notes": notes})
        if path == "/api/websearch":
            st = settings()
            keys = {"serper": st.get("serper_api_key", ""), "tavily": st.get("tavily_api_key", ""),
                    "brave": st.get("brave_api_key", "")}
            if not any(keys.values()):
                raise ValueError("Add a free search key in Settings first (Serper or Tavily, no card needed).")
            if not d.get("keyword", "").strip() or not d.get("location", "").strip():
                raise ValueError("Type who you're looking for and where.")
            jid = str(int(time.time() * 1000))
            jobs[jid] = {"finished": False, "results": [], "notes": [], "phase": "Starting"}
            max_leads = max(5, min(150, int(d.get("max_leads") or 40)))

            def go():
                try:
                    webfinder.run(jobs[jid], d["keyword"], d["location"], d.get("titles", ""),
                                  d.get("mode", "companies"), max_leads, keys, st.get("country_code", ""))
                except Exception as e:
                    jobs[jid]["notes"].append("Stopped: %s" % e)
                    jobs[jid]["finished"] = True
            threading.Thread(target=go, daemon=True).start()
            return self.send({"job": jid})
        if path == "/api/email/verify":
            ids = [i for i in d["ids"] if (q("SELECT email FROM leads WHERE id=?", (i,), one=True) or {}).get("email")]
            jid = str(int(time.time() * 1000))
            jobs[jid] = {"total": len(ids), "done": 0, "valid": 0, "risky": 0, "invalid": 0, "unknown": 0,
                         "finished": not ids}
            threading.Thread(target=verify_job, args=(jid, ids), daemon=True).start()
            return self.send({"job": jid, "total": len(ids)})
        if path == "/api/enrich":
            jid = str(int(time.time() * 1000))
            jobs[jid] = {"total": len(d["ids"]), "done": 0, "found": 0, "finished": False, "current": ""}
            threading.Thread(target=enrich_job, args=(jid, d["ids"]), daemon=True).start()
            return self.send({"job": jid})
        if path == "/api/import":
            return self.send(import_csv(d.get("csv", ""), d.get("source", "")))
        if path == "/api/templates/save":
            vals = (d["name"], d["channel"], d.get("subject", ""), d["body"], d.get("cta_text", ""),
                    (d.get("cta_url") or "").strip(), json.dumps(d.get("attachments") or []),
                    "1" if d.get("plain") else "0")
            if d.get("id"):
                q("UPDATE templates SET name=?,channel=?,subject=?,body=?,cta_text=?,cta_url=?,attachments=?,plain=? "
                  "WHERE id=?", vals + (d["id"],), commit=True)
                return ok(id=d["id"])
            return ok(id=q("INSERT INTO templates(name,channel,subject,body,cta_text,cta_url,attachments,plain) "
                           "VALUES(?,?,?,?,?,?,?,?)", vals, commit=True))
        if path == "/api/attachments/upload":
            return ok(file=save_attachment(d.get("name", ""), d.get("data", "")))
        if path in ("/api/templates/draft_preview", "/api/templates/test"):
            # d = the template as it is in the editor right now (saved or not)
            s = settings()
            t = {"cta_text": d.get("cta_text", ""), "cta_url": d.get("cta_url", ""),
                 "attachments": json.dumps(d.get("attachments") or []), "plain": "1" if d.get("plain") else "0"}
            lead = preview_lead()
            subj, body = render(d.get("subject", ""), lead, s), render(d.get("body", ""), lead, s)
            if path.endswith("test"):
                server = smtp_connect(s)
                server.send_message(build_msg(s, s["smtp_email"], "[TEST] " + subj, body, t))
                server.quit()
                return ok(to=s["smtp_email"])
            footer = s.get("email_footer") or ""
            html = (plain_preview(email_text(body, t["cta_text"], t["cta_url"], footer)) if t["plain"] == "1"
                    else email_html(body, t["cta_text"], t["cta_url"], footer))
            return self.send({"subject": subj, "lead": lead.get("name") or lead.get("company") or "", "html": html})
        if path == "/api/templates/delete":
            q("DELETE FROM templates WHERE id=?", (d["id"],), commit=True)
            return ok()
        if path == "/api/setup":   # first-run wizard and More -> Brand & setup
            save_setup(d)
            return ok(brand=brand.get())
        if path == "/api/setup/test_email":
            s = dict(settings(), **{k: v for k, v in d.items() if k.startswith("smtp_") and v and v != "********"})
            smtp_connect(s).quit()
            return ok()
        if path == "/api/settings":
            for k, v in d.items():
                if v == "********" or k in ("access_pin_hash", "session_secret", "setup_code", "brand_logo_data"):
                    continue
                q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)), commit=True)
            return ok()
        if path == "/api/calendly/test":
            n = calendly_check()
            st = settings().get("calendly_status") or ""
            if n is None:
                raise ValueError(st.split(": ", 1)[-1] or "Add your Calendly token first.")
            return ok(status=st)
        if path == "/api/autopilot/run":
            if not autopilot_settings()["autopilot_template"]:
                raise ValueError("Choose the first email template and save first.")
            threading.Thread(target=autopilot_run, kwargs={"force": True}, daemon=True).start()
            return ok()
        if path == "/api/email/test":
            s = settings()
            server = smtp_connect(s)
            server.send_message(build_msg(s, s["smtp_email"], "Outreach CRM test",
                                          "Your email is connected. You're ready to send."))
            server.quit()
            return ok()
        if path == "/api/email/send":
            jid = str(int(time.time() * 1000))
            jobs[jid] = {"total": len(d["ids"]), "done": 0, "sent": 0, "failed": 0, "skipped": 0,
                         "finished": False, "current": "", "error": ""}
            threading.Thread(target=email_job, args=(jid, d["ids"], d["template_id"], d.get("followups", [])),
                             daemon=True).start()
            return self.send({"job": jid})
        if path == "/api/job/cancel":
            if d.get("id") in jobs:
                jobs[d["id"]]["cancel"] = True
            return ok()
        if path == "/api/preview":
            s = settings()
            lead = q("SELECT * FROM leads WHERE id=?", (d["lead_id"],), one=True) or {}
            t = q("SELECT * FROM templates WHERE id=?", (d["template_id"],), one=True) or {}
            body = render(t.get("body"), lead, s)
            return self.send({"subject": render(t.get("subject"), lead, s), "body": body,
                              "html": ((plain_preview(email_text(body, t.get("cta_text", ""), t.get("cta_url", ""),
                                                                 s.get("email_footer") or ""))
                                        if str(t.get("plain") or "0") == "1" else
                                        email_html(body, t.get("cta_text", ""), t.get("cta_url", ""),
                                                   s.get("email_footer") or "")) if t.get("channel") == "email" else ""),
                              "skip": send_skip_reason(lead, s) if lead else "",
                              "attachments": [f["name"] for f in template_files(t)],
                              "phone": wa_number(lead.get("whatsapp") or lead.get("phone", ""), s.get("country_code", ""),
                                                 "%s %s" % (lead.get("city") or "", lead.get("address") or ""))})
        if path == "/api/remote/pin":
            if not self.local_only():
                raise ValueError("Change the phone PIN on your computer, not from your phone.")
            pin = str(d.get("pin") or "").strip()
            if not re.fullmatch(r"\d{6,12}", pin):
                raise ValueError("Use 6 to 12 digits for the PIN.")
            set_pin(pin)
            return ok()
        if path == "/api/warmup/account/add":
            warmup.init(q, settings)
            prov = (d.get("provider") or "gmail").lower()
            if prov not in warmup.PRESETS:
                raise ValueError("Choose Gmail, Yahoo, iCloud, Zoho or AOL. (Outlook.com no longer allows app passwords.)")
            email = (d.get("email") or "").strip().lower()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email):
                raise ValueError("Enter a valid email address.")
            if email == (settings().get("smtp_email") or "").lower():
                raise ValueError("That's your sending inbox. Add your OTHER inboxes here.")
            sh, sp, ih, ip = warmup.PRESETS[prov]
            acc = {"email": email, "name": (d.get("name") or "").strip(), "app_password": (d.get("app_password") or "").strip(),
                   "smtp_host": sh, "smtp_port": sp, "imap_host": ih, "imap_port": ip}
            problem = warmup.test_account(acc)
            if problem:
                raise ValueError(problem)
            q("INSERT OR REPLACE INTO warmup_accounts(email,name,app_password,provider,smtp_host,smtp_port,imap_host,"
              "imap_port,status,last_error,created_at) VALUES(?,?,?,?,?,?,?,?,'active','',?)",
              (email, acc["name"], acc["app_password"], prov, sh, sp, ih, ip, now()), commit=True)
            return ok()
        if path == "/api/warmup/account/remove":
            q("DELETE FROM warmup_accounts WHERE id=?", (d["id"],), commit=True)
            return ok()
        if path == "/api/warmup/account/retry":
            acc = q("SELECT * FROM warmup_accounts WHERE id=?", (d["id"],), one=True)
            problem = warmup.test_account(acc) if acc else "Not found"
            q("UPDATE warmup_accounts SET status=?, last_error=? WHERE id=?",
              ("error" if problem else "active", problem, d["id"]), commit=True)
            if problem:
                raise ValueError(problem)
            return ok()
        if path == "/api/warmup/test_main":
            problem = warmup.test_account(warmup.main_account())
            if problem:
                raise ValueError("Your sending inbox: " + problem)
            return ok()
        if path == "/api/warmup/settings":
            for k in ("wu_enabled", "wu_from", "wu_step", "wu_max", "wu_start"):
                if k in d:
                    q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(d[k])), commit=True)
            if d.get("wu_enabled") == "1" and not settings().get("wu_start"):
                q("INSERT OR REPLACE INTO settings(key,value) VALUES('wu_start',?)", (today(),), commit=True)
            return ok()
        if path == "/api/warmup/run":
            warmup.init(q, settings)
            threading.Thread(target=warmup.tick, daemon=True).start()
            return ok()
        if path == "/api/proposal/save":
            proposal_save(d)
            return ok()
        if path == "/api/proposal/email":
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('proposal_subject',?)", (d.get("subject") or "",), commit=True)
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('proposal_body',?)", (d.get("body") or "",), commit=True)
            return ok()
        if path == "/api/proposal/preview_email":
            import proposal
            lead = q("SELECT * FROM leads WHERE id=?", (int(d["id"]),), one=True)
            det = proposal.details(lead, q("SELECT * FROM proposals WHERE lead_id=?", (lead["id"],), one=True))
            s = settings()
            subj, text = proposal_email(lead, det, s, d.get("subject") or PROPOSAL_SUBJECT, d.get("body") or PROPOSAL_BODY)
            if lead.get("thread_msgid") and lead.get("thread_subject"):
                subj = "Re: " + lead["thread_subject"]
            return self.send({"to": lead["email"], "subject": subj, "body": text})
        if path == "/api/proposal/send":
            ids = [int(i) for i in d.get("ids") or []]
            if not ids:
                raise ValueError("Choose at least one client.")
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('proposal_subject',?)", (d.get("subject") or PROPOSAL_SUBJECT,), commit=True)
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('proposal_body',?)", (d.get("body") or PROPOSAL_BODY,), commit=True)
            jid = str(int(time.time() * 1000))
            jobs[jid] = {"total": len(ids), "done": 0, "sent": 0, "failed": 0, "skipped": 0,
                         "finished": False, "current": "", "error": ""}
            threading.Thread(target=proposal_job, args=(jid, ids, d.get("subject") or PROPOSAL_SUBJECT,
                                                         d.get("body") or PROPOSAL_BODY), daemon=True).start()
            return self.send({"job": jid})
        if path == "/api/wa/settings":
            for k in ("wa_on", "wa_daily", "wa_hour", "wa_template", "wa_lang", "wa_account", "zernio_api_key", "wa_owner"):
                if k in d and d[k] != "********":
                    q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(d[k]).strip()), commit=True)
            return ok()
        if path == "/api/wa/poll":
            import wa
            return ok(new=wa.poll())
        if path == "/api/wa/send":
            import wa
            wa.reply_chat(d.get("id") or "", d.get("text") or "", reply_to=d.get("reply_to") or "")
            return ok()
        if path == "/api/wa/file":
            import wa, base64
            raw = base64.b64decode((d.get("data") or "").split(",")[-1] or b"", validate=False)
            wa.send_file(d.get("id") or "", raw, d.get("mime") or "", (d.get("name") or "")[:200], d.get("caption") or "",
                         d.get("reply_to") or "")
            return ok()
        if path == "/api/wa/react":
            import wa
            wa.react(d.get("id") or "", d.get("msg") or "", d.get("emoji") or "")
            return ok()
        if path == "/api/wa/fix":
            import wa
            wa.correct(d.get("id") or "", d.get("msg") or "", d.get("text") or "")
            return ok()
        if path == "/api/wa/form":
            import wa, waform
            row = q("SELECT * FROM wa_chats WHERE conversation_id=?", (d.get("id") or "",), one=True)
            lead = row and row["lead_id"] and q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True)
            if not lead:
                raise ValueError("Link this chat to a lead first.")
            if not waform.ready():
                raise ValueError("The WhatsApp form isn't live yet.")
            if not waform.send_form(dict(lead), row["phone"], what="booking form (by you)"):
                raise ValueError("WhatsApp only allows this within 24 hours of their last message.")
            return ok()
        if path == "/api/wa/typing":
            import wa
            return ok(shown=wa.seen(d.get("id") or "", typing=True))
        if path == "/api/wa/bulk":
            import wa
            return self.send(wa.bulk(d.get("ids") or [], template=d.get("template") or ""))
        if path == "/api/wa/new":
            import wa
            return ok(id=wa.start_chat(str(d.get("phone") or ""), d.get("lead_id"), d.get("template") or "", d.get("params") or [],
                                       d.get("text") or ""))
        if path == "/api/wa/call":
            import meta
            meta.call_action(d.get("id") or "", d.get("action") or "", d.get("sdp") or "")
            return ok()
        if path == "/api/wa/dial":
            import meta
            p = re.sub(r"[^A-Za-z0-9.]", "", str(d.get("phone") or ""))
            try:
                cid = meta.dial(p, d.get("sdp") or "")
            except Exception as e:
                print("call back to ...%s failed: %s" % (p[-4:], e), flush=True)
                raise
            print("call back to ...%s started" % p[-4:], flush=True)
            return ok(id=cid)
        if path == "/api/wa/calllog":
            print("call back screen: %s" % re.sub(r"\s+", " ", str(d.get("msg") or ""))[:300], flush=True)
            return ok()
        if path == "/api/wa/askcall":
            import meta
            meta.ask_to_call(re.sub(r"[^A-Za-z0-9.]", "", str(d.get("phone") or "")))
            return ok()
        if path == "/api/wa/calldebug":
            import meta
            meta.call_debug(d.get("id") or "", d.get("info") or {})
            return ok()
        if path == "/api/wa/meta":
            import meta
            if d.get("do") == "off":
                meta.disconnect()
                return ok()
            meta.save(d)
            return ok(**(meta.connect() if d.get("do") == "connect" else {}))
        if path == "/api/wa/read":
            import wa
            wa.read(d.get("id") or "")
            return ok()
        if path == "/api/wa/calls":
            import wa
            wa.calls_set(bool(d.get("on")), d.get("forward") or "")
            return ok()
        if path == "/api/push/subscribe":
            import push
            push.subscribe(d.get("sub") or {}, d.get("device") or "")
            return ok()
        if path == "/api/push/test" and d.get("later"):
            import push
            t = threading.Timer(10, push.send_now, ("📞 Locked phone test", "You can see alerts while your phone is locked.", "#whatsapp", "locktest"))
            t.daemon = True
            t.start()
            return ok()
        if path == "/api/push/test":
            import push
            return ok(sent=push.send_now("Outreach CRM", "Notifications work. New WhatsApp messages will show up here.", "#whatsapp", "test"))
        if path == "/api/wa/reply":
            import wa
            wa.reply(int(d["lead_id"]), d["text"], sender="owner")
            return ok()
        if path == "/api/funnel/send":
            import funnel
            funnel.send(d.get("key") or "", d.get("text") or "")
            return ok()
        if path == "/api/updates/settings":
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('updates_on',?)", ("1" if d.get("on") else "0",), commit=True)
            return ok()
        if path == "/api/social/settings":
            import social
            social.put("soc_auto", "1" if d.get("on") else "0")
            return ok()
        if path == "/api/social/connect":
            import social
            return ok(**social.connect(d.get("platform"), d.get("token")))
        if path == "/api/social/off":
            import social
            social.disconnect("instagram" if d.get("platform") == "instagram" else "facebook")
            return ok()
        if path == "/api/mail/reply":
            import mail
            mail.reply(d.get("folder") or "inbox", d["uid"], d.get("text") or "")
            return ok()
        if path == "/api/mail/send":
            import mail
            mail.send(d.get("to"), d.get("subject"), d.get("text"), d.get("lead_id"))
            return ok()
        if path.startswith("/api/posts/"):
            import posts
            act = path.rsplit("/", 1)[-1]
            if act == "save":
                return ok(id=posts.save(d.get("post") or {}))
            if act == "now":
                pid = posts.post_now(d.get("post") or {})
                r = q("SELECT status, results FROM posts WHERE id=?", (pid,), one=True)
                return ok(id=pid, status=r["status"], results=json.loads(r["results"] or "{}"))
            if act == "upload":
                return ok(url=posts.upload(d.get("data") or ""))
            if act == "delete":
                posts.delete(d["id"])
                return ok()
            if act == "linkedin_done":
                posts.linkedin_done(d["id"])
                return ok()
        if path.startswith("/api/forms/"):
            import forms
            act = path.rsplit("/", 1)[-1]
            if act == "save":
                return ok(id=forms.save(d.get("form") or {}))
            if act == "starter":
                return ok(id=forms.save(dict(forms.TEMPLATE)))
            if act == "toggle":
                forms.toggle(d["id"], d.get("on"))
                return ok()
            if act == "delete":
                forms.delete(d["id"])
                return ok()
        if path == "/api/inbox/reply":
            import inbox
            inbox.reply(d.get("key") or "", d.get("text") or "")
            return ok()
        if path == "/api/inbox/sent":
            import inbox
            inbox.mark_sent(d.get("key") or "", (d.get("text") or "")[:2000])
            return ok()
        if path.startswith("/api/workflows/"):
            import workflows
            act = path.rsplit("/", 1)[-1]
            if act == "save":
                return ok(id=workflows.save(d.get("wf") or {}))
            if act == "recipe":
                r = dict(workflows.RECIPES[int(d["i"])])
                return ok(id=workflows.save(r))
            if act == "toggle":
                workflows.toggle(d["id"], d.get("on"))
                return ok()
            if act == "delete":
                workflows.delete(d["id"])
                return ok()
            if act == "enroll":
                return self.send(workflows.enroll(d["id"], d.get("ids") or []))
            if act == "stop":
                workflows.stop_run(d["run_id"])
                return ok()
        if path == "/api/showup/mark":
            import showup
            showup.mark(d["invitee"], bool(d.get("came")), "marked in the CRM")
            return ok()
        if path == "/api/linkedin/answer":
            import lilist
            return self.send(lilist.answer(d["lead_id"], (d.get("text") or "").strip()[:2000]))
        if path == "/api/linkedin/do":
            import lilist
            lilist.do(d["lead_id"], d.get("action"), d.get("text") or "")
            return ok()
        if path == "/api/updates/now":
            import updates
            h = datetime.now().hour
            updates.tell("📊 Where things stand", updates.summary(h if h in (9, 22) else 13), "#home", "summary", person=True)
            return ok()
        if path == "/api/funnel/done":
            import funnel
            funnel.done(d.get("key") or "", d.get("action") or "", d.get("mark") or "", d.get("days") or 0)
            return ok()
        if path == "/api/funnel/auto":
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('auto_reply_on',?)", ("1" if d.get("on") else "0",), commit=True)
            return ok()
        if path == "/api/chat/status":
            import convo
            if d.get("status") not in convo.STATUSES:
                return self.send({"error": "bad status"})
            q("UPDATE threads SET status=?, updated_at=? WHERE key=?", (d["status"], now(), d.get("key", "")), commit=True)
            return ok()
        if path == "/api/boost/settings":
            for k, v in d.items():
                if k in BOOST_DEFAULTS:
                    q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)), commit=True)
            return ok()
        if path == "/api/goal/settings":
            for k, v in d.items():
                if k in GOAL_DEFAULTS:
                    q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                      (k, json.dumps(v) if isinstance(v, list) else str(v)), commit=True)
            return ok()
        if path == "/api/goal/check":
            checks = json.loads(settings().get("goal_checks") or "{}")
            day = checks.setdefault(today(), [])
            if d.get("done") and d["item"] not in day:
                day.append(d["item"])
            elif not d.get("done") and d["item"] in day:
                day.remove(d["item"])
            checks = {k: v for k, v in checks.items() if k >= (date.today() - timedelta(days=90)).strftime("%Y-%m-%d")}
            q("INSERT OR REPLACE INTO settings(key,value) VALUES('goal_checks',?)", (json.dumps(checks),), commit=True)
            return ok()
        if path == "/api/linkedin/opened":
            note = "connection note" in (d.get("template") or "").lower()   # a note goes with a request; a company page can't get either
            prof = d.get("profile") or (q("SELECT linkedin FROM leads WHERE id=?", (d["lead_id"],), one=True) or {}).get("linkedin") or ""
            if "/in/" in prof:
                log(d["lead_id"], "linkedin", "LinkedIn connection request" if note else "LinkedIn message sent", "with a note" if note else d.get("template", ""))
            if d.get("profile"):
                q("UPDATE leads SET linkedin=? WHERE id=?", (d["profile"].strip(), d["lead_id"]), commit=True)
            mark_contacted(d["lead_id"])
            return ok()
        if path == "/api/videos/mark":
            import videos
            videos.mark(d["lead_id"], d.get("ch"), bool(d.get("on")))
            return self.send(videos.listing())
        if path == "/api/social/sent":
            where = (d.get("platform") or "social media").strip()[:30]
            log(d["lead_id"], "social", "Message sent on " + where, d.get("template", ""))
            mark_contacted(d["lead_id"])
            return ok()
        if path == "/api/whatsapp/opened":
            log(d["lead_id"], "whatsapp", "WhatsApp sent", d.get("template", ""))
            mark_contacted(d["lead_id"])
            return ok()
        self.send({"error": "not found"}, 404)


if __name__ == "__main__":
    init_db()
    after_restart()
    threading.Thread(target=keep(followup_worker), daemon=True).start()
    threading.Thread(target=keep(autopilot_worker), daemon=True).start()
    import wa
    threading.Thread(target=keep(wa.worker), daemon=True).start()  # WhatsApp via Zernio: reply watcher + daily send
    import funnel
    funnel.init()
    import updates
    updates.start()
    import social
    social.start()
    import flows
    flows.start()
    import showup
    showup.start()
    import workflows
    workflows.start()
    import forms
    forms.init()
    import posts
    posts.after_restart()
    posts.start()
    threading.Thread(target=keep(funnel.worker), daemon=True).start()  # reply desk: alerts, free times, owner names
    threading.Thread(target=keep(inbox_worker), daemon=True).start()  # replies, Calendly bookings, bounces, no-reply → Lost  # daily email autopilot (off until turned on)
    warmup.init(q, settings)
    threading.Thread(target=keep(warmup.worker), daemon=True).start()  # free inbox warm-up (runs every 5 min)
    # listen on all networks so your phone can reach it over Tailscale; every request is still checked:
    # this Mac always, Tailscale devices only with the PIN, anything else (e.g. your Wi-Fi) is refused
    server = ThreadingHTTPServer((os.environ.get("CRM_BIND") or "0.0.0.0", PORT), Handler)
    url = "http://127.0.0.1:%d" % PORT
    print("\n  %s is running at %s" % (brand.get()["brand_name"], url))
    print("  Keep this window open while you use it. Close it to stop the CRM.\n")
    if os.environ.get("CRM_REMOTE") == "1" and not settings().get("access_pin_hash"):
        code = setup_code()
        with open(os.path.join(os.path.dirname(DB_PATH), "setup_code.txt"), "w") as f:
            f.write(code + "\n")
        print("  First visit from another device: setup code %s (also in setup_code.txt)\n" % code, flush=True)
    ts = tailscale_ip()
    if ts:
        print("  On your phone (Tailscale on):  http://%s:%d\n" % (ts, PORT))
    if os.environ.get("CRM_NO_BROWSER") != "1":
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
