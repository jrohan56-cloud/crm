#!/usr/bin/env python3
"""Booked calls that actually happen: confirmation, reminders, a heads-up for you, and a polite way back after a no-show.

For every active booking in your Calendly (each step once, nothing after a cancel or reschedule):
  right after booking   email "you're booked" + WhatsApp call_booking_confirmed (Confirm / Change the time)
  day before            email with one thing already prepared (only if booked 30+ hours ahead)
  2 hours before        WhatsApp call_reminder + short email with the joining link
  10 minutes before     your phone: who it is and a link to the lead
  5 minutes after start your phone: did they come? (They came / No-show in the lead)
  no-show               at once: WhatsApp missed_scheduled_call + email with a new time; next day: one idea; day 3: last note
Recovery stops when they book again, reply, or the lead moves on.
"""
import json
import re
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import crm
import funnel
import localtime

BOOK = funnel.BOOK
_cache = {"at": 0}


def on():
    return crm.settings().get("showup_on", "1") == "1"


def init():
    crm.q("""CREATE TABLE IF NOT EXISTS showup (invitee TEXT PRIMARY KEY, event TEXT, lead_id INTEGER, email TEXT, name TEXT,
             phone TEXT DEFAULT '', start TEXT, booked TEXT, tz TEXT, reschedule TEXT DEFAULT '', cancel TEXT DEFAULT '',
             join_url TEXT DEFAULT '', active INTEGER DEFAULT 1, result TEXT DEFAULT '', result_at TEXT DEFAULT '',
             confirmed INTEGER DEFAULT 0, seen TEXT DEFAULT '')""", commit=True)


def utcnow():
    return datetime.now(timezone.utc)


def iso(s):
    if not s:
        return None
    d = datetime.fromisoformat(s.strip().replace("Z", "+00:00").replace(" ", "T"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def once(key):
    if funnel.state("su:" + key):
        return False
    funnel.set_state("su:" + key, mark="1")
    return True


# ------------------------------------------------------------------ bookings from Calendly
def digits(s):
    d = re.sub(r"\D", "", s or "")
    return d if 8 <= len(d) <= 15 else ""


def fetch():
    """Upcoming and recent bookings into the showup table. Cancelled or moved ones become inactive."""
    token = (crm.settings().get("calendly_token") or "").strip()
    if not token:
        return 0
    me = crm._calendly("/users/me", token)["resource"]["uri"]
    f = "%Y-%m-%dT%H:%M:%SZ"
    a, b = utcnow() - timedelta(days=4), utcnow() + timedelta(days=21)
    evs = crm._calendly("/scheduled_events?user=%s&min_start_time=%s&max_start_time=%s&count=100&status=active" % (
        urllib.parse.quote(me, safe=""), a.strftime(f), b.strftime(f)), token)["collection"]
    live = set()
    for ev in evs:
        for inv in crm._calendly(ev["uri"] + "/invitees?count=50", token)["collection"]:
            if inv.get("status") != "active":
                continue
            key = inv["uri"].rsplit("/", 1)[-1]
            live.add(key)
            email = (inv.get("email") or "").lower().strip()
            phone = digits(inv.get("text_reminder_number"))
            for qa in inv.get("questions_and_answers") or []:
                phone = phone or (digits(qa.get("answer")) if re.search(r"phone|whatsapp|mobile|number", qa.get("question") or "", re.I) else "")
            lead = None
            for l in crm.q("SELECT * FROM leads WHERE email<>'' AND lower(email) LIKE ?", ("%" + email + "%",)) if email else []:
                if email in re.split(r"[;,\s]+", l["email"].lower()):
                    lead = l
                    break
            if not lead and email:
                lid = crm.add_lead({"name": inv.get("name") or "", "company": "", "email": email, "phone": ("+" + phone) if phone else "",
                                    "status": "Meeting", "source": "Calendly"})
                lead = crm.q("SELECT * FROM leads WHERE id=?", (lid,), one=True) if lid else None
                if lead:
                    crm.log(lead["id"], "meeting", "Meeting booked (Calendly)", "new person: %s" % (inv.get("name") or email))
            if lead and not phone:
                import wa
                phone = wa.phone_of(lead) or ""
            loc = ev.get("location") or {}
            crm.q("""INSERT INTO showup(invitee,event,lead_id,email,name,phone,start,booked,tz,reschedule,cancel,join_url,active)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)
                     ON CONFLICT(invitee) DO UPDATE SET start=excluded.start, phone=CASE WHEN excluded.phone<>'' THEN excluded.phone ELSE phone END,
                       lead_id=COALESCE(excluded.lead_id, lead_id), join_url=excluded.join_url, active=1""",
                  (key, ev["uri"], lead["id"] if lead else None, email, inv.get("name") or "", phone, ev["start_time"],
                   inv.get("created_at") or "", inv.get("timezone") or (localtime.tz_of(lead) if lead else "UTC"),
                   inv.get("reschedule_url") or BOOK, inv.get("cancel_url") or "", loc.get("join_url") or loc.get("location") or ""),
                  commit=True)
            if inv.get("no_show") and not crm.q("SELECT result FROM showup WHERE invitee=?", (key,), one=True)["result"]:
                mark(key, False, "marked no-show in Calendly")
    # bookings that vanished (cancelled or moved) stop getting messages
    for r in crm.q("SELECT invitee, start FROM showup WHERE active=1"):
        if r["invitee"] not in live and iso(r["start"]) > a:
            crm.q("UPDATE showup SET active=0 WHERE invitee=?", (r["invitee"],), commit=True)
    return len(live)


# ------------------------------------------------------------------ texts
def when(r, with_tz=True):
    try:
        t = iso(r["start"]).astimezone(ZoneInfo(r["tz"] or "UTC"))
    except Exception:
        t = iso(r["start"])
    s = t.strftime("%A ") + str(t.day) + t.strftime(" %B at ") + t.strftime("%I:%M %p").lstrip("0")
    return s + (" (your time)" if with_tz else "")


def lead_of(r):
    return dict(crm.q("SELECT * FROM leads WHERE id=?", (r["lead_id"],), one=True) or {}) if r["lead_id"] else {}


def first(r):
    l = lead_of(r)
    return funnel._first(l) if l.get("name") else (r["name"] or "").split(" ")[0]


def hi(r):
    f = first(r)
    return "Hi %s," % f if f else "Hi,"


def idea(l):
    town = (l.get("city") or "").split(",")[0].strip() or "your area"
    return (crm.niche_text(crm.IDEA, l) or "a short video of one real project, shown only to people near {town}, with a 3-question form").replace("{town}", town)


def mail(r, kind):
    l = lead_of(r)
    co = crm.clean_company(l.get("company")) or "your business"
    roof = bool(l) and crm.is_roofing(l)
    what = "booked roof inspections" if roof else "enquiries"
    t = {
        "confirm": ("Booked: %s" % when(r, False),
                    "%s\n\nThanks for booking. You're down for %s.\n\nIn 15 minutes I'll cover:\n"
                    "1. Where more %s for %s could come from on Facebook and Instagram\n2. The first ad I'd run: %s\n"
                    "3. What it would cost, and how we'd judge it after 30 days\n\n"
                    "Could you reply YES so I know the time still works? If it doesn't, pick another here: %s\n\n[[OWNER]]"
                    % (hi(r), when(r), what, co, idea(l), r["reschedule"])),
        "daybefore": ("Tomorrow: %s" % when(r, False),
                      "%s\n\nLooking forward to tomorrow, %s.\n\nI've already looked at what %s is running on Facebook and Instagram, "
                      "so we can go straight to what I'd change.\n\nIf something has come up, move it here: %s\n\n[[OWNER]]"
                      % (hi(r), when(r), co, r["reschedule"])),
        "2h": ("In 2 hours: our call",
               "%s\n\nSee you at %s.%s\n\n[[OWNER]]" % (hi(r), when(r), (" Join here: %s" % r["join_url"]) if r["join_url"].startswith("http") else
                                                     " The joining details are in your calendar invite.")),
        "ns0": ("Sorry we missed each other",
                "%s\n\nLooks like we missed each other today, no problem at all. Things come up.\n\n"
                "Pick any time that suits you this week and I'll bring the plan for %s: %s\n\n[[OWNER]]" % (hi(r), co, r["reschedule"] or BOOK)),
        "ns1": ("One idea for %s" % co,
                "%s\n\nIn case it's useful even without a call: the first thing I'd try for %s is %s.\n\n"
                "If you'd like the full plan, here's my calendar: %s\n\n[[OWNER]]" % (hi(r), co, idea(l), BOOK)),
        "ns2": ("Close this for now?",
                "%s\n\nI don't want to keep chasing you. Shall I close this for now? If getting more %s is still on your list, "
                "you can pick a time here whenever it suits: %s\n\n[[OWNER]]" % (hi(r), what, BOOK)),
    }[kind]
    return t


def send_mail(r, kind):
    if not r["email"]:
        return False
    s = crm.settings()
    subject, body = mail(r, kind)
    server = crm.smtp_connect(s)
    try:
        server.send_message(crm.build_msg(s, r["email"], subject, body))
    finally:
        try:
            server.quit()
        except Exception:
            pass
    if r["lead_id"]:
        crm.log(r["lead_id"], "email", "Email sent", "Booking: %s" % {"confirm": "confirmation", "daybefore": "day-before reminder",
                "2h": "2-hour reminder", "ns0": "no-show, new time", "ns1": "no-show, one idea", "ns2": "no-show, last note"}[kind])
    return True


def send_wa(r, name):
    """A booking template on WhatsApp (utility: these are about a call they booked)."""
    if not r["phone"]:
        return False
    import flows
    import wa
    tpl = flows.template_fields(name)
    if not tpl:
        return False
    t = iso(r["start"]).astimezone(ZoneInfo(r["tz"] or "UTC"))
    vals = {"first_name": first(r) or "there", "call_date": t.strftime("%A ") + str(t.day) + t.strftime(" %B"),
            "call_time": t.strftime("%I:%M %p").lstrip("0") + " your time"}
    text, comp, files = wa.fill(tpl, [vals.get(f["key"], "") for f in tpl["fields"]])
    wa.out_template(r["phone"], tpl["name"], tpl["lang"], [], text, comp, files)
    if r["lead_id"]:
        crm.log(r["lead_id"], "whatsapp", "WhatsApp sent", "Template %s to +%s" % (name, r["phone"]))
    return True


def tell(title, body, r):
    import updates
    updates.tell(title, body, "#lead=%d" % r["lead_id"] if r["lead_id"] else "#home", person=True)


# ------------------------------------------------------------------ what you tap in the lead
def mark(invitee, came, why=""):
    r = crm.q("SELECT * FROM showup WHERE invitee=?", (invitee,), one=True)
    if not r:
        raise ValueError("Booking not found.")
    crm.q("UPDATE showup SET result=?, result_at=? WHERE invitee=?", ("came" if came else "noshow",
          utcnow().strftime("%Y-%m-%dT%H:%M:%S"), invitee), commit=True)
    if r["lead_id"]:
        crm.log(r["lead_id"], "meeting", "Call happened" if came else "No-show", why or when(r, False))
        if not came:
            l = lead_of(r)
            tags = ",".join([t for t in (l.get("tags") or "").split(",") if t.strip() and t.strip() != "no-show"] + ["no-show"])
            crm.q("UPDATE leads SET tags=? WHERE id=?", (tags, r["lead_id"]), commit=True)
            if l.get("status") == "Meeting":
                crm.set_status(r["lead_id"], "Replied")


def for_lead(lead_id):
    """The latest booking of this lead, for the buttons in the lead."""
    r = crm.q("SELECT * FROM showup WHERE lead_id=? AND active=1 ORDER BY start DESC LIMIT 1", (int(lead_id),), one=True)
    if not r:
        return {}
    return {"invitee": r["invitee"], "when": when(r, False), "past": iso(r["start"]) <= utcnow(), "result": r["result"],
            "confirmed": bool(r["confirmed"])}


def upcoming(lead_id):
    return crm.q("SELECT * FROM showup WHERE lead_id=? AND active=1 AND start>? ORDER BY start LIMIT 1",
                 (lead_id, (utcnow() - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")), one=True)


def confirm_by_reply(lead_id):
    r = upcoming(lead_id)
    if r and not r["confirmed"]:
        crm.q("UPDATE showup SET confirmed=1 WHERE invitee=?", (r["invitee"],), commit=True)
        crm.log(lead_id, "meeting", "Call confirmed", "replied to the booking email")


def whatsapp_reply(lead, phone, low):
    """A WhatsApp answer from someone with a call booked. True when handled here (the sales flow stays quiet)."""
    r = upcoming(lead["id"])
    if not r:
        return False
    import flows
    if low in ("confirm", "i will be there", "yes", "yes i will be there", "confirmed", "see you"):
        crm.q("UPDATE showup SET confirmed=1 WHERE invitee=?", (r["invitee"],), commit=True)
        crm.log(lead["id"], "meeting", "Call confirmed", when(r, False))
        if once("thx:" + r["invitee"]):
            flows.send(lead, phone, "Great, see you %s." % when(r), what="call confirmed")
    elif low in ("change the time", "another time", "reschedule"):
        if once("move:" + r["invitee"]):
            flows.send(lead, phone, "No problem. Pick a new time here and it moves automatically: %s" % r["reschedule"], what="reschedule link")
    return True


# ------------------------------------------------------------------ the clock
def due():
    now = utcnow()
    for r in crm.q("SELECT * FROM showup WHERE active=1"):
        try:
            due_one(r, now)
        except Exception as e:   # one odd booking never stops the reminders of the others
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('showup_status',?)", ("%s: %s: %s" % (crm.now(), r["email"], str(e)[:200]),), commit=True)


def due_one(r, now):
    for r in (r,):
        start = iso(r["start"])
        left = (start - now).total_seconds() / 3600
        k = r["invitee"]
        lead = lead_of(r)
        if lead.get("do_not_contact"):
            continue
        booked_ahead = (start - (iso(r["booked"]) or start)).total_seconds() / 3600
        if left > 1 and once(k + ":confirm"):
            step(r, k + ":confirm", lambda: send_mail(r, "confirm"), lambda: send_wa(r, "call_booking_confirmed"))
        if 20 <= left <= 26 and booked_ahead >= 30 and once(k + ":daybefore"):
            step(r, k + ":daybefore", lambda: send_mail(r, "daybefore"))
        if 1.25 <= left <= 2.5 and once(k + ":2h"):
            step(r, k + ":2h", lambda: send_wa(r, "call_reminder"), lambda: send_mail(r, "2h"))
        if 0 < left <= 0.2 and once(k + ":heads"):
            said = crm.q("SELECT detail FROM activity WHERE lead_id=? AND action LIKE '%reply received%' ORDER BY id DESC LIMIT 1",
                         (r["lead_id"],), one=True) if r["lead_id"] else None
            tell("📞 Call in 10 min: %s" % (crm.clean_company(lead.get("company")) or r["name"] or r["email"]),
                 "%s%s%s. %s" % (lead.get("category") or "", " · confirmed ✓" if r["confirmed"] else " · not confirmed",
                                 (" · said: " + said["detail"][:80]) if said else "",
                                 "If they're late, call them on WhatsApp: +%s" % r["phone"] if r["phone"] else "Joining link is in your calendar."), r)
        if -3 <= left <= -0.08 and not r["result"] and once(k + ":ask"):
            tell("Did %s join?" % (r["name"] or crm.clean_company(lead.get("company")) or "they"),
                 "Open the lead and tap They came or No-show, so the right messages follow.", r)
        if r["result"] == "noshow":
            gone = (now - iso(r["result_at"])).total_seconds() / 3600
            if moved_on(r):
                continue
            if once(k + ":ns0"):
                step(r, k + ":ns0", lambda: send_wa(r, "missed_scheduled_call"), lambda: send_mail(r, "ns0"))
            elif gone >= 20 and once(k + ":ns1"):
                step(r, k + ":ns1", lambda: send_mail(r, "ns1"))
            elif gone >= 70 and once(k + ":ns2"):
                step(r, k + ":ns2", lambda: send_mail(r, "ns2"))


def moved_on(r):
    """They booked again, wrote back, or the lead moved: the no-show messages stop."""
    if crm.q("SELECT 1 FROM showup WHERE lead_id=? AND active=1 AND start>?", (r["lead_id"], r["start"]), one=True) and r["lead_id"]:
        return True
    if r["lead_id"] and crm.q("SELECT 1 FROM activity WHERE lead_id=? AND action LIKE '%reply received%' AND action NOT LIKE 'Auto-reply%' "
                              "AND created_at>?", (r["lead_id"], r["result_at"].replace("T", " ")[:16]), one=True):
        return True
    return lead_of(r).get("status") in ("Proposal", "Won", "Lost")


def step(r, key, *sends):
    later, done = False, False
    for s in sends:
        try:
            done = bool(s()) or done
        except Exception as e:
            if crm.not_sent(e):
                later = True
                continue
            if r["lead_id"]:
                crm.log(r["lead_id"], "system", "Booking message failed", str(e)[:250])
    if later and not done:   # no connection: nothing left the server, so try again in a minute
        crm.q("DELETE FROM funnel_state WHERE key=?", ("su:" + key,), commit=True)


def worker():
    init()
    time.sleep(60)
    while True:
        try:
            if on():
                if time.time() - _cache["at"] > 300:
                    _cache["at"] = time.time()
                    fetch()
                due()
        except Exception as e:
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('showup_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
        time.sleep(60)


def start():
    init()
    threading.Thread(target=crm.keep(worker), daemon=True).start()
