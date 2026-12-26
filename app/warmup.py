"""Free inbox warm-up, built into the CRM.

Your own extra inboxes ("warm-up inboxes": Gmail, Yahoo, iCloud, Zoho...) trade short, natural emails with
your sending inbox every day, so Gmail/Outlook see real conversations and learn to trust your domain:

  * each day it plans a few conversation threads, spread between 8:30 and 19:30, ramping up slowly
  * the receiving inbox opens the email, sometimes stars it, and replies (threads go 2 to 4 messages)
  * if a warm-up email landed in Spam/Junk/Bulk, it is moved back to the Inbox (the strongest signal)
  * it also records WHERE your emails landed in each provider: your real inbox-placement score

Safety: it only ever touches emails it sent itself. It finds them by their exact Message-ID; nothing else in
any inbox is read, marked, moved or replied to.
"""
import imaplib
import json
import random
import re
import smtplib
import ssl
import time
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid

PRESETS = {  # provider: (smtp_host, smtp_port, imap_host, imap_port)
    "gmail": ("smtp.gmail.com", 465, "imap.gmail.com", 993),
    "yahoo": ("smtp.mail.yahoo.com", 465, "imap.mail.yahoo.com", 993),
    "icloud": ("smtp.mail.me.com", 587, "imap.mail.me.com", 993),
    "zoho": ("smtp.zoho.com", 465, "imap.zoho.com", 993),
    "aol": ("smtp.aol.com", 465, "imap.aol.com", 993),
}
SPAM_NAMES = ("[Gmail]/Spam", "Spam", "Junk", "Junk E-mail", "Junk Email", "Bulk", "Bulk Mail")
MAX_DEPTH = 3                      # 0 start, 1 reply, 2 reply, 3 closing
REPLY_CHANCE = {0: 0.9, 1: 0.75, 2: 0.5}
DAY_START, DAY_END = (8, 30), (19, 30)

STARTERS = [
    ("Quick question about Thursday", "Hi {to},\n\nAre we still good for Thursday afternoon? I can move it to Friday morning if that works better for you.\n\nThanks,\n{me}"),
    ("Notes from our call", "Hi {to},\n\nThanks for the chat earlier. I wrote up the main points and the next steps, and I'll share the doc once it's tidied up.\n\nAnything I missed?\n\n{me}"),
    ("Invoice for this month", "Hi {to},\n\nJust a heads up that this month's invoice will go out on Monday. Let me know if anything needs to change on it.\n\nBest,\n{me}"),
    ("Coffee next week?", "Hey {to},\n\nIt's been a while! Fancy a coffee next week? Tuesday or Wednesday work best for me.\n\n{me}"),
    ("The proposal draft", "Hi {to},\n\nI've finished the first draft of the proposal. Could you have a look at the pricing section when you get a minute?\n\nCheers,\n{me}"),
    ("Thanks for the intro", "Hi {to},\n\nThanks again for the introduction last week, really appreciate it. We've set up a call for the 12th.\n\n{me}"),
    ("Updated timeline", "Hi {to},\n\nSmall update: the project timeline moves out by about a week because of the holidays. Does that still work on your side?\n\nThanks,\n{me}"),
    ("Recommendation for an accountant", "Hey {to},\n\nYou mentioned you had a good accountant. Would you mind sharing their details? Mine is retiring at the end of the year.\n\n{me}"),
    ("Photos from the event", "Hi {to},\n\nThe photos from Saturday came out really well. I'll send you the link to the album tonight.\n\n{me}"),
    ("Can you check this figure?", "Hi {to},\n\nIn the report, the total for October looks a bit high to me. Could you double check it when you have time?\n\nThanks so much,\n{me}"),
    ("Lunch on Friday", "Hey {to},\n\nA few of us are getting lunch on Friday around 1pm. Want to join?\n\n{me}"),
    ("Website feedback", "Hi {to},\n\nI had a look at the new website. It looks great! Two small things: the contact page loads slowly, and one link in the footer is broken.\n\n{me}"),
    ("Next steps", "Hi {to},\n\nWhat do you think the next step should be? I'm happy to put together a short plan for us to go through.\n\nBest,\n{me}"),
    ("Book recommendation", "Hey {to},\n\nI just finished the book you recommended. Loved it, thanks! Any other good ones on your list?\n\n{me}"),
    ("Holiday schedule", "Hi {to},\n\nI'll be away from the 22nd to the 2nd. Is there anything you need from me before then?\n\nThanks,\n{me}"),
    ("Contract question", "Hi {to},\n\nQuick one on the contract: is the 30-day notice period from the date of the email or from the end of the month?\n\n{me}"),
    ("Following up on the samples", "Hi {to},\n\nDid the samples arrive OK? Let me know what you think of them once you've had a chance to look.\n\n{me}"),
    ("New office address", "Hi {to},\n\nJust letting you know we've moved. The new address is in my signature from next week, and the phone number stays the same.\n\nBest,\n{me}"),
    ("Workshop slides", "Hi {to},\n\nThanks for running the workshop yesterday. Would you be able to share the slides with the team?\n\n{me}"),
    ("Monthly check-in", "Hi {to},\n\nTime for our monthly check-in. How are things going on your side? Anything I can help with?\n\n{me}"),
]
REPLIES = [
    "Hi {to},\n\nThanks for letting me know. That works for me. Let's go with that.\n\n{me}",
    "Hey {to},\n\nGood point, I hadn't thought of that. I'll take a look today and get back to you.\n\nThanks,\n{me}",
    "Hi {to},\n\nYes, sounds good. I'll put it in the calendar.\n\n{me}",
    "Thanks {to}! Really helpful. I'll go through it this afternoon.\n\n{me}",
    "Hi {to},\n\nI think that's right, but let me double check and I'll confirm tomorrow morning.\n\n{me}",
    "Hey {to},\n\nPerfect, thank you. Tuesday is better for me if that's still an option?\n\n{me}",
    "Hi {to},\n\nGreat, thanks for sending this over. Just one question: is there a deadline on your side?\n\nBest,\n{me}",
    "Hi {to},\n\nAppreciate it! I'll share it with the rest of the team as well.\n\n{me}",
    "Hey {to},\n\nNo problem at all. Let me know if you need anything else from me.\n\n{me}",
    "Hi {to},\n\nThat makes sense. Happy to go ahead on that basis.\n\nCheers,\n{me}",
]
CLOSINGS = [
    "Great, thanks {to}! Talk soon.\n\n{me}",
    "Perfect, all sorted then. Thanks!\n\n{me}",
    "Thanks {to}, have a good rest of the week.\n\n{me}",
    "Sounds good. Speak then!\n\n{me}",
]

# --------------------------------------------------------------------------- set by crm.py at start-up
q = None            # crm.q
settings = None     # crm.settings


def init(qfn, settings_fn):
    global q, settings
    q, settings = qfn, settings_fn
    q("""CREATE TABLE IF NOT EXISTS warmup_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, name TEXT DEFAULT '', app_password TEXT,
            provider TEXT DEFAULT 'gmail', smtp_host TEXT, smtp_port INTEGER, imap_host TEXT, imap_port INTEGER,
            status TEXT DEFAULT 'active', last_error TEXT DEFAULT '', created_at TEXT)""", commit=True)
    q("""CREATE TABLE IF NOT EXISTS warmup_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT, depth INTEGER, sender TEXT, receiver TEXT,
            subject TEXT, body TEXT, message_id TEXT, in_reply_to TEXT DEFAULT '', refs TEXT DEFAULT '',
            scheduled_for TEXT, status TEXT DEFAULT 'queued', sent_at TEXT DEFAULT '', error TEXT DEFAULT '',
            folder TEXT DEFAULT '', rescued INTEGER DEFAULT 0, checked_at TEXT DEFAULT '', replied INTEGER DEFAULT 0)""",
      commit=True)


def _now():
    return datetime.now()


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def main_account(s=None):
    """Your sending inbox, from Settings > Email."""
    s = s or settings()
    host = (s.get("smtp_host") or "smtp.gmail.com").lower()
    imap_host = s.get("wu_imap_host") or ("imap.gmail.com" if "gmail" in host or "google" in host else
                                          host.replace("smtp", "imap", 1))
    return {"email": s.get("smtp_email") or "", "name": s.get("my_name") or "", "app_password": s.get("smtp_password") or "",
            "smtp_host": host, "smtp_port": int(s.get("smtp_port") or 465), "imap_host": imap_host, "imap_port": 993,
            "main": True}


def seeds(active_only=True):
    rows = q("SELECT * FROM warmup_accounts ORDER BY id")
    return [r for r in rows if r["status"] == "active"] if active_only else rows


def first_name(acc):
    n = (acc.get("name") or "").strip()
    if n:
        return n.split()[0]
    local = acc["email"].split("@")[0]
    return re.split(r"[._\-+0-9]", local)[0].title() or "there"


def provider_of(email):
    d = email.split("@")[-1].lower()
    for k in ("gmail", "googlemail", "yahoo", "ymail", "icloud", "me.com", "mac.com", "zoho", "aol", "outlook", "hotmail", "live"):
        if k in d:
            return {"googlemail": "gmail", "ymail": "yahoo", "me.com": "icloud", "mac.com": "icloud",
                    "hotmail": "outlook", "live": "outlook"}.get(k, k)
    return "other"


# --------------------------------------------------------------------------- connections
def smtp_login(acc):
    ctx = ssl.create_default_context()
    if int(acc["smtp_port"]) == 465:
        s = smtplib.SMTP_SSL(acc["smtp_host"], 465, context=ctx, timeout=30)
    else:
        s = smtplib.SMTP(acc["smtp_host"], int(acc["smtp_port"]), timeout=30)
        s.starttls(context=ctx)
    s.login(acc["email"], acc["app_password"].replace(" ", ""))
    return s


def imap_login(acc):
    m = imaplib.IMAP4_SSL(acc["imap_host"], int(acc["imap_port"] or 993), ssl_context=ssl.create_default_context(), timeout=30)
    m.login(acc["email"], acc["app_password"].replace(" ", ""))
    return m


def test_account(acc):
    """Log in to SMTP and IMAP. Returns '' if fine, else a plain-English problem."""
    try:
        smtp_login(acc).quit()
    except smtplib.SMTPAuthenticationError:
        return "Sending login refused. Use an App Password (not your normal password), with 2-Step Verification on."
    except Exception as ex:
        return "Couldn't connect to send mail (%s)." % ex
    try:
        m = imap_login(acc)
        m.logout()
    except imaplib.IMAP4.error as ex:
        return "Inbox login refused (%s). Check IMAP is turned on and the App Password is right." % ex
    except Exception as ex:
        return "Couldn't connect to the inbox (%s)." % ex
    return ""


def _spam_folder(m):
    typ, data = m.list()
    names = []
    for raw in data or []:
        line = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        mt = re.match(r'\((?P<flags>[^)]*)\)\s+"?[^"\s]*"?\s+(?P<name>.+)$', line)
        if not mt:
            continue
        name = mt.group("name").strip().strip('"')
        if "\\Junk" in mt.group("flags"):
            return name
        names.append(name)
    for n in SPAM_NAMES:
        if n in names:
            return n
    return None


def _q(name):
    return '"%s"' % name.replace('"', '\\"')


def _find(m, folder, message_id):
    typ, _ = m.select(_q(folder))
    if typ != "OK":
        return None
    typ, data = m.uid("SEARCH", None, "HEADER", "Message-ID", message_id)
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    return uids[-1] if uids else None


def _move_to_inbox(m, uid):
    caps = getattr(m, "capabilities", ())
    if "MOVE" in caps:
        return m.uid("MOVE", uid, "INBOX")[0] == "OK"
    if m.uid("COPY", uid, "INBOX")[0] != "OK":
        return False
    m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    if "UIDPLUS" in caps:
        m.uid("EXPUNGE", uid)  # removes only this one message
    return True


# --------------------------------------------------------------------------- planning
def volume_today(s=None):
    s = s or settings()
    try:
        start = datetime.strptime(s.get("wu_start") or _now().strftime("%Y-%m-%d"), "%Y-%m-%d")
    except ValueError:
        start = _now()
    days = max(0, (_now() - start).days)
    return min(int(s.get("wu_max") or 15), int(s.get("wu_from") or 3) + int(s.get("wu_step") or 1) * days)


def plan_today():
    s = settings()
    today = _now().strftime("%Y-%m-%d")
    if s.get("wu_planned") == today:
        return 0
    me, pool = main_account(s), seeds()
    q("INSERT OR REPLACE INTO settings(key,value) VALUES('wu_planned',?)", (today,), commit=True)
    if not me["email"] or not me["app_password"] or not pool:
        return 0
    n = volume_today(s)
    now = _now()
    a = now.replace(hour=DAY_START[0], minute=DAY_START[1], second=0)
    b = now.replace(hour=DAY_END[0], minute=DAY_END[1], second=0)
    a = max(a, now + timedelta(minutes=3))
    if a >= b:
        return 0
    per_seed = {x["email"]: 0 for x in pool}
    made = 0
    for i in range(n):
        seed = min(pool, key=lambda x: (per_seed[x["email"]], random.random()))
        per_seed[seed["email"]] += 1
        # 60% of threads start from a warm-up inbox (inbound), 40% from you (outbound)
        sender, receiver = (seed["email"], me["email"]) if random.random() < 0.6 else (me["email"], seed["email"])
        subj, body = random.choice(STARTERS)
        when = a + timedelta(seconds=random.randint(0, int((b - a).total_seconds())))
        q("INSERT INTO warmup_events(thread,depth,sender,receiver,subject,body,scheduled_for) VALUES(?,?,?,?,?,?,?)",
          ("%s-%d-%d" % (today, i, random.randint(1000, 9999)), 0, sender, receiver, subj, body, _fmt(when)),
          commit=True)
        made += 1
    return made


# --------------------------------------------------------------------------- sending
def _account(email, me, pool):
    if email == me["email"]:
        return me
    return next((x for x in pool if x["email"] == email), None)


def send_due(log=print):
    me, pool = main_account(), seeds()
    due = q("SELECT * FROM warmup_events WHERE status='queued' AND scheduled_for<=? ORDER BY scheduled_for LIMIT 6",
            (_fmt(_now()),))
    used = set()
    for ev in due:
        if ev["sender"] in used:
            continue  # at most one warm-up email per inbox per tick
        sender, receiver = _account(ev["sender"], me, pool), _account(ev["receiver"], me, pool)
        if not sender or not receiver:
            q("UPDATE warmup_events SET status='skipped', error='inbox removed or paused' WHERE id=?", (ev["id"],), commit=True)
            continue
        used.add(ev["sender"])
        to_first, me_first = first_name(receiver), first_name(sender)
        body = ev["body"].format(to=to_first, me=me_first)
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = ev["subject"]
        msg["From"] = formataddr((sender.get("name") or "", sender["email"]))
        msg["To"] = receiver["email"]
        msg["Date"] = formatdate(localtime=True)
        mid = make_msgid(domain=sender["email"].split("@")[-1])
        msg["Message-ID"] = mid
        if ev["in_reply_to"]:
            msg["In-Reply-To"] = ev["in_reply_to"]
            msg["References"] = (ev["refs"] + " " + ev["in_reply_to"]).strip()
        try:
            srv = smtp_login(sender)
            srv.send_message(msg)
            srv.quit()
            q("UPDATE warmup_events SET status='sent', sent_at=?, message_id=?, body=? WHERE id=?",
              (_fmt(_now()), mid, body, ev["id"]), commit=True)
        except smtplib.SMTPAuthenticationError as ex:
            _fail_account(sender, "Login refused: %s" % ex)
            q("UPDATE warmup_events SET status='failed', error=? WHERE id=?", (str(ex)[:200], ev["id"]), commit=True)
        except Exception as ex:
            q("UPDATE warmup_events SET status='failed', error=? WHERE id=?", (str(ex)[:200], ev["id"]), commit=True)
            log("warm-up send failed: %s" % ex)


def _fail_account(acc, err):
    if acc.get("main"):
        return  # never pause your main inbox from here; Settings shows email errors
    q("UPDATE warmup_accounts SET status='error', last_error=? WHERE email=?", (err[:300], acc["email"]), commit=True)


# --------------------------------------------------------------------------- receiving: open, rescue, reply
def check_received(log=print):
    me, pool = main_account(), seeds()
    since = _fmt(_now() - timedelta(days=2))
    ready = _fmt(_now() - timedelta(minutes=2))
    rows = q("SELECT * FROM warmup_events WHERE status='sent' AND folder='' AND sent_at>=? AND sent_at<=?", (since, ready))
    stale = _fmt(_now() - timedelta(hours=24))
    by_receiver = {}
    for ev in rows:
        by_receiver.setdefault(ev["receiver"], []).append(ev)
    for email, evs in by_receiver.items():
        acc = _account(email, me, pool)
        if not acc:
            continue
        try:
            m = imap_login(acc)
        except Exception as ex:
            if "AUTHENTICATIONFAILED" in str(ex) or "Invalid credentials" in str(ex):
                _fail_account(acc, "Inbox login refused: %s" % ex)
            continue
        try:
            spam = _spam_folder(m)
            for ev in evs:
                folder, uid = "inbox", _find(m, "INBOX", ev["message_id"])
                if not uid and spam:
                    uid = _find(m, spam, ev["message_id"])
                    if uid:
                        folder = "spam"
                        _move_to_inbox(m, uid)          # the "Not spam" signal
                        m.select("INBOX")
                        uid = _find(m, "INBOX", ev["message_id"])
                if not uid:
                    if ev["sent_at"] < stale:
                        q("UPDATE warmup_events SET folder='missing', checked_at=? WHERE id=?", (_fmt(_now()), ev["id"]),
                          commit=True)
                    continue
                m.uid("STORE", uid, "+FLAGS", "(\\Seen)")              # opened
                if random.random() < 0.2:
                    m.uid("STORE", uid, "+FLAGS", "(\\Flagged)")       # starred
                q("UPDATE warmup_events SET folder=?, rescued=?, checked_at=? WHERE id=?",
                  (folder, 1 if folder == "spam" else 0, _fmt(_now()), ev["id"]), commit=True)
                _maybe_reply(ev)
        except Exception as ex:
            log("warm-up inbox check failed for %s: %s" % (email, ex))
        finally:
            try:
                m.logout()
            except Exception:
                pass


def _maybe_reply(ev):
    depth = ev["depth"]
    if depth >= MAX_DEPTH or random.random() > REPLY_CHANCE.get(depth, 0):
        return
    body = random.choice(CLOSINGS if depth + 1 == MAX_DEPTH else REPLIES)
    subj = ev["subject"] if ev["subject"].lower().startswith("re:") else "Re: " + ev["subject"]
    when = _now() + timedelta(minutes=random.randint(12, 95))
    q("INSERT INTO warmup_events(thread,depth,sender,receiver,subject,body,in_reply_to,refs,scheduled_for) "
      "VALUES(?,?,?,?,?,?,?,?,?)",
      (ev["thread"], depth + 1, ev["receiver"], ev["sender"], subj, body, ev["message_id"],
       (ev["refs"] + " " + (ev["in_reply_to"] or "")).strip(), _fmt(when)), commit=True)
    q("UPDATE warmup_events SET replied=1 WHERE id=?", (ev["id"],), commit=True)


# --------------------------------------------------------------------------- worker + stats
def tick(log=print):
    if settings().get("wu_enabled") != "1":
        return
    plan_today()
    send_due(log)
    check_received(log)


def worker(stop_event=None, log=print):
    time.sleep(20)
    while True:
        try:
            tick(log)
        except Exception as ex:
            log("warm-up tick failed: %s" % ex)
        time.sleep(300)


def stats():
    s = settings()
    me = main_account(s)
    today = _now().strftime("%Y-%m-%d")
    days = []
    for i in range(13, -1, -1):
        d = (_now() - timedelta(days=i)).strftime("%Y-%m-%d")
        r = q("SELECT COUNT(*) sent, SUM(sender=?) mine, SUM(folder='spam') spam, SUM(folder='inbox') inbox "
              "FROM warmup_events WHERE status='sent' AND sent_at LIKE ?", (me["email"], d + "%"), one=True)
        days.append({"date": d, "sent": r["sent"] or 0, "mine": r["mine"] or 0, "spam": r["spam"] or 0,
                     "inbox": r["inbox"] or 0})
    # where YOUR emails landed at each provider (last 14 days)
    since = (_now() - timedelta(days=14)).strftime("%Y-%m-%d")
    placement = {}
    for r in q("SELECT receiver, folder FROM warmup_events WHERE status='sent' AND sender=? AND folder IN ('inbox','spam') "
               "AND sent_at>=?", (me["email"], since)):
        p = placement.setdefault(provider_of(r["receiver"]), {"inbox": 0, "spam": 0})
        p[r["folder"]] += 1
    t = q("SELECT COUNT(*) planned, SUM(status='sent') sent, SUM(status='queued') queued, SUM(rescued) rescued, "
          "SUM(status='failed') failed FROM warmup_events WHERE scheduled_for LIKE ?", (today + "%",), one=True)
    recent = q("SELECT sender, receiver, subject, status, folder, rescued, sent_at, scheduled_for, error FROM warmup_events "
               "ORDER BY id DESC LIMIT 25")
    accounts = [{k: r[k] for k in ("id", "email", "name", "provider", "status", "last_error")} for r in seeds(False)]
    return {"enabled": s.get("wu_enabled") == "1", "main": me["email"], "main_ready": bool(me["email"] and me["app_password"]),
            "volume_today": volume_today(s), "today": {k: (t[k] or 0) for k in t}, "days": days,
            "placement": placement, "recent": recent, "accounts": accounts,
            "settings": {k: s.get(k, d) for k, d in (("wu_from", "3"), ("wu_step", "1"), ("wu_max", "15"),
                                                     ("wu_start", ""))}}
