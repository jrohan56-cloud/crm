#!/usr/bin/env python3
"""Builds the end-of-day report for one day from the CRM activity table and the
autopilot logs. Usage: python3 make_report.py [YYYY-MM-DD] [--save]
--save writes ~/CRM/Reports/YYYY-MM-DD.md (the CRM Boost page shows it)."""
import json, os, sqlite3, sys
from collections import Counter, defaultdict
from datetime import date

HOME = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder
DB = os.path.join(HOME, "crm_data.db")
REPORTS = os.path.join(HOME, "Reports")
CH_NAME = {"email": "Email", "linkedin": "LinkedIn", "instagram": "Instagram", "facebook": "Facebook",
           "social": "Social", "meeting": "Meetings", "system": "CRM", "call": "Calls"}
FIRST_TOUCH = ("Email sent", "Email sent (outside CRM)", "LinkedIn connection request",
               "LinkedIn message sent", "Instagram DM sent", "Facebook message sent")


def build(day):
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT a.channel, a.action, a.detail, a.created_at, a.lead_id, l.name, l.company "
                       "FROM activity a LEFT JOIN leads l ON l.id=a.lead_id WHERE a.created_at LIKE ? ORDER BY a.id",
                       (day + "%",)).fetchall()
    target = (con.execute("SELECT value FROM settings WHERE key='boost_target'").fetchone() or ["100"])[0] or "100"
    new_leads = con.execute("SELECT COUNT(*) FROM leads WHERE created_at LIKE ?", (day + "%",)).fetchone()[0]
    people = {r["lead_id"] for r in rows if r["action"] in FIRST_TOUCH and r["lead_id"]
              and not (r["detail"] or "").startswith("Auto follow-up")}
    by_ch = defaultdict(Counter)
    for r in rows:
        if r["channel"] != "system":
            by_ch[r["channel"]][r["action"]] += 1
    who = lambda r: (r["name"] or "") + (" (%s)" % r["company"] if r["company"] else "") or "-"
    replies = [r for r in rows if "reply received" in (r["action"] or "").lower() and "Auto-reply" not in r["action"]]
    booked = [r for r in rows if r["channel"] == "meeting" or "booked" in (r["action"] or "").lower()]
    stages = Counter((r["detail"] or "").split("→")[-1].strip() for r in rows if r["action"] == "Stage changed")

    # reply desk + autopilot action log
    log = []
    lp = os.path.join(HOME, "SocialInbox", "log", day + ".jsonl")
    if os.path.exists(lp):
        for line in open(lp, encoding="utf-8"):
            try:
                log.append(json.loads(line))
            except Exception:
                pass
    lt = Counter((e.get("platform", "?"), e.get("type", "?")) for e in log)
    needs = [e for e in log if e.get("type") == "needs_owner"]
    warns = [e for e in log if e.get("type") == "warning"]

    L = ["# Daily report: %s" % day, "",
         "**People reached: %d / %s**  ·  replies received: %d  ·  calls booked: %d  ·  new leads added: %d"
         % (len(people), target, len(replies), len(booked), new_leads), ""]
    L += ["## What was done, by channel", ""]
    if not by_ch:
        L.append("Nothing logged in the CRM for this day.")
    for ch in sorted(by_ch, key=lambda c: -sum(by_ch[c].values())):
        L.append("**%s**: " % CH_NAME.get(ch, ch.title()) + ", ".join("%s %d" % (a, n) for a, n in by_ch[ch].most_common()))
    L.append("")
    if lt:
        L += ["## Reply desk and autopilots (browser)", ""]
        L += ["- %s: %s %d" % (p.title(), t.replace("_", " "), n) for (p, t), n in sorted(lt.items())]
        L.append("")
    if replies:
        L += ["## Replies received", ""] + ["- %s: %s, %s" % (r["created_at"][11:16], who(r), (r["detail"] or r["action"])[:120]) for r in replies] + [""]
    if booked:
        L += ["## Calls booked", ""] + ["- %s: %s" % (r["created_at"][11:16], who(r)) for r in booked] + [""]
    if stages:
        L += ["## Pipeline moves", ""] + ["- Moved to %s: %d" % (s or "?", n) for s, n in stages.most_common()] + [""]
    L += ["## Needs you", ""]
    L += ["- [%s] %s: %s" % (e.get("platform", ""), e.get("person", ""), e.get("summary", "")) for e in needs] or ["- Nothing waiting."]
    L.append("")
    if warns:
        L += ["## Warnings", ""] + ["- [%s] %s" % (e.get("platform", ""), e.get("summary", "")) for e in warns] + [""]
    return "\n".join(L)


def save(day, text):
    os.makedirs(REPORTS, exist_ok=True)
    p = os.path.join(REPORTS, day + ".md")
    open(p, "w", encoding="utf-8").write(text)
    return p


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    d = args[0] if args else date.today().strftime("%Y-%m-%d")
    t = build(d)
    print(save(d, t) if "--save" in sys.argv else t)
