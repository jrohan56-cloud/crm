#!/usr/bin/env python3
"""One inbox for every channel (Messages → All): WhatsApp, email, Instagram, Facebook and LinkedIn conversations in one list,
newest first, with "waiting for me" on top, and one reply box that sends on the right channel."""
import time
from datetime import datetime, timezone

import convo
import crm
import funnel

ICON = {"whatsapp": "💬", "email": "✉️", "instagram": "📷", "facebook": "📘", "linkedin": "🔗"}


def utc(local):
    """CRM times are server-local ('2026-12-15 16:19'); WhatsApp's are UTC. Everything becomes UTC for sorting."""
    if not local:
        return ""
    try:
        return datetime.fromtimestamp(time.mktime(time.strptime(local[:16], "%Y-%m-%d %H:%M")), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return local


def listing():
    import wa
    rows, own = [], wa.owners()  # read once, not for every chat
    for c in crm.q("""SELECT c.*, l.company, l.name, l.do_not_contact dnc FROM wa_chats c LEFT JOIN leads l ON l.id=c.lead_id
                      WHERE COALESCE(c.last_at,'')<>''"""):
        if (c["phone"] or "") in own:
            continue    # your own number, used for tests and alerts
        auto = c["last_dir"] == "in" and funnel.classify(c["last_text"] or "") == "auto"
        rows.append({"kind": "wa", "id": c["conversation_id"], "channel": "whatsapp", "lead_id": c["lead_id"],
                     "who": crm.clean_company(c["company"]) or c["name"] or ("+" + c["phone"]), "text": c["last_text"] or "",
                     "at": (c["last_at"] or "")[:19], "dir": c["last_dir"] or "", "unread": c["unread"] or 0,
                     "waiting": c["last_dir"] == "in" and not auto and not c["dnc"], "wrote": bool(c["last_in_at"])})
    for t in crm.q("""SELECT t.*, l.company, l.name, l.do_not_contact dnc,
                        (SELECT direction FROM messages m WHERE m.thread_key=t.key ORDER BY id DESC LIMIT 1) last_dir
                      FROM threads t LEFT JOIN leads l ON l.id=t.lead_id WHERE t.platform<>'whatsapp'"""):
        last = max(t["last_in"] or "", t["last_out"] or "")
        if not last:
            continue
        auto = t["last_dir"] == "in" and funnel.classify(t["last_text"] or "") == "auto"
        rows.append({"kind": "thread", "id": t["key"], "channel": t["platform"], "lead_id": t["lead_id"],
                     "who": crm.clean_company(t["company"]) or t["name"] or t["who"] or "?", "text": t["last_text"] or "",
                     "at": utc(last), "dir": t["last_dir"] or "", "unread": 0, "status": t["status"],
                     "waiting": t["last_dir"] == "in" and not auto and not t["dnc"] and t["status"] not in ("closed",), "wrote": bool(t["last_in"])})
    for r in rows:
        r["icon"] = ICON.get(r["channel"], "💬")
    rows.sort(key=lambda r: r["at"], reverse=True)
    counts = {"waiting": sum(1 for r in rows if r["waiting"]), "wrote": sum(1 for r in rows if r["wrote"]), "all": len(rows)}
    for ch in ICON:
        counts[ch] = sum(1 for r in rows if r["channel"] == ch and r["wrote"])
    return {"rows": rows[:400], "counts": counts}


def thread(key):
    c = convo.db()
    t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
    out = convo.show(c, t, 200) if t else {}
    c.commit()
    c.close()
    if not out:
        raise ValueError("Conversation not found.")
    lead = out.get("lead") or {}
    last_in = next((m for m in reversed(out.get("messages") or []) if m["direction"] == "in"), None)
    label = funnel.classify(last_in["text"]) if last_in else ""
    full = dict(crm.q("SELECT * FROM leads WHERE id=?", (lead["id"],), one=True) or {}) if lead.get("id") else {}
    out["label"] = funnel.LABEL_TEXT.get(label, "") if label else ""
    out["suggestion"] = funnel.draft(label, full) if last_in and full and label not in ("auto",) else ""
    out["can_reply"], out["why_not"] = can_reply(out["platform"], key, full)
    return out


def can_reply(platform, key, lead):
    if lead.get("do_not_contact"):
        return False, "They asked not to be contacted."
    if platform == "email":
        return (True, "") if lead.get("email") else (False, "This lead has no email address.")
    if platform in ("instagram", "facebook"):
        import social
        return (True, "") if social.can_send(key) else (False, "Meta only allows answers within 24 hours of their last message, and needs your Meta keys connected. Copy it and answer in the app.")
    if platform == "linkedin":
        return False, "LinkedIn allows no sending from a server. Copy it, open LinkedIn, send, then tap “I sent it”."
    return False, ""


def reply(key, text):
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a message first.")
    if "[" in text and "]" in text and "answer" in text.lower():
        raise ValueError("Fill in the part in [brackets] first.")
    platform = key.split(":")[0]
    t = crm.q("SELECT * FROM threads WHERE key=?", (key,), one=True)
    if not t:
        raise ValueError("Conversation not found.")
    lead = dict(crm.q("SELECT * FROM leads WHERE id=?", (t["lead_id"],), one=True) or {}) if t["lead_id"] else {}
    ok, why = can_reply(platform, key, lead)
    if not ok:
        raise ValueError(why)
    if platform == "email":
        funnel._send_email(lead, text)
        convo.record_out("email", lead["id"], text, who=lead["email"], sender="owner", source="inbox")
        crm.log(lead["id"], "email", "Email reply sent", text[:300])
    else:
        import social
        social.send(key, text, "owner")
    if lead.get("status") in ("New", "Contacted"):
        crm.set_status(lead["id"], "Replied")
    return True


def mark_sent(key, text=""):
    """LinkedIn: you sent it yourself; keep a copy so the conversation is complete."""
    c = convo.db()
    t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
    if t:
        convo.add(c, t, "out", "owner", text or "(answered on LinkedIn)", "inbox")
    c.commit()
    c.close()
