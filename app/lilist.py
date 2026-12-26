#!/usr/bin/env python3
"""Today's LinkedIn list: who to message, follow up, connect with and comment on, with the text ready.
You press send yourself on LinkedIn: it offers no official way for a server to do it. The rules live in li_queue.py."""
import contextlib
import io
import json

import crm

BOOK = "[[BOOK]]"
ACTIONS = ("connect", "accepted", "message", "followup", "comment", "reply", "bad", "withdrawn")
PER_DAY = 20


def li():
    import li_queue
    return li_queue


def _json(fn, *a):
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        fn(*a)
    return json.loads(b.getvalue() or "[]")


def text(kind, l):
    f, co = l.get("first_name") or "", crm.clean_company(l.get("company")) or "your business"
    hi = "Hi %s, " % f if f else "Hi, "
    return {
        "message": hi + "thanks for connecting! I had a look at %s and wanted to ask: where do most of your new customers come from today, referrals or somewhere else?" % co,
        "followup1": hi + "I run Facebook and Instagram lead campaigns for businesses like %s: the ads, the forms and the follow-up. You only pay my fee if we reach the number of leads we agree. "
                          "Happy to give you a free review of what I'd do: %s\n\nOr if WhatsApp is easier, tap here and I'll send the ideas there: %s" % (co, BOOK, wa_link(l)),
        "followup2": hi + "in case it helps you decide: [[PROOF]] "
                          "Would a 15-minute call this week or next week suit you better?",
        "followup3": hi + "I'll leave it here so I don't fill your inbox. If getting more enquiries for %s becomes a priority, you can pick a time whenever it suits you: %s" % (co, BOOK),
    }.get(kind, "")


def roof_text(kind, l):
    """Roofers get the homeowner-appointment offer, word for word from the CRM's own templates."""
    t = {"message": "Roofing LinkedIn 1.%", "followup1": "Roofing LinkedIn 2.%"}.get(kind)
    r = crm.q("SELECT body FROM templates WHERE name LIKE ?", (t,), one=True) if t else None
    if not r:
        return ""
    lead = crm.q("SELECT * FROM leads WHERE id=?", (l["id"],), one=True) or l
    return crm.render(r["body"], lead, crm.settings()).replace("connecting, there!", "connecting!").replace("Hi there,", "Hi,")


def today():
    m = li()
    c = m.db()
    pend, msg, fups = m._queues(c)
    used, left = m.used_today(c), m.connects_left_today(c)
    room = lambda k: max(0, m.LIMITS[k] - used[k])
    n = min(left, max(0, PER_DAY - used["connect"]))
    c.close()
    stop = m.paused()
    item = lambda l, kind, t="": {"id": l["id"], "name": l.get("name") or "", "company": l.get("company") or "", "city": l.get("city") or "", "url": l["linkedin"]
                                  if "://" in l["linkedin"] else "https://" + l["linkedin"], "kind": kind, "text": (roof_text(kind if kind == "message" else "followup%s" % l.get("step"), l) or t) if l.get("category") == "Roofing" and t else t, "days": l.get("days_waiting"), "step": l.get("step")}
    groups = [
        {"k": "message", "title": "New connections: say hello", "items": [item(l, "message", text("message", l)) for l in msg[:room("message")]]},
        {"k": "followup", "title": "Follow-ups due", "items": [item(l, "followup", text("followup%d" % l["step"], l)) for l in fups[:room("followup")]]},
        {"k": "connect", "title": "Send a connection request", "items": [item(l, "connect") for l in (_json(m.pick, n) if n else [])]},
        {"k": "comment", "title": "Like or comment on their latest post", "items": [item(l, "comment") for l in _json(m.engage, min(5, room("comment")))] if used["comment"] < 5 else []},
        {"k": "accepted", "title": "Waiting for them to accept", "items": [item(l, "accepted") for l in sorted(pend, key=lambda x: x["sent"], reverse=True) if not l.get("withdraw_suggested")]},
        {"k": "withdrawn", "title": "Withdraw old requests (3+ weeks, no answer)", "items": [item(l, "withdrawn") for l in sorted(pend, key=lambda x: x["sent"]) if l.get("withdraw_suggested")][:10]},
    ]
    return {"groups": groups, "used": used, "paused": stop, "stats": stats(30), "stats7": stats(7)["all"],
            "todo": 0 if stop else sum(len(g["items"]) for g in groups[:4])}


def do(lead_id, action, txt=""):
    if action not in ACTIONS:
        raise ValueError("Unknown action.")
    m, b = li(), io.StringIO()
    try:
        with contextlib.redirect_stdout(b):
            m.bad_profile(int(lead_id), txt or "wrong person") if action == "bad" else m.log(int(lead_id), action, (txt or "").strip()[:2000])
    except SystemExit as e:
        raise ValueError(str(e))


# ------------------------------------------------------------------ results, replies, clean-up
import re
from datetime import datetime, timedelta

WA_NUMBER = "[[WA]]"


def wa_link(l):
    """A WhatsApp link that opens a chat with you, message already typed. People who write first get no Meta limits."""
    import urllib.parse
    co = crm.clean_company(l.get("company")) or "my business"
    return "https://wa.me/%s?text=%s" % (WA_NUMBER, urllib.parse.quote("Hi [[OWNER]], please send me the ideas for %s" % co))


def stats(days=30):
    """Of the people you sent a request to in the last N days: how many accepted, got a message, replied, booked a call."""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = crm.q("""SELECT l.id, l.category cat, l.status,
          MAX(a.action IN ('LinkedIn connection accepted','LinkedIn message sent','LinkedIn follow-up sent','LinkedIn reply received',
                           'LinkedIn reply sent','LinkedIn reply sent (by you)')) acc,
          MAX(a.action IN ('LinkedIn message sent','LinkedIn follow-up sent')) msg,
          MAX(a.action IN ('LinkedIn reply received','LinkedIn reply sent','LinkedIn reply sent (by you)')) rep
        FROM leads l JOIN activity a ON a.lead_id=l.id AND a.channel='linkedin'
        WHERE l.id IN (SELECT lead_id FROM activity WHERE action='LinkedIn connection request' AND created_at>=?)
        GROUP BY l.id""", (since,))
    def sums(rs):
        n = len(rs)
        acc, msg, rep = (sum(r[k] or 0 for r in rs) for k in ("acc", "msg", "rep"))
        call = sum(1 for r in rs if r["status"] in ("Meeting", "Proposal", "Won"))
        return {"sent": n, "accepted": acc, "messaged": msg, "replied": rep, "calls": call,
                "accept_rate": round(100 * acc / n) if n else 0, "reply_rate": round(100 * rep / acc) if acc else 0}
    cats = {}
    for r in rows:
        cats.setdefault(r["cat"] or "Other", []).append(r)
    return {"days": days, "all": sums(rows), "by": sorted(({"cat": k, **sums(v)} for k, v in cats.items()), key=lambda x: -x["sent"])}


def answer(lead_id, said):
    """They replied on LinkedIn: save it, move the lead to Replied, and get a ready answer to paste."""
    import funnel
    l = crm.q("SELECT * FROM leads WHERE id=?", (int(lead_id),), one=True)
    if not l:
        raise ValueError("Lead not found.")
    do(lead_id, "reply", said)
    label = funnel.classify(said)
    if label == "no":
        crm.q("UPDATE leads SET status='Lost' WHERE id=?", (l["id"],), commit=True)
    elif l["status"] in ("New", "Contacted"):
        crm.q("UPDATE leads SET status='Replied' WHERE id=?", (l["id"],), commit=True)
        crm.log(l["id"], "system", "Stage changed", "Replied (LinkedIn)")
    l = dict(l)
    txt = funnel.draft(label, l)
    if label in ("interested", "price", "call", "question", "other"):
        txt += "\n\nIf WhatsApp is easier for you: %s" % wa_link(l)
    return {"label": funnel.LABEL_TEXT.get(label, "Replied"), "text": txt}
