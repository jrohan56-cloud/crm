#!/usr/bin/env python3
"""Results dashboard (More → Results): what actually brings replies, calls and clients, for any period.

Everything comes from the CRM's own history: who was contacted on which channel, who replied for real (automatic greetings
don't count), who booked a call, who became a client. A lead counts once per row however many messages they got.
"""
from datetime import datetime, timedelta

import convo
import crm
import funnel

SENT = {"email": ("Email sent",), "whatsapp": ("WhatsApp sent",), "instagram": ("Instagram DM sent",),
        "facebook": ("Facebook message sent",), "linkedin": ("LinkedIn connection request", "LinkedIn message sent")}
NAMES = {"email": "Email", "whatsapp": "WhatsApp", "instagram": "Instagram", "facebook": "Facebook", "linkedin": "LinkedIn"}
POSITIVE = ("call", "price", "interested")


def since_of(days):
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d") if days else "2000-01-01"


def replies(since):
    """{lead_id: {"channels": set, "positive": bool, "first": date}} for real replies in the period."""
    out = {}
    c = convo.db()
    for m in c.execute("""SELECT t.platform, t.lead_id, m.text, m.created_at FROM messages m JOIN threads t ON t.key=m.thread_key
                          WHERE m.direction='in' AND t.lead_id IS NOT NULL AND m.created_at>=?""", (since,)):
        lab = funnel.classify(m["text"])
        if lab == "auto":
            continue
        r = out.setdefault(m["lead_id"], {"channels": set(), "positive": False, "first": m["created_at"][:10], "no": False})
        r["channels"].add(m["platform"])
        r["positive"] = r["positive"] or lab in POSITIVE
        r["no"] = r["no"] or lab == "no"
        r["first"] = min(r["first"], m["created_at"][:10])
    c.close()
    for a in crm.q("SELECT lead_id, created_at, detail FROM activity WHERE action='Email reply received' AND created_at>=?", (since,)):
        r = out.setdefault(a["lead_id"], {"channels": set(), "positive": False, "first": a["created_at"][:10], "no": False})
        r["channels"].add("email")
    return out


def rate(a, b):
    return round(100.0 * a / b, 1) if b else 0.0


def build(days=30):
    since = since_of(days)
    rep = replies(since)
    calls = {r["lead_id"] for r in crm.q("SELECT DISTINCT lead_id FROM activity WHERE action LIKE 'Meeting booked%' AND created_at>=?", (since,))}
    calls |= {r["lead_id"] for r in crm.q("SELECT DISTINCT lead_id FROM activity WHERE action='Stage changed' AND detail LIKE '%→ Meeting' AND created_at>=?", (since,))}
    won = {r["id"]: r["deal_value"] or 0 for r in crm.q("SELECT id, deal_value FROM leads WHERE status='Won' AND won_at>=?", (since,))}
    leads = {r["id"]: r for r in crm.q("SELECT id, category, source, status, deal_value, created_at FROM leads")}

    # channels
    contacted, by_ch = set(), {}
    for ch, acts in SENT.items():
        ids = {r["lead_id"] for r in crm.q("SELECT DISTINCT lead_id FROM activity WHERE action IN (%s) AND created_at>=? AND lead_id IS NOT NULL"
                                            % ",".join("?" * len(acts)), acts + (since,))}
        by_ch[ch] = ids
        contacted |= ids
    held = crm.q("SELECT COUNT(*) n FROM activity WHERE action='WhatsApp not delivered' AND created_at>=?", (since,), one=True)["n"]
    channels = []
    for ch, ids in by_ch.items():
        rp = {i for i in ids if i in rep and ch in rep[i]["channels"]}
        channels.append({"key": ch, "name": NAMES[ch], "contacted": len(ids), "replied": len(rp), "rate": rate(len(rp), len(ids)),
                         "positive": sum(1 for i in rp if rep[i]["positive"]), "calls": len(ids & calls)})
    channels.sort(key=lambda x: -x["contacted"])

    # industries
    inds = {}
    for i in contacted:
        cat = (leads.get(i) or {}).get("category") or "Other"
        d = inds.setdefault(cat, {"name": cat, "contacted": 0, "replied": 0, "positive": 0, "calls": 0, "won": 0})
        d["contacted"] += 1
        d["replied"] += i in rep
        d["positive"] += i in rep and rep[i]["positive"]
        d["calls"] += i in calls
        d["won"] += i in won
    industries = sorted(({**d, "rate": rate(d["replied"], d["contacted"])} for d in inds.values()), key=lambda x: -x["contacted"])

    # first messages: email openers (not follow-ups) and WhatsApp templates
    msgs = {}
    for a in crm.q("SELECT lead_id, detail FROM activity WHERE action='Email sent' AND created_at>=? AND detail NOT LIKE 'Auto follow-up%' "
                   "AND detail NOT LIKE 'Workflow%' AND detail NOT LIKE 'Booking:%'", (since,)):
        name = (a["detail"] or "?").split(" | ")[0][:60]
        msgs.setdefault(("Email", name), set()).add(a["lead_id"])
    for a in crm.q("SELECT lead_id, detail FROM activity WHERE action IN ('WhatsApp sent','WhatsApp not delivered') AND created_at>=? AND detail LIKE 'Template %'", (since,)):
        name = (a["detail"] or "")[9:].split(" to ")[0].replace("_", " ")[:60]
        msgs.setdefault(("WhatsApp", name), set()).add(a["lead_id"])
    messages = []
    for (ch, name), ids in msgs.items():
        key = "email" if ch == "Email" else "whatsapp"
        rp = {i for i in ids if i in rep and key in rep[i]["channels"]}
        messages.append({"channel": ch, "name": name, "sent": len(ids), "replied": len(rp), "rate": rate(len(rp), len(ids)),
                         "positive": sum(1 for i in rp if rep[i]["positive"])})
    messages.sort(key=lambda x: (-x["sent"]))

    # sources (where the lead came from)
    srcs = {}
    for i, l in leads.items():
        if (l["created_at"] or "") < since:
            continue
        s = l["source"] or "Added by hand"
        d = srcs.setdefault(s, {"name": s, "added": 0, "contacted": 0, "replied": 0, "calls": 0, "won": 0})
        d["added"] += 1
        d["contacted"] += i in contacted
        d["replied"] += i in rep
        d["calls"] += i in calls
        d["won"] += i in won
    sources = sorted(srcs.values(), key=lambda x: -x["added"])

    # week by week (last 12 weeks)
    weeks = []
    start = datetime.now() - timedelta(days=datetime.now().weekday())
    for k in range(11, -1, -1):
        a = (start - timedelta(weeks=k)).strftime("%Y-%m-%d")
        b = (start - timedelta(weeks=k - 1)).strftime("%Y-%m-%d")
        allacts = tuple(x for v in SENT.values() for x in v)
        n = crm.q("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE action IN (%s) AND created_at>=? AND created_at<?" % ",".join("?" * len(allacts)),
                  allacts + (a, b), one=True)["n"]
        wr = replies(a)
        r = sum(1 for v in wr.values() if v["first"] < b)
        cl = crm.q("SELECT COUNT(DISTINCT lead_id) n FROM activity WHERE action LIKE 'Meeting booked%' AND created_at>=? AND created_at<?", (a, b), one=True)["n"]
        weeks.append({"week": a, "contacted": n, "replied": r, "calls": cl})
    weeks = [w for w in weeks if w["contacted"] or w["replied"] or w["calls"] or w["week"] >= "2026-11-23"]

    # pipeline now
    pipe = [{"stage": s, "n": r["n"], "value": r["v"]} for s in crm.STAGES
            for r in [crm.q("SELECT COUNT(*) n, COALESCE(SUM(deal_value),0) v FROM leads WHERE status=?", (s,), one=True)]]

    total = {"contacted": len(contacted), "replied": len(rep), "positive": sum(1 for v in rep.values() if v["positive"]),
             "calls": len(calls), "won": len(won), "won_value": sum(won.values()), "held": held}
    return {"days": days, "since": since, "total": total, "funnel": [
        {"k": "Contacted", "n": total["contacted"]}, {"k": "Replied", "n": total["replied"]}, {"k": "Interested", "n": total["positive"]},
        {"k": "Calls booked", "n": total["calls"]}, {"k": "Clients", "n": total["won"]}],
        "channels": channels, "industries": industries, "messages": messages[:12], "sources": sources[:10], "weeks": weeks,
        "pipeline": pipe, "insights": insights(channels, industries, messages, total)}


def insights(channels, industries, messages, total):
    out = []
    ch = [c for c in channels if c["contacted"] >= 20]
    if ch:
        best = max(ch, key=lambda c: c["rate"])
        worst = min(ch, key=lambda c: c["rate"])
        out.append("Best channel: %s, %s%% of people reply (%d of %d)." % (best["name"], best["rate"], best["replied"], best["contacted"]))
        if worst["key"] != best["key"]:
            out.append("Weakest: %s at %s%%. Consider moving effort from it to %s." % (worst["name"], worst["rate"], best["name"]))
    ind = [i for i in industries if i["contacted"] >= 20]
    if ind:
        b = max(ind, key=lambda i: (i["rate"], i["calls"]))
        out.append("Best industry: %s, %s%% reply. Find more leads like these." % (b["name"], b["rate"]))
    ms = [m for m in messages if m["sent"] >= 20]
    if ms:
        b = max(ms, key=lambda m: m["rate"])
        out.append("Best first message: %s “%s”, %s%% reply." % (b["channel"], b["name"], b["rate"]))
        z = [m for m in ms if m["replied"] == 0 and m["sent"] >= 40]
        if z:
            out.append("No replies yet from %s “%s” after %d sends: time to rewrite or stop it." % (z[0]["channel"], z[0]["name"], z[0]["sent"]))
    if total["held"]:
        out.append("Meta held back %d WhatsApp first messages. Leads who write to you first (your WhatsApp link, forms) avoid that." % total["held"])
    if total["contacted"] and not total["calls"]:
        out.append("No calls booked in this period. Replies that ask the price or say yes should get two call times within minutes: check Waiting for you.")
    return out[:6]
