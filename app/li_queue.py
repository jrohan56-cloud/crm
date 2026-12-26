#!/usr/bin/env python3
"""The rules behind "LinkedIn today": who to connect with, message and follow up, and the safe daily limits.
It never touches LinkedIn itself: you press send there."""
import datetime
import json
import os
import re
import sqlite3
import sys

import crm

DB = crm.DB_PATH
STATE = os.path.join(crm.DATA, "linkedin_state.json")
LIMITS = {"connect": 25, "message": 25, "comment": 15, "like": 15, "followup": 25}
WEEKLY_INVITE_CAP = 100  # rolling 7 days; LinkedIn warns and restricts accounts somewhere above ~100
FOLLOWUP_GAPS = [2, 4, 7]  # days after the previous message: 1 the offer, 2 proof, 3 a last friendly note; then stop
ENGAGE_GAP_DAYS = 10
# The CRM's "Copy & open LinkedIn" button used to log these as messages although nothing was sent (company pages can't be messaged)
NOT_SENT = " AND COALESCE(detail,'') NOT LIKE 'LinkedIn connection note%'"
# a lead with any of these is already being worked; a like or comment alone is only warming up
WORKED = ("EXISTS (SELECT 1 FROM activity a WHERE a.lead_id = %s.id AND a.channel = 'linkedin' "
          "AND a.action NOT IN ('LinkedIn comment','LinkedIn like')" + NOT_SENT + ")")
STALE_INVITE_DAYS = 21  # withdraw invites older than this (keeps the pending pile small)
LABELS = {
    "connect": "LinkedIn connection request",
    "accepted": "LinkedIn connection accepted",
    "message": "LinkedIn message sent",
    "followup": "LinkedIn follow-up sent",
    "comment": "LinkedIn comment",
    "like": "LinkedIn like",
    "reply": "LinkedIn reply received",
    "withdrawn": "LinkedIn invite withdrawn",
}
OPEN_STATUSES = ("New", "Contacted")


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def today():
    return datetime.date.today().isoformat()


def load_state():
    try:
        s = json.load(open(STATE))
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("bad_profiles", {})
    s.setdefault("paused_until", "")
    s.setdefault("pause_reason", "")
    return s


def save_state(s):
    json.dump(s, open(STATE, "w"), indent=2)


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def out(x):
    print(json.dumps(x, indent=2, ensure_ascii=False))


def first_name(name):
    n = (name or "").strip()
    if not n or "," in n or "&" in n:
        return ""  # unknown -> take it from their LinkedIn profile
    return n.split(" ")[0]


def lead_dict(r):
    d = dict(r)
    d["first_name"] = first_name(d.get("name"))
    return d


def paused():
    s = load_state()
    if s["paused_until"] and s["paused_until"] > now():
        return {"paused_until": s["paused_until"], "reason": s["pause_reason"]}
    return None


def used_today(c):
    rows = c.execute("""SELECT action, COUNT(*) n FROM activity
                        WHERE channel='linkedin' AND substr(created_at,1,10)=? GROUP BY action""",
                     (today(),)).fetchall()
    by = {r["action"]: r["n"] for r in rows}
    return {k: by.get(LABELS[k], 0) for k in LIMITS}


def invites_last_7_days(c):
    since = (datetime.datetime.now() - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
    return c.execute("SELECT COUNT(*) FROM activity WHERE channel='linkedin' AND action=? AND created_at>=?",
                     (LABELS["connect"], since)).fetchone()[0]


def connects_left_today(c):
    return max(0, min(LIMITS["connect"] - used_today(c)["connect"], WEEKLY_INVITE_CAP - invites_last_7_days(c)))


# ---------- queues ----------

def pick(n):
    bad = set(map(str, load_state()["bad_profiles"]))
    c = db()
    rows = c.execute(
        f"""SELECT l.id, l.name, l.company, l.city, l.category, l.linkedin, l.status, l.website
            FROM leads l
            WHERE l.linkedin LIKE '%linkedin.com/in/%'
              AND l.status IN {OPEN_STATUSES} AND COALESCE(l.do_not_contact,0) = 0
              AND NOT {WORKED.replace('%s', 'l')}
            ORDER BY (l.category='Roofing') DESC, (l.status='New') DESC, l.id LIMIT ?""", (n + 40,)).fetchall()
    out([lead_dict(r) for r in rows if str(r['id']) not in bad and not COMPANYISH.search(r["linkedin"].split("/in/")[-1])][:n])


# a /in/ profile whose address reads like a business ("nortons-real-estate-agency") is rarely answered: people connect with people
COMPANYISH = re.compile(r"realty|real-?estate|propert|agency|group|homes|llc|inc\b|team|interiors|studio|roofing|construct|services|company|ltd|rentals|hvac", re.I)


def _last(c, lead_id, action):
    r = c.execute("SELECT MAX(created_at) FROM activity WHERE lead_id=? AND channel='linkedin' AND action=?" + NOT_SENT,
                  (lead_id, LABELS[action])).fetchone()[0]
    return r or ""



def chat(c, platform, lid):
    """(may the autopilot write in this chat?, did they ever answer?)"""
    t = c.execute("SELECT status, last_in FROM threads WHERE key=?", ("%s:lead:%s" % (platform, lid),)).fetchone()
    return (not t or t["status"] == "active"), bool(t and t["last_in"])


def _worked_leads(c):
    return [r[0] for r in c.execute(
        "SELECT DISTINCT lead_id FROM activity WHERE channel='linkedin' ORDER BY lead_id").fetchall()]


def _lead(c, lid):
    return lead_dict(c.execute("SELECT id,name,company,category,city,linkedin,status FROM leads WHERE id=?",
                               (lid,)).fetchone())


def _queues(c):
    pend, to_msg, fups = [], [], []
    for lid in _worked_leads(c):
        t = {k: _last(c, lid, k) for k in LABELS}
        if not c.execute("SELECT 1 FROM leads WHERE id=?", (lid,)).fetchone():
            continue
        L = _lead(c, lid)
        if L["status"] not in OPEN_STATUSES or t["reply"]:
            continue  # replied or moved on in the pipeline -> stop the sequence
        if t["connect"] and not t["accepted"] and not t["withdrawn"] and not t["message"]:
            age = (datetime.datetime.now() - datetime.datetime.strptime(t["connect"], "%Y-%m-%d %H:%M")).days
            L.update(sent=t["connect"], days_waiting=age, withdraw_suggested=age >= STALE_INVITE_DAYS)
            pend.append(L)
            continue
        may, answered = chat(c, "linkedin", lid)
        if not may or answered or "/in/" not in (L["linkedin"] or ""):
            continue  # you have this chat, or it is a company page
        if t["accepted"] and not t["message"]:
            L.update(accepted=t["accepted"])
            to_msg.append(L)
        elif t["message"]:
            n = c.execute("SELECT COUNT(*) FROM activity WHERE lead_id=? AND channel='linkedin' AND action=?",
                          (lid, LABELS["followup"])).fetchone()[0]
            last = max(t["message"], t["followup"])
            if n < len(FOLLOWUP_GAPS) and last <= (datetime.datetime.now() - datetime.timedelta(days=FOLLOWUP_GAPS[n])).strftime("%Y-%m-%d %H:%M"):
                r = c.execute("SELECT detail FROM activity WHERE lead_id=? AND channel='linkedin' AND action IN (?,?) ORDER BY id DESC LIMIT 1",
                              (lid, LABELS["message"], LABELS["followup"])).fetchone()
                L.update(step=n + 1, last_sent=last, last_text=r["detail"] if r else "")
                fups.append(L)
    return pend, to_msg, fups


def engage(n):
    """Warmest first: connected and quiet, then invite pending, then the next people to connect with."""
    c = db()
    since = (datetime.datetime.now() - datetime.timedelta(days=ENGAGE_GAP_DAYS)).strftime("%Y-%m-%d %H:%M")
    bad = set(map(str, load_state()["bad_profiles"]))
    rows = c.execute(
        f"""SELECT l.id, l.name, l.company, l.city, l.category, l.linkedin, l.status,
              CASE WHEN EXISTS (SELECT 1 FROM activity a WHERE a.lead_id=l.id AND a.action='LinkedIn connection accepted') THEN 'connected'
                   WHEN EXISTS (SELECT 1 FROM activity a WHERE a.lead_id=l.id AND a.action='LinkedIn connection request') THEN 'invite pending'
                   ELSE 'not connected yet' END AS stage
            FROM leads l WHERE l.linkedin LIKE '%linkedin.com/in/%' AND COALESCE(l.do_not_contact,0)=0
              AND l.status IN ('New','Contacted','Replied','Meeting','Proposal')
              AND NOT EXISTS (SELECT 1 FROM activity a WHERE a.lead_id=l.id AND a.action IN ('LinkedIn comment','LinkedIn like') AND a.created_at>=?)
            ORDER BY CASE stage WHEN 'connected' THEN 0 WHEN 'invite pending' THEN 1 ELSE 2 END, l.id DESC""", (since,)).fetchall()
    out([lead_dict(r) for r in rows if str(r["id"]) not in bad][:n])


# ---------- logging ----------

def log(lead_id, action, text):
    if action not in LABELS:
        sys.exit("action must be one of: " + "|".join(LABELS))
    p = paused()
    if p and action in LIMITS:
        sys.exit(f"PAUSED until {p['paused_until']} ({p['reason']}). Nothing should be sent.")
    c = db()
    if not c.execute("SELECT 1 FROM leads WHERE id=?", (lead_id,)).fetchone():
        sys.exit(f"no lead {lead_id}")
    if action == "connect" and invites_last_7_days(c) >= WEEKLY_INVITE_CAP:
        print(f"WARNING: {WEEKLY_INVITE_CAP} invites in the last 7 days. Stop sending connection requests until older ones age out.")
    if action in LIMITS and used_today(c)[action] >= LIMITS[action]:
        print(f"WARNING: daily limit for {action} ({LIMITS[action]}) already reached. Stop sending {action}s today.")
    c.execute("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
              (lead_id, "linkedin", LABELS[action], text, now()))
    if action in ("message", "followup"):
        c.execute("UPDATE leads SET last_contacted=? WHERE id=?", (now(), lead_id))
    if action == "message":
        st = c.execute("SELECT status FROM leads WHERE id=?", (lead_id,)).fetchone()
        if st and st["status"] == "New":
            c.execute("UPDATE leads SET status='Contacted' WHERE id=?", (lead_id,))
            c.execute("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
                      (lead_id, "system", "Stage changed", "New → Contacted", now()))
    c.commit()
    print("logged")


def bad_profile(lead_id, reason):
    s = load_state()
    s["bad_profiles"][str(lead_id)] = reason
    save_state(s)
    print("marked bad profile (excluded from pick):", lead_id, reason)


# ---- conversation tracker: every chat message also goes into the CRM's Chats page
_log_activity_only = log


def log(lead_id, action, text, *rest):
    _log_activity_only(lead_id, action, text, *rest)
    try:
        import convo
        if action in ('message', 'followup') and lead_id:
            convo.record_out('linkedin', int(lead_id), text, source="li_queue.py")
        elif action in ('reply',) and lead_id:
            convo.record_in('linkedin', int(lead_id), text, source="li_queue.py")
    except Exception as e:  # never let tracking break a send
        print("note: chat tracking failed:", e)
