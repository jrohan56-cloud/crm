#!/usr/bin/env python3
"""Workflows: "when this happens to a lead, do these steps", built in the CRM (More → Workflows), run on the server.

Triggers: a lead is added · moves to a stage · gets a tag · replies (any or one channel, any or one kind of answer) ·
          books a call · misses a call · had the call · you add leads by hand.
Steps:    wait · send an email template · send WhatsApp (approved template, or your text when their 24-hour window is open) ·
          add / remove a tag · move to a stage · notify your phone · add a task.
Safety:   a new workflow starts switched off · each lead goes through a workflow once (unless you allow repeats) ·
          a run stops when they reply (unless you turn that off), say stop, or become Won / Lost / do-not-contact ·
          email keeps your daily email limit · each workflow sends at most N messages a day.
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta

import crm

TRIGGERS = {"lead_added": "A lead is added", "stage": "A lead moves to a stage", "tag": "A lead gets a tag",
            "reply": "A lead replies", "booked": "A call is booked", "no_show": "A booked call is missed",
            "call_done": "A call happened", "form": "A form is filled in", "manual": "Only when I add leads by hand"}
STEPS = {"wait": "Wait", "email": "Send an email", "whatsapp": "Send a WhatsApp", "tag": "Add a tag", "untag": "Remove a tag",
         "stage": "Move to a stage", "notify": "Notify my phone", "task": "Add a task for me"}
REPLY_ACTIONS = ("Email reply received", "WhatsApp reply received", "LinkedIn reply received", "Instagram reply received",
                 "Facebook reply received")
SENDS = ("email", "whatsapp")
_tags = {}
LOCK = threading.Lock()


def init():
    crm.q("""CREATE TABLE IF NOT EXISTS workflows (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, on_ INTEGER DEFAULT 0,
             trig TEXT DEFAULT '{}', steps TEXT DEFAULT '[]', stop_on_reply INTEGER DEFAULT 1, repeat_ INTEGER DEFAULT 0,
             max_day INTEGER DEFAULT 50, created TEXT, updated TEXT)""", commit=True)
    crm.q("""CREATE TABLE IF NOT EXISTS wf_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, wf_id INTEGER, lead_id INTEGER, step INTEGER DEFAULT 0,
             next_at TEXT, status TEXT DEFAULT 'active', started TEXT, ended TEXT DEFAULT '', why TEXT DEFAULT '')""", commit=True)
    crm.q("CREATE INDEX IF NOT EXISTS wf_runs_due ON wf_runs(status, next_at)", commit=True)
    if "start_act" not in {c["name"] for c in crm.q("PRAGMA table_info(wf_runs)")}:
        crm.q("ALTER TABLE wf_runs ADD COLUMN start_act INTEGER DEFAULT 0", commit=True)
    crm.q("CREATE TABLE IF NOT EXISTS wf_log (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, wf_id INTEGER, lead_id INTEGER, at TEXT, kind TEXT, text TEXT)",
          commit=True)


def on():
    return crm.settings().get("workflows_on", "1") == "1"


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def wf_dict(r):
    d = dict(r)
    try:
        d["trig"], d["steps"], d["on"] = json.loads(d["trig"] or "{}"), json.loads(d["steps"] or "[]"), bool(d.pop("on_"))
    except ValueError:      # damaged: shown as switched off, and the other workflows carry on
        d.update(trig={"type": "manual"}, steps=[], on=False)
        d.pop("on_", None)
    d["repeat"] = bool(d.pop("repeat_"))
    d["stop_on_reply"] = bool(d["stop_on_reply"])
    return d


def get(wf_id):
    r = crm.q("SELECT * FROM workflows WHERE id=?", (int(wf_id),), one=True)
    return wf_dict(r) if r else None


# ------------------------------------------------------------------ building them
def clean(wf):
    name = (wf.get("name") or "").strip()[:80] or "Untitled workflow"
    t = wf.get("trig") or {}
    if t.get("type") not in TRIGGERS:
        raise ValueError("Choose what starts the workflow.")
    trig = {"type": t["type"], "value": str(t.get("value") or "").strip()[:60], "channel": str(t.get("channel") or ""),
            "category": str(t.get("category") or "")}
    if trig["type"] in ("stage", "tag") and not trig["value"]:
        raise ValueError("Choose which %s starts it." % trig["type"])
    steps = []
    for s in wf.get("steps") or []:
        k = s.get("type")
        if k not in STEPS:
            continue
        if k == "wait":
            n = max(1, int(float(s.get("amount") or 1)))
            steps.append({"type": k, "amount": n, "unit": s.get("unit") if s.get("unit") in ("minutes", "hours", "days") else "days"})
        elif k == "email":
            if not crm.q("SELECT 1 FROM templates WHERE id=? AND channel='email'", (int(s.get("template_id") or 0),), one=True):
                raise ValueError("Choose an email template for the email step.")
            steps.append({"type": k, "template_id": int(s["template_id"])})
        elif k == "whatsapp":
            steps.append({"type": k, "template": str(s.get("template") or ""), "text": str(s.get("text") or "").strip()[:1000]})
        elif k in ("tag", "untag"):
            v = re.sub(r"[,]", " ", str(s.get("tag") or "")).strip()[:40]
            if not v:
                raise ValueError("Write the tag for the tag step.")
            steps.append({"type": k, "tag": v})
        elif k == "stage":
            if s.get("stage") not in crm.STAGES:
                raise ValueError("Choose a stage for the stage step.")
            steps.append({"type": k, "stage": s["stage"]})
        elif k in ("notify", "task"):
            v = str(s.get("text") or "").strip()[:200]
            if not v:
                raise ValueError("Write the text for the %s step." % STEPS[k].lower())
            steps.append({"type": k, "text": v, "days": max(0, int(float(s.get("days") or 0)))})
    if not steps:
        raise ValueError("Add at least one step.")
    return name, trig, steps


def save(wf):
    name, trig, steps = clean(wf)
    args = (name, json.dumps(trig), json.dumps(steps), 1 if wf.get("stop_on_reply", True) else 0, 1 if wf.get("repeat") else 0,
            max(1, min(500, int(float(wf.get("max_day") or 50)))), now())
    if wf.get("id"):
        crm.q("UPDATE workflows SET name=?, trig=?, steps=?, stop_on_reply=?, repeat_=?, max_day=?, updated=? WHERE id=?",
              args + (int(wf["id"]),), commit=True)
        return int(wf["id"])
    return crm.q("INSERT INTO workflows(name,trig,steps,stop_on_reply,repeat_,max_day,created,updated,on_) VALUES(?,?,?,?,?,?,?,?,0)",
                 args[:6] + (now(), now()), commit=True)


def toggle(wf_id, on_):
    crm.q("UPDATE workflows SET on_=? WHERE id=?", (1 if on_ else 0, int(wf_id)), commit=True)


def delete(wf_id):
    crm.q("UPDATE wf_runs SET status='stopped', ended=?, why='workflow deleted' WHERE wf_id=? AND status='active'", (now(), int(wf_id)), commit=True)
    crm.q("DELETE FROM workflows WHERE id=?", (int(wf_id),), commit=True)


RECIPES = [
    {"name": "Price question → call them", "trig": {"type": "reply", "value": "price"},
     "steps": [{"type": "notify", "text": "{company} asked the price. Call or answer now while they're keen."},
               {"type": "task", "text": "Answer {company} about the price", "days": 0}, {"type": "tag", "tag": "asked-price"}]},
    {"name": "Proposal sent → follow up", "trig": {"type": "stage", "value": "Proposal"},
     "steps": [{"type": "wait", "amount": 2, "unit": "days"}, {"type": "task", "text": "Follow up the proposal with {company}", "days": 0},
               {"type": "notify", "text": "2 days since the proposal to {company}: time to follow up."}]},
    {"name": "Client won → ask for a review", "trig": {"type": "stage", "value": "Won"},
     "steps": [{"type": "wait", "amount": 14, "unit": "days"}, {"type": "task", "text": "Ask {company} for a review and a referral", "days": 0}]},
    {"name": "Said 'not now' → check in later", "trig": {"type": "reply", "value": "later"},
     "steps": [{"type": "tag", "tag": "later"}, {"type": "wait", "amount": 30, "unit": "days"},
               {"type": "task", "text": "Check in again with {company}", "days": 0}], "stop_on_reply": False},
]


# ------------------------------------------------------------------ starting runs
def lead_of(lid):
    r = crm.q("SELECT * FROM leads WHERE id=?", (lid,), one=True)
    return dict(r) if r else None


def start_run(wf, lead_id, why=""):
    l = lead_of(lead_id)
    if not l or l.get("do_not_contact"):
        return False
    t = wf["trig"]
    if t.get("category") and (l.get("category") or "") != t["category"]:
        return False
    if not wf["repeat"] and crm.q("SELECT 1 FROM wf_runs WHERE wf_id=? AND lead_id=?", (wf["id"], lead_id), one=True):
        return False
    if crm.q("SELECT 1 FROM wf_runs WHERE wf_id=? AND lead_id=? AND status='active'", (wf["id"], lead_id), one=True):
        return False
    rid = crm.q("INSERT INTO wf_runs(wf_id,lead_id,step,next_at,status,started,start_act) VALUES(?,?,0,?,'active',?,?)",
                (wf["id"], lead_id, now(), now(), crm.q("SELECT COALESCE(MAX(id),0) n FROM activity", one=True)["n"]), commit=True)
    note(rid, wf["id"], lead_id, "start", "Started: %s" % (why or TRIGGERS[t["type"]]))
    crm.log(lead_id, "system", "Workflow started", wf["name"])
    return True


def enroll(wf_id, ids):
    wf = get(wf_id)
    if not wf:
        raise ValueError("Workflow not found.")
    n = sum(1 for i in ids if start_run(wf, int(i), "added by you"))
    return {"added": n, "skipped": len(ids) - n}


def fire(kind, lead_id, value="", channel="", why=""):
    for r in crm.q("SELECT * FROM workflows WHERE on_=1"):
        wf = wf_dict(r)
        t = wf["trig"]
        if not wf["on"] or t.get("type") != kind:
            continue
        if kind in ("stage", "tag") and t["value"].lower() != (value or "").lower():
            continue
        if kind == "form" and t.get("value") and t["value"] != value:
            continue
        if kind == "reply" and ((t.get("value") and t["value"] != value) or (t.get("channel") and t["channel"] != channel)):
            continue
        start_run(wf, lead_id, why)


_tries = {}


def event(a):
    """One line of the history: start the workflows that wait for it."""
    import funnel
    act, lid = a["action"] or "", a["lead_id"]
    if act == "Stage changed" and "→" in (a["detail"] or ""):
        fire("stage", lid, a["detail"].split("→")[-1].strip(), why="moved to " + a["detail"].split("→")[-1].strip())
    elif act in REPLY_ACTIONS:
        label = funnel.classify(a["detail"] or "")
        if label != "auto":
            fire("reply", lid, label, a["channel"] or "", why="%s reply: %s" % (a["channel"], funnel.LABEL_TEXT.get(label, label)))
    elif act.startswith("Meeting booked"):
        fire("booked", lid, why=act)
    elif act == "No-show":
        fire("no_show", lid, why="missed the call")
    elif act == "Call happened":
        fire("call_done", lid, why="had the call")
    elif act == "Form submitted":
        name = (a["detail"] or "").split(" | ")[0]
        fire("form", lid, name, why="filled in " + name)


def watch():
    """New events since last time, from the CRM's own history. Nothing from before the first start fires."""
    s = crm.settings()
    last = s.get("wf_last_activity")
    top = crm.q("SELECT COALESCE(MAX(id),0) n FROM activity", one=True)["n"]
    toplead = crm.q("SELECT COALESCE(MAX(id),0) n FROM leads", one=True)["n"]
    if last is None:
        crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wf_last_activity',?),('wf_last_lead',?)", (str(top), str(toplead)), commit=True)
        _tags.update({r["id"]: tags(r["tags"]) for r in crm.q("SELECT id, tags FROM leads")})
        return
    mark = lambda key, n: crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(n)), commit=True)
    for a in crm.q("SELECT * FROM activity WHERE id>? AND id<=? ORDER BY id", (int(last), top)):
        if a["lead_id"] and _tries.get(a["id"], 0) < 3:
            try:
                event(a)
            except Exception:
                _tries[a["id"]] = _tries.get(a["id"], 0) + 1
                raise       # the ones before it are done; this one is tried again, 3 times at most
        mark("wf_last_activity", a["id"])
    lastlead = int(s.get("wf_last_lead") or toplead)
    for l in crm.q("SELECT id FROM leads WHERE id>? AND id<=? ORDER BY id", (lastlead, toplead)):
        fire("lead_added", l["id"], why="new lead")
        mark("wf_last_lead", l["id"])
    # tags: compare with what we saw last time (first pass only learns them)
    seen = bool(_tags)
    for r in crm.q("SELECT id, tags FROM leads"):
        new = tags(r["tags"])
        if seen:
            for t in new - _tags.get(r["id"], set()):
                fire("tag", r["id"], t, why="tagged " + t)
        _tags[r["id"]] = new
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wf_last_activity',?),('wf_last_lead',?)", (str(top), str(max(lastlead, toplead))), commit=True)


def tags(s):
    return {t.strip().lower() for t in (s or "").split(",") if t.strip()}


# ------------------------------------------------------------------ running steps
def note(rid, wf_id, lid, kind, text):
    crm.q("INSERT INTO wf_log(run_id,wf_id,lead_id,at,kind,text) VALUES(?,?,?,?,?,?)", (rid, wf_id, lid, now(), kind, text[:500]), commit=True)


def fill(text, l):
    co = crm.clean_company(l.get("company")) or l.get("name") or "this lead"
    first = (l.get("name") or "").split(" ")[0] if l.get("name") else ""
    return text.replace("{company}", co).replace("{first_name}", first or "there").replace("{name}", l.get("name") or co)


def stop(run, why):
    crm.q("UPDATE wf_runs SET status='stopped', ended=?, why=? WHERE id=?", (now(), why, run["id"]), commit=True)
    note(run["id"], run["wf_id"], run["lead_id"], "stop", "Stopped: " + why)


def sent_today(wf_id):
    return crm.q("SELECT COUNT(*) n FROM wf_log WHERE wf_id=? AND kind='sent' AND at>=?", (wf_id, crm.today()), one=True)["n"]


def step_run(run):
    wf = get(run["wf_id"])
    if not wf:
        return stop(run, "workflow deleted")
    if not wf["on"]:
        return  # paused: it carries on where it was when you switch it back on
    l = lead_of(run["lead_id"])
    if not l:
        return stop(run, "lead deleted")
    if l.get("do_not_contact"):
        return stop(run, "they asked not to be contacted")
    if l.get("status") in ("Won", "Lost") and wf["trig"].get("value") not in ("Won", "Lost"):
        return stop(run, "lead is now %s" % l["status"])
    if wf["stop_on_reply"] and wf["trig"]["type"] != "reply" and crm.q(
            "SELECT 1 FROM activity WHERE lead_id=? AND action IN (%s) AND id>?" % ",".join("?" * len(REPLY_ACTIONS)),
            (l["id"],) + REPLY_ACTIONS + (run.get("start_act") or 0,), one=True):
        return stop(run, "they replied")
    i = run["step"]
    while i < len(wf["steps"]):
        s = wf["steps"][i]
        if s["type"] == "wait":
            mins = s["amount"] * {"minutes": 1, "hours": 60, "days": 1440}[s["unit"]]
            nxt = (datetime.now() + timedelta(minutes=mins)).strftime("%Y-%m-%d %H:%M:%S")
            crm.q("UPDATE wf_runs SET step=?, next_at=? WHERE id=?", (i + 1, nxt, run["id"]), commit=True)
            note(run["id"], wf["id"], l["id"], "wait", "Waiting %d %s" % (s["amount"], s["unit"] if s["amount"] != 1 else s["unit"][:-1]))
            return
        if s["type"] in SENDS and sent_today(wf["id"]) >= wf["max_day"]:
            crm.q("UPDATE wf_runs SET step=?, next_at=? WHERE id=?", (i, (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"), run["id"]), commit=True)
            return  # today's limit for this workflow: try again later
        if s["type"] in SENDS:      # marked first: a restart in the middle never sends it twice
            crm.q("UPDATE wf_runs SET step=? WHERE id=?", (i + 1, run["id"]), commit=True)
        try:
            try:
                done = do_step(wf, s, l)
            except Exception as e:
                if s["type"] in SENDS and (crm.not_sent(e) or s["type"] == "email" and crm.mailbox_problem(e)):
                    raise RetryLater("No connection: trying again in an hour (%s)" % str(e)[:120])
                raise
        except RetryLater as e:
            crm.q("UPDATE wf_runs SET step=?, next_at=? WHERE id=?", (i, (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"), run["id"]), commit=True)
            note(run["id"], wf["id"], l["id"], "later", str(e))
            return
        except Exception as e:
            done = ("skip", "%s skipped: %s" % (STEPS[s["type"]], str(e)[:200]))
        note(run["id"], wf["id"], l["id"], done[0], done[1])
        i += 1
        crm.q("UPDATE wf_runs SET step=? WHERE id=?", (i, run["id"]), commit=True)
        l = lead_of(l["id"]) or l
    crm.q("UPDATE wf_runs SET status='done', ended=? WHERE id=?", (now(), run["id"]), commit=True)
    note(run["id"], wf["id"], l["id"], "done", "Finished")


class RetryLater(Exception):
    pass


def do_step(wf, s, l):
    k = s["type"]
    if k == "email":
        st = crm.settings()
        t = crm.q("SELECT * FROM templates WHERE id=?", (s["template_id"],), one=True)
        if not t:
            raise ValueError("the email template was deleted")
        why = crm.send_skip_reason(l, st)
        if why:
            raise ValueError(why)
        if crm.emails_sent_today() >= crm.email_limit_today(st):
            raise RetryLater("Today's email limit is reached: sending later")
        server = crm.smtp_connect(st)
        try:
            crm.send_one(server, st, l, dict(t), "Workflow %s: %s" % (wf["name"], t["name"]), followup=bool(l.get("thread_msgid")))
        finally:
            try:
                server.quit()
            except Exception:
                pass
        return ("sent", "Email sent: %s" % t["name"])
    if k == "whatsapp":
        import wa
        phone = wa.phone_of(l)
        if not phone:
            raise ValueError("no WhatsApp number")
        row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
        if s.get("text") and row and wa.window_open(row["last_in_at"]):
            wa.reply_chat(row["conversation_id"], fill(s["text"], l), sender="autopilot")
            crm.log(l["id"], "whatsapp", "WhatsApp reply sent", "(workflow %s) %s" % (wf["name"], fill(s["text"], l)[:200]))
            return ("sent", "WhatsApp message sent")
        wa.send_template(dict(l, wa=phone), s.get("template") or "")
        return ("sent", "WhatsApp template sent: %s" % (s.get("template") or "best for their industry"))
    if k == "tag":
        cur = [t.strip() for t in (l.get("tags") or "").split(",") if t.strip()]
        if s["tag"].lower() not in {t.lower() for t in cur}:
            crm.q("UPDATE leads SET tags=? WHERE id=?", (",".join(cur + [s["tag"]]), l["id"]), commit=True)
            _tags.setdefault(l["id"], set()).add(s["tag"].lower())   # a workflow's own tag doesn't count as a new trigger loop
        return ("ok", "Tag added: %s" % s["tag"])
    if k == "untag":
        cur = [t.strip() for t in (l.get("tags") or "").split(",") if t.strip() and t.strip().lower() != s["tag"].lower()]
        crm.q("UPDATE leads SET tags=? WHERE id=?", (",".join(cur), l["id"]), commit=True)
        return ("ok", "Tag removed: %s" % s["tag"])
    if k == "stage":
        crm.set_status(l["id"], s["stage"])
        return ("ok", "Moved to %s" % s["stage"])
    if k == "notify":
        import updates
        updates.tell("⚡ " + fill(s["text"], l)[:110], wf["name"], "#lead=%d" % l["id"], person=True)
        return ("ok", "Notified you: %s" % fill(s["text"], l))
    if k == "task":
        due = (datetime.now() + timedelta(days=s.get("days") or 0)).strftime("%Y-%m-%d")
        crm.q("INSERT INTO tasks(lead_id,title,due,done,created_at) VALUES(?,?,?,0,?)", (l["id"], fill(s["text"], l), due, crm.now()), commit=True)
        return ("ok", "Task added: %s (due %s)" % (fill(s["text"], l), due))
    raise ValueError("unknown step")


def tick():
    with LOCK:
        watch()
        for r in crm.q("SELECT * FROM wf_runs WHERE status='active' AND next_at<=? ORDER BY next_at LIMIT 40", (now(),)):
            try:
                step_run(dict(r))
            except Exception as e:
                note(r["id"], r["wf_id"], r["lead_id"], "error", str(e)[:300])
                crm.q("UPDATE wf_runs SET next_at=? WHERE id=?", ((datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"), r["id"]), commit=True)


# ------------------------------------------------------------------ for the pages
def overview():
    import wa
    out = []
    for r in crm.q("SELECT * FROM workflows ORDER BY id DESC"):
        wf = wf_dict(r)
        c = {x["status"]: x["n"] for x in crm.q("SELECT status, COUNT(*) n FROM wf_runs WHERE wf_id=? GROUP BY status", (wf["id"],))}
        wf.update(active=c.get("active", 0), done=c.get("done", 0), stopped=c.get("stopped", 0), sent_today=sent_today(wf["id"]))
        out.append(wf)
    try:
        wtpl = wa.broadcast_templates()
    except Exception:
        wtpl = []
    forms = [r["name"] for r in crm.q("SELECT name FROM forms ORDER BY id DESC")] if crm.q(
        "SELECT 1 FROM sqlite_master WHERE name='forms'", one=True) else []
    return {"workflows": out, "on": on(), "triggers": TRIGGERS, "forms": forms, "steps": STEPS, "stages": crm.STAGES, "recipes": RECIPES,
            "email_templates": [dict(id=t["id"], name=t["name"]) for t in crm.q("SELECT id, name FROM templates WHERE channel='email' ORDER BY name")],
            "wa_templates": wtpl,
            "categories": [r["category"] for r in crm.q("SELECT category FROM leads WHERE category<>'' GROUP BY 1 ORDER BY COUNT(*) DESC")],
            "tags": sorted({t for r in crm.q("SELECT tags FROM leads WHERE tags<>''") for t in tags(r["tags"])})[:60],
            "labels": {"interested": "Interested / yes", "price": "Asked the price", "call": "Wants a call", "question": "Asked a question",
                       "later": "Not now", "no": "Said no"}}


def runs(wf_id):
    rows = crm.q("""SELECT r.*, l.company, l.name FROM wf_runs r LEFT JOIN leads l ON l.id=r.lead_id WHERE r.wf_id=?
                    ORDER BY r.id DESC LIMIT 100""", (int(wf_id),))
    out = []
    for r in rows:
        d = dict(r)
        d["who"] = crm.clean_company(d.pop("company")) or d.pop("name") or "lead %s" % d["lead_id"]
        d["log"] = [dict(x) for x in crm.q("SELECT at, kind, text FROM wf_log WHERE run_id=? ORDER BY id", (r["id"],))]
        out.append(d)
    return out


def stop_run(run_id):
    r = crm.q("SELECT * FROM wf_runs WHERE id=? AND status='active'", (int(run_id),), one=True)
    if r:
        stop(dict(r), "stopped by you")


def worker():
    init()
    time.sleep(45)
    while True:
        try:
            if on():
                tick()
        except Exception as e:
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wf_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
        time.sleep(30)


def start():
    init()
    threading.Thread(target=crm.keep(worker), daemon=True).start()
