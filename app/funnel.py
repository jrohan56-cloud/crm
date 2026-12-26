#!/usr/bin/env python3
"""The money funnel: lead -> contacted -> replied -> call booked -> proposal -> paid.

Works like the reply desk in Instantly / Smartlead: every reply is read and labelled, sorted by how close it is to
money, and gets a ready answer with two real free times from Calendly. You press Send. Nothing here sends on its own
unless 'auto_reply_on' is switched on (then only a first answer to someone who clearly said yes or asked the price).

CLI:  funnel.py queue | stats | classify "text" | slots LEAD_ID | verify-list | verify-save | owners N [--dry]
"""
import functools
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crm  # noqa: E402
import convo  # noqa: E402
import localtime  # noqa: E402
import social

BOOK = "[[BOOK]]"
HOT = ("call", "interested", "price", "question")
WHATSAPP_WINDOW_H = 23

LABELS = [  # first match wins
    ("choice", r"^\s*[123]\s*[.)!]?\s*$"),       # answered "1", "2" or "3" to a question email
    ("other", r"\bnot (so |really |too )?sure\b|\bunsure\b|\bwho is this\b|wrong (number|person)"),
    ("auto", r"welcome to|thank(s| you) for (contacting|reaching out to|your (email|message|enquiry|inquiry)|messaging)|"
             r"how can we help|we will (do our best|get back|reply|respond)|we'll (get back|be in touch)|out of (the )?office|"
             r"automatic reply|auto.?reply|business hours|currently (away|closed|unavailable)|room number"),
    ("no", r"\bnot interested\b|no,? thank|no thanks|unsubscribe|remove me|stop (messag|email|contact)|^\s*stop\b|"
           r"\bdeclined\b|not looking for|don'?t (need|want)|we('re| are) (all )?(set|good|fine|sorted)|already (have|work|using)|"
           r"not (a|the right) fit|\bno\b\s*[.!]?\s*$"),
    ("later", r"not (right )?now|maybe later|next (month|quarter|year|spring|summer)|in the (future|new year)|"
              r"keep (this|you|your \w+) in mind|check back|circle back|after (the )?(holidays|christmas|new year)|too busy"),
    ("call", r"\b(call|phone|ring) (me|us|the office|my|our)\b|give (me|us) a call|call the office|can (you|we) (call|talk|chat|speak)|"
             r"(happy|free|available) to (talk|chat|speak|meet)|book a (call|time|meeting)|what time|which day"),
    ("price", r"\bprice|pricing|\bcost|charges?\b|\bfees?\b|how much|\brates?\b|budget|quote"),
    ("interested", r"\byes\b|\byeah\b|\bsure\b|tell me more|interested|more (info|information|details)|hear more|wants to hear|"
                   r"send (it|me|over|the|through)|sounds (good|great|interesting)|go ahead|please do|\bok(ay)?\b|love to|let'?s"),
    ("question", r"\?|how (do|does|would|did)|what (do|does|is|are)|where (are|is)|who (are|is)"),
]
LABEL_TEXT = {"choice": "Picked an answer (1, 2 or 3)", "call": "Wants a call", "interested": "Interested", "price": "Asked the price", "question": "Asked a question",
              "later": "Not now", "no": "Said no", "auto": "Automatic message", "other": "Replied", "nudge": "Went quiet",
              "proposal": "Proposal sent", "met": "Call done"}


@functools.lru_cache(maxsize=4000)  # the same messages are read again on every page load
def classify(text):
    t = re.sub(r"\s+", " ", (text or "").replace("’", "'")).strip()
    for label, rx in LABELS:
        if re.search(rx, t, re.I):
            return label
    return "other"


def init():
    crm.q("CREATE TABLE IF NOT EXISTS funnel_state(key TEXT PRIMARY KEY, until TEXT DEFAULT '', mark TEXT DEFAULT '', "
          "updated_at TEXT DEFAULT '')", commit=True)


def state(key):
    return crm.q("SELECT * FROM funnel_state WHERE key=?", (key,), one=True)


def set_state(key, until="", mark=""):
    crm.q("INSERT OR REPLACE INTO funnel_state(key,until,mark,updated_at) VALUES(?,?,?,?)",
          (key, until, mark, crm.now()), commit=True)


# ------------------------------------------------------------------ free times from Calendly
_slots = {"at": 0, "times": []}


def refresh_slots():
    token = (crm.settings().get("calendly_token") or "").strip()
    if not token:
        return []
    me = crm._calendly("/users/me", token)["resource"]["uri"]
    evs = crm._calendly("/event_types?active=true&count=50&user=" + urllib.parse.quote(me, safe=""), token)["collection"]
    ev = next((e for e in evs if (e.get("scheduling_url") or "").rstrip("/") == BOOK), evs[0] if evs else None)
    if not ev:
        return []
    f = "%Y-%m-%dT%H:%M:%SZ"
    a = datetime.now(timezone.utc) + timedelta(hours=3)
    r = crm._calendly("/event_type_available_times?event_type=%s&start_time=%s&end_time=%s" % (
        urllib.parse.quote(ev["uri"], safe=""), a.strftime(f), (a + timedelta(days=6, hours=20)).strftime(f)), token)
    _slots["times"] = [x["start_time"] for x in r["collection"] if x.get("status") == "available"]
    _slots["at"] = time.time()
    return _slots["times"]


def two_times(lead):
    """Two free times in the lead's own working hours, on different days: 'Tue 15 Dec at 10:00am'."""
    tz, out, days = ZoneInfo(localtime.tz_of(lead)), [], set()
    today = datetime.now(tz).date()
    for s in _slots["times"]:
        t = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz)
        if t.weekday() > 4 or not 9 <= t.hour < 17 or t.date() in days or t.date() == today or (not out and t.hour < 10):
            continue
        if out and t.hour < 13 and any(x for x in _slots["times"] if datetime.fromisoformat(
                x.replace("Z", "+00:00")).astimezone(tz).date() == t.date() and 13 <= datetime.fromisoformat(
                x.replace("Z", "+00:00")).astimezone(tz).hour < 17):
            continue  # first time in the morning, second one in the afternoon
        days.add(t.date())
        out.append(t.strftime("%A ") + str(t.day) + t.strftime(" %b at ") + t.strftime("%I:%M%p").lstrip("0").lower())
        if len(out) == 2:
            break
    return out


# ------------------------------------------------------------------ ready answers
def _first(lead):
    n = re.sub(r"\(.*?\)", "", lead.get("name") or "").strip()
    return n.split()[0] if n and not re.search(r"\b(llc|inc|ltd|group|design|heating|realty|homes)\b", n, re.I) else ""


def roof_fee():
    s = crm.settings()
    return "$" + format(int(float(s.get("roof_fee") or s.get("goal_fee") or 1000)), ",")


REASONS = ["Not the right time", "Already have someone", "Tried ads, no luck", "Budget is tight", "Something else"]


def why_text(lead, name=True):
    """Your words for a "not interested": ask the reason before closing the chat."""
    f = _first(lead) if name else ""
    return ("No problem at all%s! But before I close the chat, may I know the reason? Just so you know: you get qualified leads, "
            "or you don't pay my fee. 🙂" % (" " + f if f else ""))


def draft(label, lead, nth=0):
    s = crm.settings()
    first = _first(lead)
    hi = "Hi %s," % first if first else "Hi,"
    co = crm.clean_company(lead.get("company")) or "your business"
    town = (lead.get("city") or "").split(",")[0].strip() or "your area"
    idea = (crm.niche_text(crm.IDEA, lead) or "a short video of one real project, shown only to people nearby, with a 3-question form"
            ).replace("{town}", town)
    t = two_times(lead)
    when = ("Would %s or %s work for you (your time)? If not, pick any time here: %s" % (t[0], t[1], BOOK)) if len(t) == 2 \
        else "You can pick a time that suits you here: %s" % BOOK
    fee = "$" + format(int(float(s.get("goal_fee") or 1000)), ",")
    d = {
        "call": "%s\n\nHappy to. What's the best number, and is there a time that suits you? %s\n\n[[OWNER]]" % (hi, when),
        "callback": "%s\n\nSorry, I said I'd call and I haven't yet. Is today or tomorrow better, and is the office number still the best one?"
                    "\n\n[[OWNER]]" % hi,
        "interested": "%s\n\nThanks for coming back to me. Here's what I'd start with for %s: %s.\n\n"
                      "Before I go further I'd like to hear what a good job looks like for you, so I don't send you the wrong people. "
                      "Fifteen minutes is enough. %s\n\n[[OWNER]]" % (hi, co, idea, when),
        "price": "%s\n\nFair question. My fee is %s a month with no setup fee, and the ad budget goes straight to Meta, not through me. "
                 "We agree a number of leads before we start, and if I don't reach it you don't pay the fee.\n\n"
                 "What I can't tell you yet is what budget makes sense for %s in %s. That takes a 15-minute chat. %s\n\n[[OWNER]]"
                 % (hi, fee, co, town, when),
        "question": "%s\n\nGood question. [answer it in one or two lines]\n\nIf it's easier to talk it through, %s\n\n[[OWNER]]"
                    % (hi, when[0].lower() + when[1:]),
        "later": "%s\n\nNo problem at all, thanks for telling me. I'll check in again in a few weeks. "
                 "If things change before then, just reply here.\n\n[[OWNER]]" % hi,
        "no": "%s\n\n%s\n\nIs it the timing, already having someone for your ads, a bad experience with ads before, or the budget? "
              "A word or two is plenty.\n\n[[OWNER]]" % (hi, why_text(lead, False).replace("No problem at all", "No problem at all, thanks for letting me know", 1)),
        "other": "%s\n\nThanks for getting back to me. [answer their message]\n\n[[OWNER]]" % hi,
        "proposal": [
            "%s\n\nDid the proposal make sense for %s, or is something off: the budget, the areas, or the timing? "
            "Tell me which and I'll rework it.\n\n[[OWNER]]" % (hi, co),
            "%s\n\nI don't want to keep chasing you, so a simple one: is this still something you want to do, or should I leave it "
            "for now? Either answer is fine.\n\nIf it's a yes but the size feels like a lot, we could start with one campaign for "
            "one service and judge it after 30 days.\n\n[[OWNER]]" % hi,
        ][min(nth, 1)],
        "nudge": [
            "%s\n\nDid my last message reach you? I was thinking about %s again, and I'd still start with %s.\n\n%s\n\n[[OWNER]]"
            % (hi, co, idea, when),
            "%s\n\nIs getting more enquiries still on your list for %s, or has something else taken over? "
            "Happy to pick it up later if now's not the time.\n\n[[OWNER]]" % (hi, co),
        ][min(nth, 1)],
        "choice": "%s\n\nThanks for answering, that really helps. Based on that, here's what I'd start with for %s: %s.\n\n%s\n\n[[OWNER]]" % (hi, co, idea, when),
        "met": "%s\n\nGood talking to you. I'll put what we discussed into a short proposal and send it over. "
               "If anything else comes to mind, reply here and I'll include it.\n\n[[OWNER]]" % hi,
    }
    if crm.is_roofing(lead):   # a flat monthly fee for exclusive appointments; sent by itself only once roof_fee is set
        d["price"] = ("%s\n\nFair question. It's a flat monthly fee of %s, not a charge per appointment, and there's no setup fee. The ad budget is separate "
                      "and goes straight to Meta.\n\nEvery appointment is yours only. We agree the number for the month before we start, and if I don't reach it you don't pay my fee.\n\n"
                      "How many appointments make sense depends on the areas you cover. %s\n\n[[OWNER]]" % (hi, roof_fee(), when))
    return d.get(label) or d["other"]


# ------------------------------------------------------------------ who needs you now
def _hours(at):
    try:
        return max(0, (datetime.now() - datetime.strptime(at[:16], "%Y-%m-%d %H:%M")).total_seconds() / 3600)
    except Exception:
        return 0


RANK = {"call": 0, "price": 1, "interested": 1, "met": 2, "proposal": 3, "question": 4, "nudge": 5, "other": 6, "later": 7, "no": 8}


# lines WhatsApp adds around a call, they aren't messages from a person
NOT_A_MESSAGE = ("Allowed you to call them", "[call_permission_reply]")


def last_in_id(key):
    r = crm.q("SELECT MAX(id) n FROM messages WHERE thread_key=? AND direction='in' AND text NOT IN (?,?)", (key,) + NOT_A_MESSAGE, one=True)
    return r and r["n"]


def queue():
    c = convo.db()
    items, leads_in = [], set()
    today = crm.today()
    known = {r["key"]: r for r in crm.q("SELECT * FROM funnel_state")}  # read once, not for every conversation
    state = known.get

    def hidden(key, mark):
        st = state(key)
        return bool(st and ((st["until"] and st["until"] > today) or (st["mark"] and st["mark"] == mark)))

    def push(key, label, lead, channel, text, at, mark, nth=0, url="", kind="reply"):
        if hidden(key, mark):
            return
        lead = lead or {}
        phone = lead.get("whatsapp") or lead.get("phone") or ""
        h = _hours(at)
        social_ = channel in ("instagram", "facebook")
        can = (channel == "email" and bool(lead.get("email"))) or (channel == "whatsapp" and kind == "reply" and h < WHATSAPP_WINDOW_H) \
            or (social_ and social.can_send(key))
        if lead.get("id"):
            leads_in.add(lead["id"])
        items.append({"key": key, "kind": kind, "label": label, "label_text": LABEL_TEXT.get(label, label), "lead_id": lead.get("id"), "category": lead.get("category") or "",
                      "who": crm.leadname(lead) if hasattr(crm, "leadname") else (lead.get("company") or lead.get("name") or ""),
                      "name": _first(lead), "city": lead.get("city") or "", "channel": channel, "text": text, "at": at,
                      "hours": round(h, 1), "mark": mark, "url": url, "phone": phone, "can_send": can,
                      "stopped": bool(lead.get("do_not_contact")),
                      "window_closed": channel == "whatsapp" and kind == "reply" and h >= WHATSAPP_WINDOW_H,
                      "draft": (social.answer("nudge" if kind == "nudge" else social.label_of(text), lead) if social_ else "") or draft("callback" if kind == "nudge" and label == "call" else kind if kind in ("nudge", "proposal", "met") else label, lead, nth)})

    for t in c.execute("SELECT * FROM threads WHERE last_in<>''").fetchall():
        msgs = c.execute("SELECT * FROM messages WHERE thread_key=? ORDER BY id", (t["key"],)).fetchall()
        ins = [m for m in msgs if m["direction"] == "in" and m["text"] not in NOT_A_MESSAGE]
        if not ins:
            continue
        last_in = ins[-1]
        if (state(t["key"]) or {}).get("mark") == "done:%s" % last_in["id"]:
            continue  # you marked this done: it stays away until they write again
        run = [last_in]  # everything they said since our last message
        for m in reversed(msgs[:msgs.index(last_in)]):
            if m["direction"] != "in":
                break
            run.insert(0, m)
        labs = [classify(m["text"]) for m in run]
        label = min(labs, key=lambda x: RANK.get(x, 9))
        after = [m for m in msgs if m["id"] > last_in["id"]]
        lead = crm.q("SELECT * FROM leads WHERE id=?", (t["lead_id"],), one=True) if t["lead_id"] else None
        st = (lead or {}).get("status")
        if label == "auto" or t["status"] == "booked" or st in ("Meeting", "Proposal", "Won", "Lost"):
            continue
        text = "\n".join(m["text"] for m in run)
        if not after:
            if t["status"] == "closed" and label not in HOT:
                continue
            push(t["key"], label, lead or {"company": t["who"]}, t["platform"], text, last_in["created_at"], str(last_in["id"]),
                 url=t["url"])
        elif label in HOT and t["status"] != "closed" and len(after) < 4:
            wait = (24, 72, 168)[len(after) - 1]
            if _hours(after[-1]["created_at"]) >= wait:
                push(t["key"], label if label == "call" else "nudge", lead or {"company": t["who"]}, t["platform"], text,
                     last_in["created_at"], str(after[-1]["id"]), nth=len(after) - 1, url=t["url"], kind="nudge")
    for l in crm.q("SELECT l.*, (SELECT MAX(created_at) FROM activity a WHERE a.lead_id=l.id AND a.action='Proposal sent') sent "
                   "FROM leads l WHERE l.status='Proposal' OR (l.status IN ('Contacted','Replied') AND EXISTS "
                   "(SELECT 1 FROM activity a WHERE a.lead_id=l.id AND a.action='Proposal sent'))"):
        if not l["sent"] or l["id"] in leads_in or l["do_not_contact"]:
            continue
        n = crm.q("SELECT COUNT(*) n, MAX(created_at) at FROM activity WHERE lead_id=? AND action IN "
                  "('Follow-up sent','Email sent') AND created_at>?", (l["id"], l["sent"]), one=True)
        last = max(l["sent"], n["at"] or "")
        if _hours(last) >= 72 and n["n"] < 4:
            push("proposal:%d" % l["id"], "proposal", l, "email", "Your proposal went out on %s and they haven't answered yet."
                 % l["sent"][:10], last, last, nth=1 if _hours(l["sent"]) > 144 else 0, kind="proposal")
    for l in crm.q("SELECT * FROM leads WHERE status='Meeting' AND next_follow_up<>'' AND next_follow_up<?", (today,)):
        push("met:%d" % l["id"], "met", l, "email", "The call was on %s. Send the proposal while it's fresh." % l["next_follow_up"],
             l["next_follow_up"] + " 12:00", l["next_follow_up"], kind="met")
    c.commit()
    c.close()
    items.sort(key=lambda i: (i["stopped"], RANK.get(i["label"], 9), i["hours"]))
    return items


# ------------------------------------------------------------------ actions (only when you press a button)
def _send_email(lead, text):
    s = dict(crm.settings(), email_footer="")  # a real conversation, so no marketing footer
    prev = crm.q("SELECT source FROM messages WHERE thread_key=? AND direction='in' AND source LIKE 'email:%' ORDER BY id DESC LIMIT 1",
                 ("email:lead:%d" % lead["id"],), one=True)
    ref = prev["source"][6:] if prev else (lead.get("thread_msgid") or "")
    subj = lead.get("thread_subject") or "%s and Meta ads" % (crm.clean_company(lead.get("company")) or "Your enquiries")
    if ref and not subj.lower().startswith("re:"):
        subj = "Re: " + subj
    msg = crm.build_msg(s, lead["email"], subj, text)
    del msg["List-Unsubscribe"]
    if ref:
        msg["In-Reply-To"] = ref
        msg["References"] = ref
    server = crm.smtp_connect(s)
    try:
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def send(key, text, sender="owner", mark=""):
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a message first.")
    if re.search(r"\[(answer)[^\]]*\]", text):
        raise ValueError("Fill in the part in [brackets] first.")
    it = next((i for i in queue() if i["key"] == key), None)
    if not it:
        raise ValueError("This one is no longer waiting. Refresh the page.")
    if not it["can_send"]:
        raise ValueError("This one can't be sent from here. Copy it and open the chat.")
    if it["stopped"]:
        raise ValueError("They asked not to be contacted.")
    lead = crm.q("SELECT * FROM leads WHERE id=?", (it["lead_id"],), one=True)
    if it["channel"] in ("instagram", "facebook"):
        social.send(key, text, sender)
    elif it["channel"] == "whatsapp":
        import wa
        wa.reply(lead["id"], text, sender)
    else:
        _send_email(lead, text)
        convo.record_out("email", lead["id"], text, who=lead["email"], sender=sender, source="funnel")
        crm.log(lead["id"], "email", "Follow-up sent" if it["kind"] != "reply" else "Email reply sent", text[:300])
    set_state(key, mark=it["mark"])


def done(key, action, mark="", days=0):
    """done = nothing more to do; sent = you answered in the app; snooze = later; no = close; booked = call agreed."""
    lid = int(key.split(":")[-1]) if key.split(":")[-1].isdigit() and ("lead" in key or key.startswith(("proposal", "met"))) else None
    platform = key.split(":")[0]
    if action == "snooze":
        until = (datetime.now() + timedelta(days=int(days or 3))).strftime("%Y-%m-%d")
        set_state(key, until=until)
        if lid:  # this list brings it back on that day, so the date isn't needed twice
            crm.q("UPDATE leads SET next_follow_up='' WHERE id=?", (lid,), commit=True)
        return
    if action == "sent" and platform in convo.PLATFORMS:
        c = convo.db()
        t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
        if t:
            convo.add(c, t, "out", "owner", "(answered in the app)", "funnel")
        c.commit()
        c.close()
    elif action == "no":
        crm.q("UPDATE threads SET status='closed' WHERE key=?", (key,), commit=True)
        if lid:
            crm.set_status(lid, "Lost")
    elif action == "booked":
        crm.q("UPDATE threads SET status='booked' WHERE key=?", (key,), commit=True)
        if lid:
            crm.set_status(lid, "Meeting")
            crm.log(lid, "meeting", "Meeting booked", "Marked by you in the funnel")
    if lid and action in ("done", "sent", "no"):
        crm.q("UPDATE leads SET next_follow_up='' WHERE id=?", (lid,), commit=True)
    n = last_in_id(key)
    set_state(key, mark="done:%s" % n if n else mark or "done")


# ------------------------------------------------------------------ numbers
OUT = ("Email sent", "LinkedIn connection request", "LinkedIn message sent", "Instagram DM sent", "Facebook message sent", "WhatsApp sent")


def stats():
    one = lambda sql, a=(): crm.q(sql, a, one=True)["n"]
    c = convo.db()
    rep, pos, by = set(), set(), {}
    for m in c.execute("SELECT t.key, t.platform, t.lead_id, m.text FROM messages m JOIN threads t ON t.key=m.thread_key WHERE m.direction='in'"):
        lab, who = classify(m["text"]), m["lead_id"] or m["key"]
        if lab == "auto":
            continue
        rep.add(who)
        by.setdefault(m["platform"], set()).add(who)
        if lab in ("call", "price", "interested"):
            pos.add(who)
    c.commit()
    c.close()
    for r in crm.q("SELECT DISTINCT lead_id FROM activity WHERE action='Email reply received'"):
        rep.add(r["lead_id"])
        by.setdefault("email", set()).add(r["lead_id"])
    ph = ",".join("?" * len(OUT))
    booked = one("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE action LIKE 'Meeting booked%'")
    prop = one("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE action='Proposal sent'")
    won = crm.q("SELECT COUNT(*) n, COALESCE(SUM(deal_value),0) v FROM leads WHERE status='Won'", one=True)
    channels = []
    for ch, acts in (("email", OUT[:1]), ("linkedin", OUT[1:3]), ("instagram", OUT[3:4]), ("facebook", OUT[4:5]), ("whatsapp", OUT[5:])):
        n = one("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE action IN (%s)" % ",".join("?" * len(acts)), acts)
        channels.append({"channel": ch, "contacted": n, "replied": len(by.get(ch, ()))})
    variants = []
    for pre, name in (("A1.", "A: plan offer (stopped)"), ("B1.", "B: 50 leads in 30 days"), ("C1.", "C: human question")):
        ids = [r["lead_id"] for r in crm.q("SELECT DISTINCT lead_id FROM activity WHERE action='Email sent' AND detail LIKE ?", (pre + "%",))]
        variants.append({"name": name, "sent": len(ids), "replied": len(set(ids) & by.get("email", set()))})
    s = crm.settings()
    new = crm.q("SELECT email_status s, COUNT(*) n FROM leads WHERE status='New' AND email<>'' AND COALESCE(do_not_contact,0)=0 GROUP BY 1")
    return {"steps": [{"k": "Leads found", "n": one("SELECT COUNT(*) n FROM leads")},
                      {"k": "Contacted", "n": one("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE action IN (%s)" % ph, OUT)},
                      {"k": "Replied", "n": len(rep)}, {"k": "Interested", "n": len(pos)}, {"k": "Calls booked", "n": booked},
                      {"k": "Proposals", "n": prop}, {"k": "Clients", "n": won["n"]}],
            "won_value": won["v"], "fee": float(s.get("goal_fee") or 1000), "goal": float(s.get("goal_amount") or 10000),
            "channels": channels, "variants": variants, "auto": s.get("auto_reply_on") == "1",
            "ready": sum(r["n"] for r in new if r["s"] == "valid"), "checking": sum(r["n"] for r in new if r["s"] != "valid"),
            "named": one("SELECT COUNT(*) n FROM leads WHERE status='New' AND trim(COALESCE(name,''))<>''"),
            "new": one("SELECT COUNT(*) n FROM leads WHERE status='New'"),
            "emails_today": crm.emails_sent_today(), "slots": len(_slots["times"])}


# ------------------------------------------------------------------ alert to your own inbox, optional first answer
def alerts():
    """Email yourself once for each new reply worth money."""
    hot = [i for i in queue() if i["kind"] == "reply" and i["label"] in HOT and not i["stopped"] and i["hours"] < 48]
    fresh = [i for i in hot if not state("alert:%s:%s" % (i["key"], i["mark"]))]
    if not fresh:
        return 0
    s = dict(crm.settings(), email_footer="")
    body = "\n\n----------\n\n".join("%s: %s (%s)\nThey said: %s\n\nReady answer:\n%s" % (
        i["label_text"], i["who"], i["channel"], i["text"][:400], i["draft"]) for i in fresh)
    msg = crm.build_msg(s, s["smtp_email"], "Reply now: %s (%s)" % (fresh[0]["who"], fresh[0]["label_text"]),
                        body + "\n\nOpen your funnel: " + (os.environ.get("CRM_APP_URL") or "http://localhost:8765") + "/#home")
    server = crm.smtp_connect(s)
    server.send_message(msg)
    for i in fresh:
        set_state("alert:%s:%s" % (i["key"], i["mark"]), mark="1")
    try:
        server.quit()
    except Exception:
        pass
    return len(fresh)


def flows_on():
    return crm.settings().get("wa_flows_on", "1") == "1"   # WhatsApp answers then come from flows.py


def auto_answer():
    """Off unless you switch it on: one answer to a clear yes or a price question, 4+ minutes after it arrived."""
    if crm.settings().get("auto_reply_on") != "1":
        return 0
    n = 0
    for i in queue():
        said_no = any(classify(x) == "no" for x in i["text"].split("\n"))
        if i["channel"] in (("email",) if flows_on() else ("email", "whatsapp")) and i["kind"] == "reply" and i["label"] in ("interested", "price") and i["can_send"] and not i["stopped"] and not said_no \
                and not (i["label"] == "price" and crm.is_roofing(i) and not crm.settings().get("roof_fee")) \
                and 0.06 < i["hours"] < 12 and not state("auto:" + i["key"]):
            import showup
            if i.get("lead_id") and showup.upcoming(i["lead_id"]):
                showup.confirm_by_reply(i["lead_id"])   # "YES" to the booking email: a confirmation, not a sales answer
                continue
            t = crm.q("SELECT status FROM threads WHERE key=?", (i["key"],), one=True)
            if t and t["status"] == "active":
                set_state("auto:" + i["key"], mark="1")  # marked first: never twice, even if the send fails half-way
                try:
                    send(i["key"], i["draft"], sender="autopilot")
                    n += 1
                except Exception as e:
                    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('funnel_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
                    if crm.not_sent(e):     # no connection: answer when it is back
                        crm.q("DELETE FROM funnel_state WHERE key=?", ("auto:" + i["key"],), commit=True)
                        break
    return n


# ------------------------------------------------------------------ mailbox checks done by the Mac (Google blocks port 25)
RECHECK = ("couldn't look up the domain%", "mail server didn't answer%", "waiting for the mailbox check%")


def verify_list(n=60):
    return crm.q("SELECT id, email FROM leads WHERE status='New' AND email<>'' AND COALESCE(do_not_contact,0)=0 AND "
                 "email_status='unknown' AND (%s) ORDER BY id DESC LIMIT ?" % " OR ".join(["email_check LIKE ?"] * len(RECHECK)),
                 RECHECK + (n,))


def verify_save(rows):
    for r in rows:
        crm.q("UPDATE leads SET email_status=?, email_check=?, email_checked_at=? WHERE id=? AND lower(email)=lower(?)",
              (r["status"], "checked from this computer: " + r["reason"], crm.now(), r["id"], r["email"]), commit=True)
    return len(rows)


def worker():
    init()
    time.sleep(40)
    last_slots = 0
    while True:
        for job in (lambda: refresh_slots() if time.time() - last_slots > 1200 else None, alerts, auto_answer, owners_step):
            try:
                job()
            except Exception as e:
                crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('funnel_status',?)",
                      ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
        last_slots = _slots["at"]
        time.sleep(120)


def owners_step(n=4):
    import owners
    for l in crm.q("SELECT * FROM leads WHERE status='New' AND trim(COALESCE(name,''))='' AND website<>'' AND "
                   "COALESCE(do_not_contact,0)=0 AND NOT EXISTS (SELECT 1 FROM funnel_state f WHERE f.key='owner:'||leads.id) "
                   "ORDER BY CASE email_status WHEN 'valid' THEN 0 ELSE 1 END, id DESC LIMIT ?", (n,)):
        set_state("owner:%d" % l["id"], mark="tried")
        r = owners.find(l)
        if r:
            crm.q("UPDATE leads SET name=? WHERE id=? AND trim(COALESCE(name,''))=''", (r["name"], l["id"]), commit=True)
            crm.log(l["id"], "system", "Owner name found", "%s (%s) %s" % (r["name"], r["why"], r["url"]))


if __name__ == "__main__":
    init()
    a = sys.argv[1:] or ["queue"]
    if a[0] == "queue":
        refresh_slots()
        print(json.dumps(queue(), indent=1))
    elif a[0] == "stats":
        print(json.dumps(stats(), indent=1))
    elif a[0] == "classify":
        print(classify(a[1]))
    elif a[0] == "slots":
        refresh_slots()
        print(two_times(crm.q("SELECT * FROM leads WHERE id=?", (a[1],), one=True)))
    elif a[0] == "verify-list":
        print(json.dumps(verify_list()))
    elif a[0] == "verify-save":
        print(verify_save(json.load(sys.stdin)))
    elif a[0] == "owners":
        import owners
        for l in crm.q("SELECT * FROM leads WHERE status='New' AND trim(COALESCE(name,''))='' AND website<>'' ORDER BY random() LIMIT ?", (int(a[1]),)):
            print(l["id"], l["company"], "|", l["email"], "->", owners.find(l))
