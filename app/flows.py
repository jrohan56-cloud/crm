#!/usr/bin/env python3
"""WhatsApp flows: what happens automatically after your first WhatsApp message, until a call is booked.

  1. They tap "Yes" (or write yes / tell me more)  -> two ideas for their business + 2 free call times as buttons
  2. They tap "Book a call" / ask for a call        -> 2 free call times as buttons
  3. They tap a time                                -> booked in Calendly (asks for their email if we don't have it)
  4. They ask the price                             -> your fee + call times
  5. Their business sends an automatic greeting     -> 15 minutes later, one short note for the person who reads it
  6. They tap "Not interested" / "Not now"          -> one polite goodbye, nothing more
  7. Times offered but no pick, about 20 hours on   -> one reminder, while WhatsApp still allows it
  8. First message read, no answer after 4 days     -> one follow-up template (max 10 a day)
  9. Meta held the first message back (131049)      -> one more try 3 days later (max 5 a day)
 10. Call booked                                    -> reminder template 2 hours before (off until wa_flows_remind=1)

Never more than one answer of each kind per chat, nothing once you write in the chat yourself, nothing to anyone who said stop.
Free-form messages only inside WhatsApp's 24-hour window; outside it only approved templates.
"""
import os, json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import convo
import crm
import funnel
import localtime
import meta
import wa

BOOK = funnel.BOOK
LOCK = threading.Lock()
MAX_PER_CHAT = 9
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def on():
    return crm.settings().get("wa_flows_on", "1") == "1" and meta.on()


def st(key):
    r = funnel.state("fl:" + key)
    return json.loads(r["mark"]) if r and r["mark"].startswith(("{", "[")) else (r["mark"] if r else None)


_undo = threading.local()     # what one answer has marked so far, so it can be taken back when there was no connection


def forget(key):
    crm.q("DELETE FROM funnel_state WHERE key=?", ("fl:" + key,), commit=True)


def put(key, val):
    j = getattr(_undo, "keys", None)
    if j is not None and key not in j:
        j[key] = funnel.state("fl:" + key)
    funnel.set_state("fl:" + key, mark=json.dumps(val) if not isinstance(val, str) else val)


def once(key):
    """True the first time only; marked before anything is sent, so nothing ever goes twice."""
    if funnel.state("fl:" + key):
        return False
    put(key, "1")
    return True


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def hours_since(iso):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso[:19]).replace(tzinfo=timezone.utc)).total_seconds() / 3600
    except Exception:
        return 999


# ------------------------------------------------------------------ sending
def send(lead, phone, body, buttons=None, what="flow", rows=None):
    """Text, text with up to 3 buttons, or a pick-list (rows), inside the 24-hour window, recorded like any other message."""
    row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
    if not row or not wa.window_open(row["last_in_at"]):
        return False
    body = body.strip()[:1020]
    if rows:
        msg = {"type": "interactive", "interactive": {"type": "list", "body": {"text": body}, "action": {"button": "Choose the reason",
               "sections": [{"title": "The reason", "rows": [{"id": "why%d" % i, "title": r[:24]} for i, r in enumerate(rows[:10])]}]}}}
        buttons = rows
    elif buttons:
        msg = {"type": "interactive", "interactive": {"type": "button", "body": {"text": body}, "action": {"buttons": [
            {"type": "reply", "reply": {"id": "fl%d" % i, "title": b[:20]}} for i, b in enumerate(buttons[:3])]}}}
    else:
        msg = {"type": "text", "text": {"body": body, "preview_url": False}}
    r = meta.graph("POST", "/%s/messages" % meta.cfg()["meta_phone_id"],
                   dict({"messaging_product": "whatsapp", "recipient_type": "individual"}, **msg, **meta.to_field(phone)))
    shown = body + ("\n[%s]" % " | ".join(buttons) if buttons else "")
    wa.keep(r["messages"][0]["id"], phone, "out", shown, utc(), "sent")
    crm.q("UPDATE wa_chats SET last_text=?, last_dir='out', last_at=?, delivery='sent', delivery_why='' WHERE conversation_id=?",
          (shown[:200], utc(), row["conversation_id"]), commit=True)
    convo.record_out("whatsapp", lead["id"], shown, who=phone, sender="autopilot", source="wa-flow")
    crm.log(lead["id"], "whatsapp", "WhatsApp reply sent", "(%s) %s" % (what, shown[:280]))
    return True


# ------------------------------------------------------------------ times and booking
def slots(lead, n=2):
    """[(button title, ISO time)] two free Calendly times in their working hours, on different days."""
    tz, out, days = ZoneInfo(localtime.tz_of(lead)), [], set()
    today = datetime.now(tz).date()
    for s in funnel._slots["times"]:
        t = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz)
        if t.weekday() > 4 or not 8 <= t.hour < 20 or t.date() in days or t.date() == today:
            continue
        days.add(t.date())
        m = (":%02d" % t.minute) if t.minute else ""
        out.append(("%s %d %s %d%s%s" % (t.strftime("%a"), t.day, t.strftime("%b"), t.hour % 12 or 12, m, "am" if t.hour < 12 else "pm"), s))
        if len(out) == n:
            break
    return out


def offer_times(lead, phone, intro, what):
    """intro + buttons with two times and 'Another time'. Remembers which button means which time."""
    t = slots(lead)
    if not t:
        return send(lead, phone, intro + "\n\nYou can pick any time that suits you here: " + BOOK, what=what)
    put("offer:" + phone, {"times": dict(t), "at": utc()})
    town = (lead.get("city") or "").split(",")[0].strip()
    return send(lead, phone, intro + "\n\nWhich suits you? Times are %s time." % (town or "your"), [x[0] for x in t] + ["Another time"], what)


def calendly_book(lead, iso, email):
    """Books the call in your Calendly. Returns '' or the problem."""
    token = (crm.settings().get("calendly_token") or "").strip()
    if not token:
        return "no Calendly key"
    me = crm._calendly("/users/me", token)["resource"]["uri"]
    evs = crm._calendly("/event_types?active=true&count=50&user=" + urllib.parse.quote(me, safe=""), token)["collection"]
    ev = next((e for e in evs if (e.get("scheduling_url") or "").rstrip("/") == BOOK), None)
    if not ev:
        return "booking page not found"
    body = {"event_type": ev["uri"], "start_time": iso.replace("+00:00", "Z"),
            "invitee": {"name": (lead.get("name") or crm.clean_company(lead.get("company")) or "Guest").strip(),
                        "email": email, "timezone": localtime.tz_of(lead)}}
    loc = (ev.get("locations") or [{}])[0]
    if loc.get("kind"):
        body["location"] = {"kind": loc["kind"]}
        if loc["kind"] in ("outbound_call", "ask_invitee") and wa.phone_of(lead):
            body["location"]["location"] = "+" + (wa.phone_of(lead) or "")
    req = urllib.request.Request("https://api.calendly.com/invitees", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": crm.UA})
    try:
        with urllib.request.urlopen(req, timeout=25):
            return ""
    except urllib.error.HTTPError as e:
        return "Calendly said %s: %s" % (e.code, e.read().decode("utf-8", "ignore")[:200])


def book(lead, phone, label, iso):
    email = (lead.get("email") or "").split(",")[0].strip()
    if not email:
        put("want_email:" + phone, {"label": label, "iso": iso})
        return send(lead, phone, "Great, %s works. What's the best email for the calendar invite?" % label, what="asked email")
    try:
        problem = calendly_book(lead, iso, email)
    except Exception as e:
        if crm.not_sent(e):
            raise
        problem = str(e)[:200]
    _undo.keys = None      # the booking was tried: from here on nothing is repeated
    if problem:            # never tell them it's booked when it isn't
        crm.log(lead["id"], "meeting", "Booking didn't go through", "%s: %s" % (label, problem))
        import updates
        updates.tell("⚠️ Booking to finish: %s" % (lead.get("company") or lead.get("name")), "They picked %s (their time), but Calendly refused: %s" % (
            label, problem), "#lead=%d" % lead["id"], person=True)
        return send(lead, phone, "Thanks! That time didn't go through in my calendar. Could you pick it, or another one, here? "
                    "It only takes a moment: %s" % BOOK, what="booking link, the time didn't go through")
    put("booked:" + phone, {"label": label, "iso": iso, "lead": lead["id"], "ok": True})
    crm.set_status(lead["id"], "Meeting")
    crm.log(lead["id"], "meeting", "Meeting booked (WhatsApp)", label)
    import updates
    updates.tell("📅 Call booked: %s" % (lead.get("company") or lead.get("name")), "%s (their time) via WhatsApp. It's in your Calendly." % label, "#lead=%d" % lead["id"], person=True)
    return send(lead, phone, "Booked ✅ %s (your time). %s\n\nTalk soon,\n[[OWNER]]" % (
        label, "The invite is on its way to %s." % email), what="booked")


# ------------------------------------------------------------------ texts
def hi(lead):
    f = funnel._first(lead)
    return "Hi %s!" % f if f else "Hi!"


def ideas(lead):
    co = crm.clean_company(lead.get("company")) or "your business"
    town = (lead.get("city") or "").split(",")[0].strip() or "your area"
    idea = (crm.niche_text(crm.IDEA, lead) or "a short video of one real project, shown only to people near {town}, with a 3-question form").replace("{town}", town)
    return ("%s Thanks for getting back to me 🙏\n\nHere's the first idea for %s: %s.\n\nAnd the second: every enquiry gets a friendly "
            "WhatsApp reply within minutes, while they're still keen, so far fewer go cold.\n\nHappy to walk you through both, it only takes "
            "15 minutes and there's no obligation at all 😊" % (hi(lead), co, idea))


def price(lead):
    if crm.is_roofing(lead):
        return ("%s Good question! It's a flat %s a month, not a charge per appointment, and no setup fee. The ad budget goes straight to Meta, "
                "so you always see where it goes.\n\nWe agree the number of appointments together first, and if I don't reach it, you don't pay my fee. "
                "Fair for both of us 🤝" % (hi(lead), funnel.roof_fee()))
    fee = "$" + format(int(float(crm.settings().get("goal_fee") or 1000)), ",")
    return ("%s Good question! My fee is %s a month, no setup fee, and the ad budget goes straight to Meta, so you always see where it goes.\n\n"
            "We agree a number of leads together first, and if I don't reach it, you don't pay my fee 🤝\n\nThe right budget depends on your area, "
            "and that's easy to work out together on a quick call." % (hi(lead), fee))


def bot_note(lead):
    co = crm.clean_company(lead.get("company")) or "your business"
    what = "roof inspections" if crm.is_roofing(lead) else "enquiries"
    return ("Thanks so much 😊 If this reaches whoever looks after marketing at %s: I've put together two ideas for getting more %s "
            "from Facebook and Instagram. Happy to share them here if that's useful!" % (co, what))


# ------------------------------------------------------------------ the question conversation (permission first, their situation, then the offer)
SRC_Q = "Mind if I ask: where do most of your new clients come from right now?"
SRC_B = ["Referrals", "Online ads", "A bit of both"]
TREE = {"sure, go ahead": "ask", "sure": "ask", "go ahead": "ask", "yes, go ahead": "ask", "what's it about?": "about", "what's it about": "about",
        "referrals": "ref", "mostly referrals": "ref", "a bit of both": "ref", "both": "ref", "online ads": "ads", "ads": "ads",
        "yes, it would": "want", "could be better": "want", "we're busy enough": "busy", "they work well": "busy", "still busy": "busy",
        # after "not interested": the reasons, and one fitting step for each
        "not the right time": "r_time", "next month": "r_month", "in 3 months": "r_3months", "not at all": "r_no",
        "already have someone": "r_have", "all good": "busy",
        "tried ads, no luck": "r_tried", "yes, have a look": "r_audit",
        "budget is tight": "r_budget", "yes, let's talk": "r_talk",
        "something else": "r_else", "yes, they would": "want"}     # "No thanks" after a reason is simply a second no -> polite close


def tag(lead, t, note=""):
    tags = [x.strip() for x in (lead.get("tags") or "").split(",") if x.strip()]
    if t not in tags:
        crm.q("UPDATE leads SET tags=? WHERE id=?", (",".join(tags + [t]), lead["id"]), commit=True)
    if note:
        crm.log(lead["id"], "whatsapp", "Answer recorded", note)


def close(lead, phone, why):
    """The polite end after a second no: nothing more is sent, ever."""
    if once("bye:" + phone):
        crm.q("UPDATE leads SET do_not_contact=1 WHERE id=?", (lead["id"],), commit=True)
        crm.log(lead["id"], "whatsapp", "Answer recorded", "Closed: " + why)
        send(lead, phone, "No problem at all, I'll close the chat here. Thank you for your time, and all the best with %s! 🙏"
             % (crm.clean_company(lead.get("company")) or "the business"), what="polite close")


def check_back(lead, phone, days, note):
    tag(lead, "check-back", note)
    put("checkback:" + phone, (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d"))
    put("bye:" + phone, "1")       # quiet until the check-back day
    crm.q("UPDATE leads SET next_follow_up=? WHERE id=?", ((datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d"), lead["id"]), commit=True)


EXAMPLES = {
    "roof": ("Roof restoration, tiled roof", "Single storey, 4 bedrooms", "Leaking around the valleys after the last storm", "Within the next month"),
    "hvac": ("New ducted air conditioning", "Two storey, 4 bedrooms", "Old system keeps breaking down", "Before summer"),
    "Interior Design": ("Full redesign of kitchen and living room", "3 bedroom house", "Wants a warmer, modern look, budget agreed", "Start in the next 2 months"),
    "Outdoor Living": ("New patio with a pergola", "Back garden about 12 x 8 m", "Wants an outdoor dining area for the family", "Ready to start in spring"),
    "Real Estate": ("Free home valuation", "3 bedroom family home", "Thinking about selling, hasn't picked an agent", "Within 3 to 6 months"),
    "Airbnb / Short-term Rental": ("Direct booking enquiry", "2 adults, 2 children", "Wants 5 nights, asked for your best direct rate", "Next school holidays"),
}


def example_text(lead):
    """A sample of what one lead looks like for their industry (clearly a sample, never a real person)."""
    cat, co = lead.get("category") or "", lead.get("company") or ""
    key = cat if cat in EXAMPLES else "roof" if "roof" in co.lower() or cat == "Roofing" else "hvac" if cat == "HVAC & Roofing" else ""
    job, home, why, when = EXAMPLES.get(key) or ("New project enquiry", "Homeowner nearby", "Saw your work and wants a quote", "Within the next month")
    town = (lead.get("city") or "").split(",")[0].strip() or "your area"
    first = funnel._first(lead)
    return ("Sure%s, here is a sample of what each lead looks like when it reaches you 👇\n\n"
            "📋 *New enquiry – %s*\n*Name:* Sarah M.\n*Phone:* verified mobile\n*Wants:* %s\n*Details:* %s\n*Why now:* %s\n*When:* %s\n\n"
            "It lands on your phone the moment they fill in the form, and each person answers a few questions first, "
            "so you only talk to people who are serious.\n\nWould enquiries like this be useful for %s right now?"
            % (" " + first if first else "", town, job, home, why, when, crm.clean_company(co) or "you"))


def tree(lead, phone, low):
    node = TREE.get(low)
    if not node and len(low) < 80 and re.search(r"\bexamples?\b", low):
        node = "example"        # "Show me an example" button, the US email link, or typed in their own words
    if not node:
        return False
    lead = dict(lead)
    first = funnel._first(lead)
    co = crm.clean_company(lead.get("company")) or "your business"
    town = (lead.get("city") or "").split(",")[0].strip() or "your area"
    if not once("tree:%s:%s" % (node, phone)):
        return True             # each step answers once; a second tap on the same button stays quiet
    if node == "example":
        tag(lead, "asked-example", "Asked for an example lead")
        if lead.get("status") in ("New", "Contacted"):
            crm.set_status(lead["id"], "Replied")
        send(lead, phone, example_text(lead), ["Yes, they would", "Not right now"], "example lead")
    elif node == "ask":
        send(lead, phone, "Thanks%s 🙏 %s" % (" " + first if first else "", SRC_Q), SRC_B, "question: where clients come from")
    elif node == "about":
        send(lead, phone, "Fair question! I help %s get more enquiries from Facebook and Instagram. %s" % (crm.niche_of(lead.get("category")), SRC_Q),
             SRC_B, "question: where clients come from")
    elif node == "ref":
        tag(lead, "clients-from-referrals", "New clients mostly from referrals")
        send(lead, phone, "That's the answer I hear most 🙂 The catch is that referrals can't be turned up when things go quiet.\n\n"
             "Would it help if new enquiries came in every week, on top of your referrals?", ["Yes, it would", "We're busy enough"], "question: would it help")
    elif node == "ads":
        tag(lead, "runs-ads", "Already runs online ads")
        send(lead, phone, "Nice! Honest question: are they bringing in the enquiries you want, at a cost you're happy with?",
             ["Could be better", "They work well"], "question: how ads are going")
    elif node == "want":
        tag(lead, "warm", "Wants more enquiries")
        if lead.get("status") in ("New", "Contacted"):
            crm.set_status(lead["id"], "Replied")
        idea = (crm.niche_text(crm.IDEA, lead) or "a short video of one real project, shown only to people near {town}, with a 3-question form").replace("{town}", town)
        offer_times(lead, phone, "Love that 🙌 Here's what I'd do first for %s: %s.\n\nThe easiest way is a quick 15-minute call where I show you "
                    "how it would work around %s, no obligation." % (co, idea, town), "the offer + call times")
    elif node == "r_time":
        tag(lead, "reason-timing", "Not interested: not the right time")
        send(lead, phone, "Totally fair 🙂 When would be a better time for me to check back?", ["Next month", "In 3 months", "Not at all"], "reason: timing")
    elif node in ("r_month", "r_3months"):
        days = 30 if node == "r_month" else 90
        check_back(lead, phone, days, "Check back in %d days" % days)
        send(lead, phone, "Perfect, I'll check back then. Have a great week! 🙌", what="check-back set")
    elif node == "r_have":
        tag(lead, "reason-has-agency", "Not interested: already has someone for ads")
        send(lead, phone, "Good to hear 👍 Honest question: are they getting you the results you want?", ["All good", "Could be better"], "reason: has someone")
    elif node == "r_tried":
        tag(lead, "reason-ads-failed", "Not interested: tried ads before, no luck")
        send(lead, phone, "That's the most common thing I hear. Usually it's the targeting or the follow-up, not the ads themselves.\n\n"
             "Want me to take a free look at what went wrong? No strings attached.", ["Yes, have a look", "No thanks"], "reason: tried ads")
    elif node == "r_budget":
        tag(lead, "reason-budget", "Not interested: budget")
        send(lead, phone, "Totally understand. That's exactly why I work this way: we agree a number of leads first, and if I don't reach it, "
             "you don't pay my fee. Ad budgets can start small too.\n\nWorth a quick 15-minute chat to see if it fits?", ["Yes, let's talk", "No thanks"], "reason: budget")
    elif node in ("r_audit", "r_talk"):
        tag(lead, "warm", "Agreed to a call after the reason")
        if lead.get("status") in ("New", "Contacted"):
            crm.set_status(lead["id"], "Replied")
        offer_times(lead, phone, "Great, thank you 🙏 It only takes 15 minutes, and you'll leave with clear next steps either way.", "call after the reason")
    elif node == "r_else":
        tag(lead, "reason-other", "Not interested: something else")
        send(lead, phone, "Thanks for telling me 🙏 What's the main thing? A few words is plenty.", what="reason: something else")
    elif node == "r_no":
        close(lead, phone, "no after the reason question")
    elif node == "busy":
        tag(lead, "busy-for-now", "Busy enough / ads working: check back later")
        put("bye:" + phone, "1")
        send(lead, phone, "Love to hear that 🙌 I'll leave you to it then. If things ever slow down, just message me here. "
             "Wishing %s a great season!" % co, what="polite close")
    return True


# ------------------------------------------------------------------ what they said
def handle(m):
    phone, text = m["phone"], (m["text"] or "").strip()
    if wa.is_owner(phone):
        return
    row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
    lead = crm.q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True) if row and row["lead_id"] else None
    if not lead:
        return
    c = convo.db()
    t = convo.thread(c, "whatsapp", phone, lead["id"])
    c.close()
    if text.startswith("📋 Form:"):
        return      # the WhatsApp form: waform.answered() books it
    if m["at"] and crm.q("SELECT 1 FROM wa_msgs WHERE phone=? AND dir='out' AND at>? AND COALESCE(template,'')='' LIMIT 1", (phone, m["at"]), one=True):
        return      # already answered after this message (by you or earlier): never answer it twice
    low = re.sub(r"\s+", " ", text.lower().replace("’", "'")).strip(" .!")
    label = funnel.classify(text)
    funnel.set_state("auto:" + t["key"], mark="flow")     # the general auto-answer leaves this chat to the flows
    if wa.STOP_RE.search(text):      # a real opt-out: confirm once and stop for good
        if once("bye:" + phone):
            send(lead, phone, "Understood, I won't message you again. All the best! 🙏", what="opt-out confirmed")
        return
    if low in ("not now", "not right now"):
        low, label = "not the right time", "tree"
    if label == "no" and low not in TREE and not funnel.state("fl:bye:" + phone):   # "Already have someone" is a reason, not a second no
        if not funnel.state("fl:why:" + phone):
            put("why:" + phone, "asked")
            send(lead, phone, funnel.why_text(lead), what="asked the reason", rows=funnel.REASONS)
        else:
            close(lead, phone, "said no twice")
        return
    if funnel.state("fl:bye:" + phone):
        return      # they said no: the goodbye was the last message
    import showup
    if showup.on() and showup.whatsapp_reply(lead, phone, low):
        return      # they have a call booked: confirm / move it, no sales messages
    if t["status"] != "active" or lead.get("do_not_contact") or lead.get("status") in ("Won", "Lost"):
        return
    if int(crm.q("SELECT COUNT(*) n FROM activity WHERE lead_id=? AND action='WhatsApp reply sent' AND detail LIKE '(%'",
                 (lead["id"],), one=True)["n"]) >= MAX_PER_CHAT:
        return
    offer = st("offer:" + phone) or {}
    pick = next(((k, v) for k, v in (offer.get("times") or {}).items() if k.lower() == low), None)
    want = st("want_email:" + phone)
    if pick:
        return book(lead, phone, *pick)
    if want and EMAIL.search(text):
        e = EMAIL.search(text).group(0)
        crm.q("UPDATE leads SET email=? WHERE id=? AND COALESCE(email,'')=''", (e, lead["id"]), commit=True)
        put("want_email:" + phone, "done")
        lead = dict(lead, email=e)
        return book(lead, phone, want["label"], want["iso"])
    if tree(lead, phone, low):
        return      # a button in the question conversation (opener → their situation → fit → call)
    if low in ("another time", "other time", "change the time", "more times"):
        if once("other:" + phone):
            import waform
            if not waform.send_form(dict(lead), phone, "Of course 🙂 Here's a quick form: 3 short questions, then pick any time that suits you."):
                send(lead, phone, "Of course. Pick any time that suits you here: %s" % BOOK, what="booking link")
        return
    if label == "auto":
        if not any(funnel.classify(x["text"]) != "auto" for x in crm.q(
                "SELECT text FROM messages WHERE thread_key=? AND direction='in'", (t["key"],))):   # only machines have answered so far
            put("botnote_due:" + phone, {"at": utc(), "lead": lead["id"]})
        return
    if low.startswith(("call me on whatsapp", "book a call")) or label == "call":
        if once("times:" + phone):
            offer_times(lead, phone, "%s Lovely, I'd be happy to talk 😊 I'll call you right here on WhatsApp." % hi(lead), "call times")
        return
    if label == "price":
        if once("price:" + phone):
            offer_times(lead, phone, price(lead), "price")
        return
    if label == "interested" or low.startswith(("yes", "sure", "ok")):
        if once("ideas:" + phone):
            offer_times(lead, phone, ideas(lead), "ideas")
        return
    # anything else: a real question, which you answer yourself (you already get a notification)


# ------------------------------------------------------------------ timed steps
def problem(e):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)


def botnotes():
    for r in crm.q("SELECT key, mark FROM funnel_state WHERE key LIKE 'fl:botnote_due:%'"):
        try:
            botnote(r)
        except Exception as e:
            problem(e)


def botnote(r):
    for r in (r,):
        d = json.loads(r["mark"]) if r["mark"].startswith("{") else {}
        phone = r["key"].split(":")[-1]
        if d and hours_since(d["at"]) >= 0.25:
            funnel.set_state(r["key"], mark="done")
            lead = crm.q("SELECT * FROM leads WHERE id=?", (d["lead"],), one=True)
            if lead and once("botnote:" + phone) and not lead.get("do_not_contact"):
                try:
                    send(lead, phone, bot_note(lead), ["Yes, send them", "Not now"], "note after their automatic greeting")
                except Exception as e:
                    if crm.not_sent(e):
                        forget("botnote:" + phone)
                        funnel.set_state(r["key"], mark=r["mark"])
                    raise


def nudges():
    for r in crm.q("SELECT key, mark FROM funnel_state WHERE key LIKE 'fl:offer:%'"):
        try:
            nudge(r)
        except Exception as e:
            problem(e)


def nudge(r):
    for r in (r,):
        phone, d = r["key"].split(":")[-1], json.loads(r["mark"])
        row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
        if not row or st("booked:" + phone) or not 19 <= hours_since(row["last_in_at"] or "") < 23 or hours_since(d["at"]) < 6:
            continue
        lead = crm.q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True) if row["lead_id"] else None
        if lead and lead["status"] not in ("Meeting", "Won", "Lost") and not lead["do_not_contact"] and once("nudge:" + phone):
            t = list(d["times"].items())
            put("offer:" + phone, dict(d, at=utc()))
            try:
                send(lead, phone, "%s Just checking in 🙂 Shall I keep %s for you? It only takes 15 minutes." % (hi(lead), t[0][0]), [t[0][0], "Another time"], "reminder")
            except Exception as e:
                if crm.not_sent(e):
                    forget("nudge:" + phone)
                    put("offer:" + phone, d)
                raise


def due():
    s = crm.settings()
    for name, job in (("greeting notes", botnotes), ("time reminders", nudges), ("follow-ups", lambda: followups(s)), ("retries", lambda: retries(s)), ("reminders", reminders),
                      ("check-ins", lambda: checkins(s)), ("retire old", retire_old), ("send-later", blast_later)):
        try:
            doing(name)
            job()
        except Exception as e:   # one step failing never stops the others
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)


# old first messages and what replaces each; an old one is deleted at Meta only once its replacement is approved
RETIRE = {"intro_interior_design": "warm_opener_interior", "intro_real_estate": "warm_opener_realestate",
          "intro_outdoor_living": "warm_opener_outdoor", "intro_short_term_rental": "warm_opener_rental",
          "intro_hvac_roofing": "warm_opener_hvac_roofing", "lead_gen_intro_v2": "warm_permission_opener",
          "follow_up_ideas": "warm_permission_followup", "outdoor": "warm_permission_opener", "gg": "warm_permission_opener",
          "cold": "warm_permission_opener", "template_1": "warm_permission_opener"}
_retire = {"at": 0}


def retire_old():
    if time.time() - _retire["at"] < 1800 or crm.settings().get("wa_retire_on", "1") != "1":
        return
    _retire["at"] = time.time()
    have = {t["name"]: t for t in wa.templates()}
    gone = []
    for old, new in RETIRE.items():
        if old in have and new in have and not have[new]["no"]:
            try:
                meta.graph("DELETE", "/%s/message_templates" % meta.cfg()["meta_waba_id"], params={"name": old})
                gone.append(old)
            except Exception as e:
                crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_status',?)", ("%s: couldn't delete %s: %s" % (crm.now(), old, str(e)[:150]),), commit=True)
    if gone:
        if crm.settings().get("wa_template") in gone:
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_template','warm_permission_opener')", commit=True)
        import updates
        updates.tell("🧹 Old WhatsApp messages removed", "Replaced by the new question-first ones: " + ", ".join(gone), "#whatsapp")


def blast_later():
    """The send-to-everyone you asked for: people for whom it was night get it at 8 AM their time."""
    ids = json.loads(crm.settings().get("wa_blast_later") or "[]")
    if not ids:
        return
    from zoneinfo import ZoneInfo
    due, keep = [], []
    for i in ids:
        l = crm.q("SELECT * FROM leads WHERE id=?", (i,), one=True)
        if not l:
            continue
        h = datetime.now(ZoneInfo(localtime.tz_of(dict(l)))).hour
        (due if 8 <= h < 21 else keep).append(i)
    for n, i in enumerate(due):      # one at a time: a restart half-way keeps everyone who hasn't had it yet
        if n:
            time.sleep(1)
        doing("send-later, %d of %d" % (n + 1, len(due)))
        if wa.bulk([i], cap=1).get("retry"):
            return                   # no connection: they stay on the list
        crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_blast_later',?)", (json.dumps(keep + due[n + 1:]),), commit=True)


def checkins(s, cap=5, days=60):
    """People who said they were busy get one friendly check-in after about 2 months (approved template only)."""
    tpl = template_fields("warm_checkin_later")
    if not tpl:
        return
    today, back = datetime.now().strftime("%Y-%m-%d"), 0
    for r in crm.q("SELECT key, mark FROM funnel_state WHERE key LIKE 'fl:checkback:%' AND mark<>'done' AND mark<=?", (today,)):
        phone = r["key"].split(":")[-1]
        row = crm.q("SELECT lead_id FROM wa_chats WHERE phone=? AND lead_id IS NOT NULL", (phone,), one=True)
        l = crm.q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True) if row else None
        if back >= 10 or not l or l["do_not_contact"] or l["status"] in ("Meeting", "Proposal", "Won") or not localtime.open_now(l, 9, 17):
            continue
        funnel.set_state(r["key"], mark="done")
        back += 1
        vals = {"first_name": funnel._first(l) or "there", "company": crm.clean_company(l["company"]) or "your business"}
        try:
            text, comp, files = wa.fill(tpl, [vals.get(f["key"], "") for f in tpl["fields"]])
            wa.out_template(phone, tpl["name"], tpl["lang"], [], text, comp, files)
            crm.log(l["id"], "whatsapp", "WhatsApp sent", "Template warm_checkin_later to +%s (check-back day)" % phone)
            crm.q("DELETE FROM funnel_state WHERE key IN (?,?)", ("fl:bye:" + phone, "fl:why:" + phone), commit=True)
            for k in ("busy", "want", "r_time", "r_month", "r_3months"):
                crm.q("DELETE FROM funnel_state WHERE key=?", ("fl:tree:%s:%s" % (k, phone),), commit=True)
        except Exception as e:
            if crm.not_sent(e):
                funnel.set_state(r["key"], mark=r["mark"])
                return
            crm.log(l["id"], "whatsapp", "WhatsApp failed", "check-back: %s" % str(e)[:200])
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    n = 0
    for a in crm.q("""SELECT lead_id, MAX(created_at) at FROM activity WHERE action='Answer recorded' AND detail LIKE 'Busy enough%'
                      GROUP BY lead_id HAVING at < ?""", (since,)):
        l = crm.q("SELECT * FROM leads WHERE id=?", (a["lead_id"],), one=True)
        if n >= cap or not l or l["do_not_contact"] or l["status"] in ("Won", "Lost", "Meeting", "Proposal") or not localtime.open_now(l, 9, 17):
            continue
        if not once("checkin:%d" % l["id"]):
            continue
        phone = wa.phone_of(l)
        if not phone:
            continue
        vals = {"first_name": funnel._first(l) or "there", "company": crm.clean_company(l["company"]) or "your business"}
        try:
            text, comp, files = wa.fill(tpl, [vals.get(f["key"], "") for f in tpl["fields"]])
            wa.out_template(phone, tpl["name"], tpl["lang"], [], text, comp, files)
            convo.record_out("whatsapp", l["id"], text, who=phone, source="wa-template")
            crm.log(l["id"], "whatsapp", "WhatsApp sent", "Template warm_checkin_later to +%s" % phone)
            funnel.set_state("fl:bye:" + phone, mark="")   # they may talk again
            crm.q("DELETE FROM funnel_state WHERE key IN (?,?)", ("fl:bye:" + phone, "fl:tree:busy:" + phone), commit=True)
            n += 1
        except Exception as e:
            if crm.not_sent(e):
                forget("checkin:%d" % l["id"])
                return
            crm.log(l["id"], "whatsapp", "WhatsApp failed", "check-in: %s" % str(e)[:200])


def template_fields(name):
    return next((x for x in wa.templates() if x["name"] == name and not x["no"]), None)


def followups(s, cap=10):
    if s.get("wa_flows_followup", "1") != "1":
        return
    tpl = template_fields("warm_permission_followup_v2") or template_fields("warm_permission_followup") or template_fields("follow_up_ideas")
    if not tpl:
        return
    done = crm.q("SELECT COUNT(*) n FROM activity WHERE action='WhatsApp sent' AND detail LIKE 'Template %(follow-up)' AND created_at LIKE ?",
                 (crm.today() + "%",), one=True)["n"]
    for l in crm.q("""SELECT l.*, c.phone wa_phone FROM leads l JOIN wa_chats c ON c.lead_id=l.id
                      WHERE l.status='Contacted' AND COALESCE(l.do_not_contact,0)=0 AND COALESCE(c.last_in_at,'')=''
                        AND c.delivery IN ('delivered','read') AND c.last_dir='out'
                        AND c.last_at < ? GROUP BY l.id""", ((datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%S"),)):
        if done >= cap:
            return
        if not localtime.open_now(l, 9, 17) or not once("fu:%d" % l["id"]):
            continue
        vals = {"first_name": funnel._first(l) or "there", "company": crm.clean_company(l.get("company")) or "your business"}
        try:
            text, comp, files = wa.fill(tpl, [vals.get(f["key"], vals["company"]) for f in tpl["fields"]])
            wa.out_template(l["wa_phone"], tpl["name"], tpl["lang"], [], text, comp, files)
            convo.record_out("whatsapp", l["id"], text, who=l["wa_phone"], source="wa-template")
            crm.log(l["id"], "whatsapp", "WhatsApp sent", "Template %s to +%s (follow-up)" % (tpl["name"], l["wa_phone"]))
            done += 1
        except Exception as e:
            if crm.not_sent(e):
                forget("fu:%d" % l["id"])
                return
            crm.log(l["id"], "whatsapp", "WhatsApp failed", "follow-up: %s" % str(e)[:250])
        doing("follow-ups")
        time.sleep(20)


def retries(s, cap=5):
    """Meta's 131049 means 'not now', not 'never': one more try 3+ days later."""
    if s.get("wa_flows_retry", "1") != "1":
        return
    n = 0
    for a in crm.q("""SELECT a.lead_id, MAX(a.created_at) at FROM activity a WHERE a.action='WhatsApp not delivered' AND a.detail LIKE '%Meta held%'
                      AND a.lead_id NOT IN (SELECT lead_id FROM activity WHERE action='WhatsApp sent' AND lead_id IS NOT NULL)
                      GROUP BY a.lead_id HAVING at < ?""", ((datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M"),)):
        l = crm.q("SELECT * FROM leads WHERE id=?", (a["lead_id"],), one=True)
        if n >= cap or not l or l["do_not_contact"] or l["status"] not in ("New", "Contacted") or not localtime.open_now(l, 9, 17):
            continue
        if crm.q("SELECT COUNT(*) n FROM activity WHERE lead_id=? AND action='WhatsApp not delivered'", (l["id"],), one=True)["n"] >= 2:
            continue
        if not once("retry:%d" % l["id"]):
            continue
        try:
            wa.send_template(dict(l, wa=wa.phone_of(l)))
            n += 1
        except Exception as e:
            if crm.not_sent(e):
                forget("retry:%d" % l["id"])
                return
            crm.log(l["id"], "whatsapp", "WhatsApp failed", "retry: %s" % str(e)[:250])
        doing("retries")
        time.sleep(20)


def reminders():
    if crm.settings().get("wa_flows_remind", "0") != "1" or crm.settings().get("showup_on", "1") == "1":   # showup.py reminds every booking
        return      # call_reminder is a utility template: automatic sends stay on marketing ones unless you turn this on
    tpl = template_fields("call_reminder")
    for r in crm.q("SELECT key, mark FROM funnel_state WHERE key LIKE 'fl:booked:%'"):
        d, phone = json.loads(r["mark"]), r["key"].split(":")[-1]
        start = datetime.fromisoformat(d["iso"].replace("Z", "+00:00"))
        left = (start - datetime.now(timezone.utc)).total_seconds() / 3600
        if not (0.5 < left <= 2.5) or not tpl or not once("remind:" + phone + d["iso"]):
            continue
        l = crm.q("SELECT * FROM leads WHERE id=?", (d["lead"],), one=True)
        if not l or l["do_not_contact"]:
            continue
        t = start.astimezone(ZoneInfo(localtime.tz_of(l)))
        vals = {"first_name": funnel._first(l) or "there", "call_date": t.strftime("%A ") + str(t.day) + t.strftime(" %B"),
                "call_time": t.strftime("%I:%M %p").lstrip("0")}
        try:
            text, comp, files = wa.fill(tpl, [vals.get(f["key"], "") for f in tpl["fields"]])
            wa.out_template(phone, tpl["name"], tpl["lang"], [], text, comp, files)
            convo.record_out("whatsapp", l["id"], text, who=phone, source="wa-template")
            crm.log(l["id"], "whatsapp", "WhatsApp sent", "Template call_reminder to +%s" % phone)
        except Exception as e:
            crm.log(l["id"], "whatsapp", "WhatsApp failed", "reminder: %s" % str(e)[:250])


# ------------------------------------------------------------------ running
def doing(what):
    """Where the auto-answers are right now: if they ever freeze, this shows the exact step. Also counts as a sign of life."""
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_beat',?)", (str(time.time()),), commit=True)
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_doing',?)", ("%s %s" % (crm.now(), what),), commit=True)


def step():
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_beat',?)", (str(time.time()),), commit=True)
    if not on():
        return
    with LOCK:
        since = crm.settings().get("wa_flows_row")
        if not since:   # first start: from now on, never the past
            since = str(crm.q("SELECT COALESCE(MAX(rowid),0) n FROM wa_msgs", one=True)["n"])
        rows = crm.q("SELECT rowid r, * FROM wa_msgs WHERE dir='in' AND rowid>? ORDER BY rowid", (int(since),))
        for m in rows:
            if once("in:" + m["id"]):
                try:
                    doing("answering message %s from +%s" % (m["rowid"] if "rowid" in m.keys() else m["r"], m["phone"]))
                    _undo.keys = {}
                    handle(m)
                except Exception as e:
                    problem(e)
                    if crm.not_sent(e) and _undo.keys is not None and hours_since(m["at"]) < 12:
                        for k, old in _undo.keys.items():      # nothing left the server: answer again in 20 seconds
                            if old:
                                funnel.set_state("fl:" + k, mark=old["mark"])
                            else:
                                forget(k)
                        _undo.keys = None
                        forget("in:" + m["id"])
                        break
                finally:
                    _undo.keys = None
            since = str(max(int(since), m["r"]))
        crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_row',?)", (since,), commit=True)
        doing("timed steps")
        due()
        doing("idle")


def worker():
    funnel.init()
    time.sleep(50)
    while True:
        try:
            step()
        except Exception as e:
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
        time.sleep(20)


def watchdog():
    """If a WhatsApp reply waits 10+ minutes while the auto-answers are frozen, restart the CRM (systemd brings it back in 10 s)."""
    time.sleep(300)
    locked = 0
    while True:
        time.sleep(60)
        try:
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('db_ok',?)", (crm.now(),), commit=True)
            locked = 0
            if not on():
                continue
            s = crm.settings()
            beat = float(s.get("wa_flows_beat") or time.time())
            row = int(s.get("wa_flows_row") or 0)
            old = crm.q("SELECT at FROM wa_msgs WHERE dir='in' AND rowid>? ORDER BY rowid LIMIT 1", (row,), one=True)
            if old and time.time() - beat > 600:
                waited = datetime.now(timezone.utc) - datetime.fromisoformat(old["at"].replace("Z", "")).replace(tzinfo=timezone.utc)
                if waited.total_seconds() > 600:
                    msg = "Auto-answers frozen at: %s. Restarting the CRM." % s.get("wa_flows_doing", "?")
                    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_flows_status',?)", ("%s: %s" % (crm.now(), msg),), commit=True)
                    print(msg, flush=True)
                    os._exit(1)
        except Exception as e:
            print("flows watchdog:", e, flush=True)
            locked += "locked" in str(e)
            if locked >= 4:   # about 5 minutes without being able to save: a restart always frees the database
                print("Database locked for 5 minutes. Restarting the CRM.", flush=True)
                os._exit(1)


def start():
    threading.Thread(target=crm.keep(worker), daemon=True).start()
    threading.Thread(target=crm.keep(watchdog), daemon=True).start()


# ------------------------------------------------------------------ for you in the chat screen
def quick(phone):
    """Ready answers for the chat you have open: tap one, check it, send."""
    row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
    lead = crm.q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True) if row and row["lead_id"] else None
    lead = dict(lead) if lead else {"company": "", "city": "", "name": "", "category": ""}
    t = slots(lead) if lead.get("id") else []
    times = ("Would %s or %s (your time) suit you for 15 minutes?" % (t[0][0], t[1][0])) if len(t) == 2 else "When suits you for a 15-minute call?"
    return [
        {"label": "Two call times", "text": "%s %s\nOr pick any time here: %s" % (hi(lead), times, BOOK)},
        {"label": "Booking link", "text": "Here's my calendar, pick any time that suits you: %s" % BOOK},
        {"label": "Price", "text": price(lead)},
        {"label": "Two ideas", "text": ideas(lead) if lead.get("id") else "Here are two ideas I'd start with: ..."},
        {"label": "Results", "text": "[[PROOF]]"},
        {"label": "Ask for email", "text": "What's the best email for the calendar invite?"},
        {"label": "Thanks, bye", "text": "No problem at all, thank you for letting me know 🙏 Wishing you a great season!"},
    ]


def results(days=30):
    """Per first message (template): sent, delivered, read, replied. Shows which one to keep."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    ins = {}
    for r in crm.q("SELECT phone, at, text FROM wa_msgs WHERE dir='in' ORDER BY at"):
        if r["phone"] not in ins and funnel.classify(r["text"]) != "auto":   # a business's automatic greeting is not a reply
            ins[r["phone"]] = r["at"]
    out = {}
    for r in crm.q("SELECT template, status, phone, at FROM wa_msgs WHERE dir='out' AND template<>'' AND at>=?", (since,)):
        o = out.setdefault(r["template"], {"name": r["template"], "sent": 0, "delivered": 0, "read": 0, "failed": 0, "replied": 0})
        o["sent"] += 1
        o["failed"] += r["status"] == "failed"
        o["delivered"] += r["status"] in ("delivered", "read")
        o["read"] += r["status"] == "read"
        o["replied"] += bool(ins.get(r["phone"]) and ins[r["phone"]] > r["at"])
    rows = sorted(out.values(), key=lambda x: -x["sent"])
    held = crm.q("SELECT COUNT(*) n FROM activity WHERE action='WhatsApp not delivered' AND detail LIKE '%Meta held%' AND created_at>=?", (since,), one=True)["n"]
    return {"days": days, "rows": rows, "held": held, "link": "https://wa.me/%s?text=%s" % (
        "[[WA]]", urllib.parse.quote("Hi [[OWNER]], I'd like more enquiries from Facebook and Instagram ads"))}
