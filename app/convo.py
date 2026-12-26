#!/usr/bin/env python3
"""Conversation tracker for Instagram, Facebook and LinkedIn chats (one thread per person per platform).

Every message the autopilots send, every reply a prospect sends, and every message you send yourself
is stored here, so the CRM shows full chats and the reply desk knows when to keep talking and when to stop.

Thread status:
  active       autopilot keeps replying in this chat until a meeting is booked
  needs_owner  autopilot paused: a question only you should answer (you reply, or sets it back to active)
  owner        you sent a message yourself: autopilot never writes in this chat again (unless set to active)
  booked       a call is booked: no more selling, only the reminder before the call
  closed       they said no / stop: nothing more is sent

CLI (PLATFORM = instagram | facebook | linkedin | whatsapp; WHO = their @handle, profile URL or name):
  python3 convo.py out PLATFORM WHO "text" [--lead ID] [--by autopilot|owner] [--url URL]
  python3 convo.py in  PLATFORM WHO "text" [--lead ID] [--url URL]
  python3 convo.py show PLATFORM WHO [--lead ID]     -> status + last messages (read before replying)
  python3 convo.py set  PLATFORM WHO STATUS ["note"] [--lead ID]
  python3 convo.py list [STATUS]
  python3 convo.py backfill                           -> build threads from past CRM activity (safe to rerun)
"""
import json, os, re, sqlite3, sys
from datetime import datetime
DATA = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder

DB = os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db")
PLATFORMS = ("instagram", "facebook", "linkedin", "whatsapp", "email")
STATUSES = ("active", "needs_owner", "owner", "booked", "closed")
PNAME = {"instagram": "Instagram", "facebook": "Facebook", "linkedin": "LinkedIn", "whatsapp": "WhatsApp", "email": "Email"}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def db():
    c = sqlite3.connect(DB, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS threads (
        key TEXT PRIMARY KEY, platform TEXT, who TEXT, lead_id INTEGER, url TEXT DEFAULT '',
        status TEXT DEFAULT 'active', note TEXT DEFAULT '', last_in TEXT DEFAULT '', last_out TEXT DEFAULT '',
        last_text TEXT DEFAULT '', updated_at TEXT);
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, thread_key TEXT, direction TEXT, sender TEXT,
        text TEXT, created_at TEXT, source TEXT DEFAULT '');
    CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_key, id);
    """)
    return c


def handle_of(s):
    """'https://www.instagram.com/foo/' -> 'foo'; '@Foo' -> 'foo'; names are kept, lower-cased."""
    s = (s or "").strip()
    m = re.search(r"(?:instagram\.com|facebook\.com|linkedin\.com/in|linkedin\.com/company)/([^/?#]+)", s, re.I)
    if m:
        s = m.group(1)
    return s.lstrip("@").strip().lower()


def find_lead(c, platform, who):
    h = handle_of(who)
    if not h or platform not in PLATFORMS:
        return None
    for r in c.execute("SELECT id, %s u FROM leads WHERE %s<>''" % (platform, platform)):
        if handle_of(r["u"]) == h:
            return r["id"]
    r = c.execute("SELECT id FROM leads WHERE lower(company)=? OR lower(name)=?", (h, h)).fetchone()
    return r["id"] if r else None


def thread(c, platform, who="", lead_id=None, url="", create=True):
    platform = platform.lower()
    if platform not in PLATFORMS:
        sys.exit("platform must be instagram, facebook, linkedin or whatsapp")
    if lead_id is None and who:
        lead_id = find_lead(c, platform, who)
    key = "%s:lead:%s" % (platform, lead_id) if lead_id else "%s:%s" % (platform, handle_of(who))
    t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
    if not t and lead_id and who:  # a chat logged earlier by handle, now matched to a lead: merge it
        old = "%s:%s" % (platform, handle_of(who))
        if c.execute("SELECT 1 FROM threads WHERE key=?", (old,)).fetchone():
            c.execute("UPDATE threads SET key=?, lead_id=? WHERE key=?", (key, lead_id, old))
            c.execute("UPDATE messages SET thread_key=? WHERE thread_key=?", (key, old))
            t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
    if not t and create:
        if not who and lead_id:
            r = c.execute("SELECT name, company FROM leads WHERE id=?", (lead_id,)).fetchone()
            who = (r and (r["company"] or r["name"])) or str(lead_id)
        c.execute("INSERT INTO threads(key,platform,who,lead_id,url,updated_at) VALUES(?,?,?,?,?,?)",
                  (key, platform, who, lead_id, url, now()))
        t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
    if t and url and not t["url"]:
        c.execute("UPDATE threads SET url=? WHERE key=?", (url, key))
    return t


def lead_booked(c, lead_id):
    if not lead_id:
        return False
    r = c.execute("SELECT status FROM leads WHERE id=?", (lead_id,)).fetchone()
    return bool(r and r["status"] in ("Meeting", "Proposal", "Won"))


def add(c, t, direction, sender, text, source="", at=None):
    at = at or now()
    c.execute("INSERT INTO messages(thread_key,direction,sender,text,created_at,source) VALUES(?,?,?,?,?,?)",
              (t["key"], direction, sender, text, at, source))
    col = "last_in" if direction == "in" else "last_out"
    status = t["status"]
    if sender == "owner":
        status = "owner"
    elif direction == "in" and status == "needs_owner":
        status = "needs_owner"
    if lead_booked(c, t["lead_id"]) and status in ("active", "needs_owner"):
        status = "booked"
    c.execute("UPDATE threads SET %s=?, last_text=?, status=?, updated_at=? WHERE key=?" % col,
              (at, (text or "")[:200], status, at, t["key"]))


def record_out(platform, lead_id, text, who="", sender="autopilot", source="", url=""):
    """Called by the queue helpers whenever an autopilot sends a message."""
    c = db()
    t = thread(c, platform, who, lead_id, url)
    add(c, t, "out", sender, text, source)
    c.commit()
    c.close()


def record_in(platform, lead_id, text, who="", source="", url=""):
    c = db()
    t = thread(c, platform, who, lead_id, url)
    add(c, t, "in", "them", text, source)
    c.commit()
    c.close()


def show(c, t, n=15):
    if lead_booked(c, t["lead_id"]) and t["status"] in ("active", "needs_owner"):
        c.execute("UPDATE threads SET status='booked' WHERE key=?", (t["key"],))
        t = c.execute("SELECT * FROM threads WHERE key=?", (t["key"],)).fetchone()
    lead = c.execute("SELECT id, name, company, status, category, city FROM leads WHERE id=?",
                     (t["lead_id"],)).fetchone() if t["lead_id"] else None
    msgs = c.execute("SELECT direction, sender, text, created_at FROM messages WHERE thread_key=? ORDER BY id DESC LIMIT ?",
                     (t["key"], n)).fetchall()[::-1]
    return {"key": t["key"], "platform": t["platform"], "who": t["who"], "status": t["status"], "note": t["note"],
            "url": t["url"], "lead": dict(lead) if lead else None,
            "autopilot_may_reply": t["status"] == "active",
            "messages": [dict(m) for m in msgs]}


def backfill():
    c = db()
    out = {"Instagram DM sent": "instagram", "Facebook message sent": "facebook", "Facebook follow-up sent": "facebook",
           "LinkedIn message sent": "linkedin", "LinkedIn follow-up sent": "linkedin"}
    inn = {"Facebook reply received": "facebook", "LinkedIn reply received": "linkedin",
           "Instagram reply received": "instagram"}
    done = {r[0] for r in c.execute("SELECT source FROM messages WHERE source LIKE 'activity:%'")}
    n = 0
    for r in c.execute("SELECT id, lead_id, action, detail, created_at FROM activity WHERE lead_id IS NOT NULL "
                       "AND action IN (%s) ORDER BY id" % ",".join("?" * (len(out) + len(inn))),
                       list(out) + list(inn)).fetchall():
        src = "activity:%d" % r["id"]
        if src in done:
            continue
        p = out.get(r["action"]) or inn.get(r["action"])
        t = thread(c, p, "", r["lead_id"])
        add(c, t, "out" if r["action"] in out else "in", "autopilot" if r["action"] in out else "them",
            r["detail"] or "", src, r["created_at"])
        n += 1
    c.commit()
    print("backfilled %d messages" % n)


def main():
    a = sys.argv[1:]
    opts = {}
    for k in ("--lead", "--by", "--url"):
        if k in a:
            i = a.index(k)
            opts[k] = a[i + 1]
            del a[i:i + 2]
    if not a:
        print(__doc__)
        return
    cmd, lead = a[0], (int(opts["--lead"]) if "--lead" in opts else None)
    c = db()
    if cmd in ("out", "in"):
        platform, who, text = a[1], a[2], a[3]
        t = thread(c, platform, who, lead, opts.get("--url", ""))
        if cmd == "out":
            add(c, t, "out", opts.get("--by", "autopilot"), text, "cli")
            if t["lead_id"]:
                c.execute("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
                          (t["lead_id"], platform, "%s reply sent%s" % (PNAME[platform],
                           " (by you)" if opts.get("--by") == "owner" else ""), text[:300], now()))
        else:
            add(c, t, "in", "them", text, "cli")
            if t["lead_id"]:
                c.execute("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
                          (t["lead_id"], platform, "%s reply received" % PNAME[platform], text[:300], now()))
                st = c.execute("SELECT status FROM leads WHERE id=?", (t["lead_id"],)).fetchone()
                if st and st["status"] in ("New", "Contacted"):
                    c.execute("UPDATE leads SET status='Replied' WHERE id=?", (t["lead_id"],))
                    c.execute("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
                              (t["lead_id"], "system", "Stage changed", "%s → Replied" % st["status"], now()))
        c.commit()
        print(json.dumps(show(c, c.execute("SELECT * FROM threads WHERE key=?", (t["key"],)).fetchone()), indent=1))
    elif cmd == "show":
        t = thread(c, a[1], a[2] if len(a) > 2 else "", lead, create=False)
        print(json.dumps(show(c, t) if t else {"status": "new", "autopilot_may_reply": True, "messages": []}, indent=1))
        c.commit()
    elif cmd == "set":
        status = a[3]
        if status not in STATUSES:
            sys.exit("status must be one of " + ", ".join(STATUSES))
        t = thread(c, a[1], a[2], lead)
        c.execute("UPDATE threads SET status=?, note=?, updated_at=? WHERE key=?",
                  (status, a[4] if len(a) > 4 else t["note"], now(), t["key"]))
        c.commit()
        print("ok", t["key"], status)
    elif cmd == "list":
        where = "WHERE status=?" if len(a) > 1 else ""
        rows = c.execute("SELECT key, who, status, last_in, last_out, last_text FROM threads %s ORDER BY updated_at DESC"
                         % where, a[1:2]).fetchall()
        print(json.dumps([dict(r) for r in rows], indent=1))
    elif cmd == "backfill":
        backfill()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
