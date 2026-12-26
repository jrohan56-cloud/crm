#!/usr/bin/env python3
"""Keeps you posted: what is done today, what is left, and what needs you. Saved in the CRM and sent to your phone."""
import json
import threading
import time
from datetime import datetime

import crm

NAMES = {"whatsapp": "WhatsApp", "email": "Email", "linkedin": "LinkedIn", "instagram": "Instagram", "facebook": "Facebook"}
SUMMARIES = {9: "Plan for today", 13: "Midday update", 18: "Evening update", 22: "End of day"}
QUIET = (23, 7)          # between these hours only people reach you, progress waits in the list
SETTLE = 20 * 60         # a batch counts as finished when nothing was sent for this long
_cache = {"at": 0, "data": None}


def init():
    import convo
    convo.db().close()   # a fresh install: make sure the conversation tables exist before indexing them
    crm.q("CREATE TABLE IF NOT EXISTS notices(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, body TEXT, url TEXT, at TEXT)", commit=True)
    for name, on_ in (("act_lead", "activity(lead_id, action)"), ("act_at", "activity(created_at)"), ("act_action", "activity(action, created_at)"),
                      ("msg_thread", "messages(thread_key, direction)")):
        crm.q("CREATE INDEX IF NOT EXISTS %s ON %s" % (name, on_), commit=True)


def on():
    return (crm.settings().get("updates_on") or "1") == "1"


def quiet(h=None):
    h = datetime.now().hour if h is None else h
    return h >= QUIET[0] or h < QUIET[1]


def tell(title, body, url="#home", tag="", person=False):
    """Saves it in the CRM and sends it to your phone. Progress stays silent at night, people never do."""
    crm.q("INSERT INTO notices(title,body,url,at) VALUES(?,?,?,?)", (title[:120], (body or "")[:500], url, crm.now()), commit=True)
    crm.q("DELETE FROM notices WHERE id<(SELECT MAX(id) FROM notices)-300", commit=True)
    if on() and (person or not quiet()):
        import push
        push.notify(title, body, url, tag or "n%d" % int(time.time()), 86400 if person else 10800)


def waiting():
    """Everything that needs you: answers in the funnel, follow-ups and tasks that are due."""
    import funnel
    t = crm.today()
    people = [i for i in funnel.queue() if not i["stopped"] and i["label"] != "no"]
    ids = {i["lead_id"] for i in people}
    td = crm.today_list()
    return {"people": people, "followups": [l for l in td["followups"] if l["id"] not in ids],
            "tasks": [x for x in td["tasks"] if not x["due"] or x["due"] <= t], "later": [x for x in td["tasks"] if x["due"] and x["due"] > t],
            "scheduled": len(td["scheduled"])}


def progress(fresh=False):
    """What each channel did today and what is left."""
    if not fresh and _cache["data"] and time.time() - _cache["at"] < 45:
        return _cache["data"]
    import wa
    b, s, rows = crm.boost_data(), crm.settings(), []
    paused = {p["channel"]: p["paused"] for p in b["pilots"]}
    if s.get("wa_on") == "1":
        done, plan = wa.sent_today(), int(s.get("wa_daily") or 30)
        rows.append({"k": "whatsapp", "done": done, "plan": plan, "note": ""})
    for k in ("email", "linkedin", "instagram", "facebook"):
        c = b["channels"].get(k)
        if c:
            on_ = b["on"] if k != "email" else s.get("autopilot_on") == "1"
            note = "Paused: " + paused[k] if paused.get(k) else "" if on_ else "Off"
            rows.append({"k": k, "done": c["done"], "plan": c["plan"], "note": note, "low": c["left"] < c["plan"]})
    for r in rows:
        r["name"], r["left"] = NAMES[r["k"]], 0 if r["note"] else max(0, r["plan"] - r["done"])
    d = {"channels": rows, "done": sum(r["done"] for r in rows), "left": sum(r["left"] for r in rows),
         "new_leads": b["new_leads_today"], "replies": b["replies_today"], "booked": b["booked_today"]}
    _cache.update(at=time.time(), data=d)
    return d


def plural(n, one, many=None):
    return "%d %s" % (n, one if n == 1 else many or one + "s")


def summary(hour):
    p, w = progress(True), waiting()
    need = len(w["people"]) + len(w["followups"]) + len(w["tasks"])
    act = [r for r in p["channels"] if not r["note"]]
    if hour == 9:
        lines = ["To send: " + ", ".join("%s %d" % (r["name"], r["left"]) for r in act if r["left"])] if p["left"] else ["Everything planned is already sent"]
        if p["done"]:
            lines.insert(0, "Already sent: %d" % p["done"])
    else:
        lines = ["Done: " + (", ".join("%s %d" % (r["name"], r["done"]) for r in p["channels"] if r["done"]) or "nothing sent yet"),
                 ("Not sent today: " if hour == 22 else "Left: ") + (", ".join("%s %d" % (r["name"], r["left"]) for r in act if r["left"]) or "nothing")]
    if hour != 9:
        lines.append("%s, %s" % (plural(p["replies"], "reply", "replies"), plural(p["booked"], "call booked", "calls booked")))
    stop = [r["name"] for r in p["channels"] if r["note"].startswith("Paused")]
    if stop:
        lines.append("Paused: " + ", ".join(stop))
    lines.append("Waiting for you: %d" % need if need else "Nothing waits for you")
    return ". ".join(lines) + "."


def _load():
    try:
        return json.loads(crm.settings().get("updates_state") or "{}")
    except ValueError:
        return {}


def _save(st):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('updates_state',?)", (json.dumps(st),), commit=True)


SENT = {"whatsapp": ("WhatsApp sent", "WhatsApp not delivered"), "email": ("Email sent",), "linkedin": ("LinkedIn connection request", "LinkedIn message sent"),
        "instagram": ("Instagram DM sent",), "facebook": ("Facebook message sent",)}


def step(now=None):
    """One look at what changed. Each thing is told once, even after a restart."""
    now = now or datetime.now()
    st, t = _load(), now.strftime("%Y-%m-%d")
    top = crm.q("SELECT COALESCE(MAX(id),0) n FROM activity", one=True)["n"]
    top_lead = crm.q("SELECT COALESCE(MAX(id),0) n FROM leads", one=True)["n"]
    if "act" not in st:      # first start: don't retell the past
        st = {"act": top, "lead": top_lead, "day": t, "told": {}, "sums": [h for h in SUMMARIES if h <= now.hour],
              "paused": {r["k"]: r["note"] for r in progress(True)["channels"]}}
        for r in progress()["channels"]:
            st["told"][r["k"]] = r["done"]
        return _save(st)
    if st["day"] != t:
        st.update(day=t, told={}, sums=[])
    # people: at once
    rows = crm.q("SELECT a.*, l.company, l.name FROM activity a LEFT JOIN leads l ON l.id=a.lead_id WHERE a.id>? ORDER BY a.id LIMIT 300", (st["act"],))
    fails = []
    for r in rows:
        a, who, url = r["action"] or "", r["company"] or r["name"] or "Someone", "#lead=%s" % r["lead_id"] if r["lead_id"] else "#home"
        if a.endswith("reply received") and not a.startswith(("WhatsApp", "Auto")):
            tell("💬 %s replied" % who, "%s: %s" % (a.split(" ")[0], r["detail"] or ""), url, person=True)
        elif a.startswith("Meeting booked"):
            tell("📅 Call booked with %s" % who, r["detail"], url, person=True)
        elif a == "LinkedIn connection accepted":
            tell("🤝 %s accepted you on LinkedIn" % who, "You can message them now.", url)
        elif a == "Proposal sent":
            tell("📄 Proposal sent to %s" % who, r["detail"], url)
        elif a in ("Email failed", "Facebook send failed", "Email bounced"):
            fails.append((a, who))
    if rows:
        st["act"] = rows[-1]["id"]
    if fails:
        tell("⚠️ %s" % plural(len(fails), "message wasn't delivered", "messages weren't delivered"), ", ".join(w for _, w in fails[:5]), "#activity")
    # channels: when a batch is finished
    p = progress(True)
    for r in p["channels"]:
        k, told = r["k"], st["told"].get(r["k"], 0)
        if r["note"].startswith("Paused") and st["paused"].get(k) != r["note"]:
            tell("⏸ %s is paused" % r["name"], r["note"][8:], "#boost")
        st["paused"][k] = r["note"]
        if r["done"] <= told:
            continue
        last = crm.q("SELECT MAX(created_at) at FROM activity WHERE created_at LIKE ? AND action IN (%s)" % ",".join("?" * len(SENT[k])),
                     (t + "%",) + SENT[k], one=True)["at"]
        idle = (now - datetime.strptime(last[:16], "%Y-%m-%d %H:%M")).total_seconds() if last else SETTLE
        full = r["done"] >= r["plan"] > told
        if full or idle >= SETTLE:
            tell("✅ %s: %d of %d %s" % (r["name"], r["done"], r["plan"], "done for today" if full else "sent"),
                 "Left today: %d. All channels: %d sent, %d left." % (r["left"], p["done"], p["left"]), "#home", "ch-" + k)
            st["told"][k] = r["done"]
    # new leads: once the batch has settled
    n = crm.q("SELECT COUNT(*) n, MAX(created_at) at FROM leads WHERE id>?", (st["lead"],), one=True)
    if n["n"] and (now - datetime.strptime(n["at"][:16], "%Y-%m-%d %H:%M")).total_seconds() >= SETTLE:
        tell("👥 %s added" % plural(n["n"], "new lead"), "They join the sending list automatically.", "#leads")
        st["lead"] = top_lead
    if now.hour == 19 and st.get("li") != t:     # morning in the US
        st["li"] = t
        import lilist
        d = lilist.today()
        if d["todo"]:
            names = {"message": "to greet", "followup": "follow-ups", "connect": "to connect with", "comment": "to comment on"}
            tell("🔗 LinkedIn: %d ready for you" % d["todo"], ", ".join("%d %s" % (len(g["items"]), names[g["k"]]) for g in d["groups"] if g["k"] in names and g["items"]), "#linkedin", "linkedin")
    for h in sorted(SUMMARIES):
        if h <= now.hour and h not in st["sums"]:
            st["sums"].append(h)
            if now.hour == h:   # after a long stop, don't send old summaries
                tell("📊 " + SUMMARIES[h], summary(h), "#home", "summary")
    _save(st)


def daily(days=30):
    """Messages sent per day and channel, for the dashboard chart."""
    from datetime import datetime, timedelta
    ds = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    out = {d: {"d": d, "email": 0, "followups": 0, "linkedin": 0, "whatsapp": 0, "social": 0} for d in ds}
    kind = {a: "social" if k in ("instagram", "facebook") else k for k, v in SENT.items() for a in v}
    for r in crm.q("""SELECT substr(created_at,1,10) d, action, COALESCE(detail,'') LIKE 'Auto follow-up%%' f, COUNT(*) n FROM activity
                      WHERE created_at>=? AND action IN (%s) GROUP BY 1,2,3""" % ",".join("?" * len(kind)), (ds[0],) + tuple(kind)):
        if r["d"] in out:
            k = kind[r["action"]]
            out[r["d"]]["followups" if k == "email" and r["f"] else k] += r["n"]
    return list(out.values())


def stages():
    n = {r["status"]: r["n"] for r in crm.q("SELECT status, COUNT(*) n FROM leads GROUP BY status")}
    return [{"s": s, "n": n.get(s, 0)} for s in crm.STAGES]


def home():
    import funnel
    w = waiting()
    st = crm.settings()
    calls = []
    if crm.q("SELECT 1 FROM sqlite_master WHERE name='showup'", one=True):
        from datetime import datetime, timedelta, timezone
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
        for r in crm.q("""SELECT s.*, l.company, l.category FROM showup s LEFT JOIN leads l ON l.id=s.lead_id
                          WHERE s.active=1 AND s.result='' AND s.start>=? ORDER BY s.start LIMIT 6""", (since,)):
            calls.append({"who": crm.clean_company(r["company"]) or r["name"] or r["email"], "start": r["start"], "lead_id": r["lead_id"],
                          "confirmed": bool(r["confirmed"]), "category": r["category"] or ""})
    try:
        import inbox
        waiting_chats = inbox.listing()["counts"]["waiting"]
    except Exception:
        waiting_chats = 0
    return {"today": progress(), "waiting": w, "updates": crm.q("SELECT * FROM notices ORDER BY id DESC LIMIT 60"), "stats": funnel.stats(),
            "daily": daily(), "stages": stages(), "updates_on": on(), "calls": calls, "inbox_waiting": waiting_chats,
            "me": (st.get("from_name") or st.get("your_name") or __import__("brand").owner()).split(" ")[0],
            "running": {"boost": st.get("boost_on", "1") == "1", "wa": st.get("wa_on", "0") == "1", "email": st.get("autopilot_on", "1") == "1"}}


def worker():
    time.sleep(50)
    while True:
        try:
            step()
        except Exception as e:
            print("updates: %s" % e, flush=True)
        time.sleep(60)


def start():
    init()
    threading.Thread(target=crm.keep(worker), daemon=True).start()
