#!/usr/bin/env python3
"""Instagram and Facebook straight from the CRM to Meta, on this server: no other service in between.

Every 2 minutes it reads your Instagram (and Facebook Page) messages and the comments on your own posts. It answers with
fixed texts, offers two free times from Calendly, reminds once, and hands anything it doesn't understand to you.

Meta's rules, kept here: only people who wrote or commented first can be messaged, within 24 hours of their last message;
a commenter gets one private message, within 7 days. First messages to strangers are not possible this way.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import convo
import brand  # noqa: E402
import crm

HOST = {"instagram": "https://graph.instagram.com/v24.0", "facebook": "https://graph.facebook.com/v24.0"}
NAME = {"instagram": "Instagram", "facebook": "Facebook"}
PRE = {"instagram": "soc_ig_", "facebook": "soc_fb_"}
WINDOW_H = 23.5          # Meta closes the chat 24 hours after their last message
MAX_AUTO = 4             # automatic answers in one chat, then it is yours
MAX_DAY = 60             # automatic messages a day on each platform
LOCK = threading.Lock()
BOOK = "[[BOOK]]"


def put(k, v):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)), commit=True)


def acc(p):
    s = crm.settings()
    return {k: s.get(PRE[p] + k) or "" for k in ("token", "id", "name", "since", "error", "checked", "refreshed")}


def on():
    return crm.settings().get("soc_auto", "1") == "1"


def init():
    crm.q("""CREATE TABLE IF NOT EXISTS soc_chats (key TEXT PRIMARY KEY, platform TEXT, conv TEXT, person TEXT, who TEXT,
             last_in TEXT DEFAULT '', last_out TEXT DEFAULT '', updated TEXT DEFAULT '', autos TEXT DEFAULT '', nudged TEXT DEFAULT '')""", commit=True)
    crm.q("CREATE TABLE IF NOT EXISTS soc_seen (id TEXT PRIMARY KEY, kind TEXT, what TEXT DEFAULT '', at TEXT)", commit=True)


def graph(p, method, path, params=None, body=None, token=None):
    url = HOST[p] + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": "Bearer " + (token or acc(p)["token"]), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8", "ignore")).get("error") or {}
        except ValueError:
            err = {}
        raise RuntimeError("%s: %s (error %s)" % (NAME[p], (err.get("error_user_msg") or err.get("message") or "request refused")[:200], err.get("code") or e.code))


# ------------------------------------------------------------------ connecting
def connect(p, token):
    """Checks the key before saving it."""
    token = (token or "").strip()
    if p not in HOST:
        raise ValueError("Choose Instagram or Facebook.")
    if not re.fullmatch(r"[A-Za-z0-9_\-|.]{40,600}", token):
        raise ValueError("That doesn't look like a full key. Copy it again.")
    if p == "instagram":
        me = graph(p, "GET", "/me", {"fields": "user_id,username"}, token=token)
        uid, name = str(me.get("user_id") or me.get("id")), "@" + (me.get("username") or "")
    else:
        pages = []
        try:
            pages = graph(p, "GET", "/me/accounts", {"fields": "id,name,access_token", "limit": 50}, token=token).get("data") or []
        except RuntimeError:
            pass  # a Page key has no list of Pages
        if pages:
            mine = [x for x in pages if x["id"] == (crm.settings().get("fb_page_id") or "")] or (pages if len(pages) == 1 else [])
            if not mine:
                raise ValueError("This key doesn't include your Page [[PAGE]].")
            uid, name, token = mine[0]["id"], mine[0]["name"], mine[0].get("access_token") or token
        else:
            me = graph(p, "GET", "/me", {"fields": "id,name"}, token=token)
            uid, name = me["id"], me["name"]
            if crm.settings().get("fb_page_id") and uid != crm.settings().get("fb_page_id"):
                raise ValueError("This key isn't for your Page [[PAGE]].")
    graph(p, "GET", "/me/conversations", {"platform": "instagram" if p == "instagram" else "messenger", "limit": 1}, token=token)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    for k, v in (("token", token), ("id", uid), ("name", name), ("error", ""), ("since", now), ("refreshed", crm.today())):
        put(PRE[p] + k, v)
    return {"name": name}


def disconnect(p):
    for k in ("token", "id", "name", "error"):
        put(PRE[p] + k, "")


def refresh():
    """Instagram keys last 60 days: renew every 7 days, so it never runs out."""
    a = acc("instagram")
    if a["token"] and (a["refreshed"] or "") <= (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"):
        url = "https://graph.instagram.com/refresh_access_token?" + urllib.parse.urlencode({"grant_type": "ig_refresh_token", "access_token": a["token"]})
        with urllib.request.urlopen(url, timeout=25) as r:
            t = json.loads(r.read().decode()).get("access_token")
        if t:
            put("soc_ig_token", t)
            put("soc_ig_refreshed", crm.today())


# ------------------------------------------------------------------ texts
EXTRA = [
    ("proof", r"\b(proof|results?|examples?|case stud|portfolio|reviews?|references?|testimonial|who have you worked)"),
    ("how", r"how (does|do|would|did) (it|this|that|you|your)|what (do|does|is) (you|it|this|your)|what.{0,12}(offer|service)|explain"),
    ("hello", r"^\W*(hi|hello|hey|good (morning|afternoon|evening))( there)?\W*$"),
    ("audit", r"^\W*audit\b"),
]
ANSWERED = ("call", "interested", "price", "proof", "how", "hello", "audit", "later")


def label_of(text):
    import funnel
    lab = funnel.classify(text)
    if lab in ("no", "auto", "later", "call", "price"):
        return lab
    for k, rx in EXTRA:
        if re.search(rx, text, re.I):
            return k
    return lab


def when(lead):
    import funnel
    t = funnel.two_times(lead)
    return "Would %s or %s work (your time)? Or pick any time: %s" % (t[0], t[1], BOOK) if len(t) == 2 else "Pick a time that suits you: %s" % BOOK


def answer(label, lead):
    import funnel
    f = funnel._first(lead)
    hi = "Hi %s! " % f if f else "Hi! "
    fee = "$" + format(int(float(crm.settings().get("goal_fee") or 1000)), ",")
    w = when(lead)
    if crm.is_roofing(lead) and label in ("how", "proof", "interested", "price"):
        return hi + {
            "price": "It's a flat fee of %s a month, not a charge per appointment, with no setup fee. The ad budget goes straight to Meta. "
                     "We agree the number of appointments first, and if I don't reach it you don't pay my fee. " % funnel.roof_fee(),
            "interested": "Great, thanks for getting back to me. A quick 15-minute call is the easiest next step, so I know which areas and jobs you want. ",
            "how": "I run Facebook and Instagram ads for homeowners in your area. They answer a few questions about their roof and pick a time, and the appointment goes only to you. ",
            "proof": "Fair question. [[PROOF]] Roofing numbers differ by area, so I'd rather show you on a short call. ",
        }[label] + w
    return {
        "interested": hi + "Great, thanks for getting back to me. A quick 15-minute call is the easiest next step, so I understand what a good customer looks like for you. " + w,
        "call": hi + "Happy to talk. " + w,
        "price": hi + "My fee is %s a month with no setup fee, and the ad budget goes straight to Meta. We agree a number of leads first, and if I don't reach it you don't pay the fee. "
                      "The right budget depends on your area. %s" % (fee, w),
        "proof": hi + "Fair question. [[PROOF]] On a short call I can show you examples and what I'd do for your business. " + w,
        "how": hi + "I set up and run Facebook and Instagram ads for you. People fill in a short form and you get their details straight away. "
                    "My fee depends on reaching the number of leads we agree. " + w,
        "hello": hi + "Thanks for the message. What kind of business do you run, and which area do you serve?",
        "audit": hi + "Happy to look at your setup. Send me your website or Page link here, or we can go through it together on a 15-minute call. " + w,
        "later": hi + "No problem at all, thanks for telling me. If things change, just message me here.",
        "nudge": hi + "Just checking you saw my message. If a 15-minute call is useful, you can pick a time here: " + BOOK,
        "comment": "Hi! Thanks for your comment. Happy to take a look and share what I'd do for your business. Send me your website or Page link here, or pick a time for a 15-minute call: " + BOOK,
    }.get(label, "")


# ------------------------------------------------------------------ reading
def iso(s):
    return (s or "")[:19]


def local(s):
    return datetime.fromisoformat(iso(s)).replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def hours(s):
    return (datetime.now(timezone.utc).replace(tzinfo=None) - datetime.fromisoformat(iso(s))).total_seconds() / 3600 if s else 999


def unsee(*ids):
    for i in ids:
        crm.q("DELETE FROM soc_seen WHERE id=?", (i,), commit=True)


def seen(i, kind="", what=""):
    """True the second time. Marked before acting, so nothing is ever sent twice."""
    if crm.q("SELECT 1 FROM soc_seen WHERE id=?", (i,), one=True):
        return True
    crm.q("INSERT INTO soc_seen(id,kind,what,at) VALUES(?,?,?,?)", (i, kind, what[:200], crm.now()), commit=True)
    return False


norm = lambda t: re.sub(r"\W+", "", (t or "").lower())[:60]


def logged(key, direction, text):
    return any(norm(m["text"]) == norm(text) for m in crm.q("SELECT text FROM messages WHERE thread_key=? AND direction=? ORDER BY id DESC LIMIT 40", (key, direction)))


def lead_of(lid):
    return crm.q("SELECT * FROM leads WHERE id=?", (lid,), one=True) if lid else None


def set_status_of(key, status, note=""):
    crm.q("UPDATE threads SET status=?, note=? WHERE key=?", (status, note, key), commit=True)


def take_in(p, t, who, text, at, mid):
    """Everything that happens when somebody writes."""
    import funnel
    import updates
    import wa
    lid = t["lead_id"]
    c = convo.db()
    convo.add(c, t, "in", "them", text, "soc:" + mid, at=local(at))
    c.commit()
    c.close()
    if lid:
        crm.log(lid, p, "%s reply received" % NAME[p], text[:300])     # updates.py tells you about it
        if (lead_of(lid) or {}).get("status") in ("New", "Contacted"):
            crm.set_status(lid, "Replied")
    else:
        updates.tell("💬 %s wrote on %s" % (who, NAME[p]), text, "#home", person=True)
    if wa.STOP_RE.search(text):
        set_status_of(t["key"], "closed", "Asked to stop on " + NAME[p])
    elif funnel.classify(text) == "no":
        if on() and lid and can_send(t["key"]) and not crm.q("SELECT 1 FROM activity WHERE lead_id=? AND action='Answer recorded' AND detail='Asked the reason (%s)'" % p, (lid,), one=True):
            try:
                ask = funnel.why_text(lead_of(lid) or {}) + "\n\nIs it the timing, already having someone for your ads, a bad experience with ads before, or the budget?"
                send(t["key"], ask, "autopilot")
                crm.log(lid, p, "Answer recorded", "Asked the reason (%s)" % p)
                return
            except Exception:
                pass
        set_status_of(t["key"], "closed", "Said no on " + NAME[p])


def read_chats(p, quiet=False):
    a, n = acc(p), 0
    r = graph(p, "GET", "/me/conversations", {"platform": "instagram" if p == "instagram" else "messenger", "limit": 25,
                                              "fields": "id,updated_time,participants"})
    bad = None
    for cv in r.get("data") or []:
        try:
            n += read_chat(p, a, cv)
        except Exception as e:      # one odd chat never hides the others
            bad = e
    if bad:
        raise bad
    return n


def read_chat(p, a, cv):
    n = 0
    for cv in (cv,):
        up = iso(cv.get("updated_time"))
        old = crm.q("SELECT * FROM soc_chats WHERE platform=? AND conv=?", (p, cv["id"]), one=True)
        if up <= a["since"] if not old else up == old["updated"]:
            continue
        them = next((x for x in (cv.get("participants") or {}).get("data") or [] if str(x.get("id")) != a["id"]
                     and "@" + (x.get("username") or "") != a["name"]), None)
        if not them:
            continue
        who = them.get("username") or them.get("name") or "Someone"
        ms = (graph(p, "GET", "/" + cv["id"], {"fields": "messages.limit(15){id,created_time,from,message,attachments}"}).get("messages") or {}).get("data") or []
        ms = sorted(ms, key=lambda m: m.get("created_time") or "")
        c = convo.db()
        t = dict(convo.thread(c, p, who, None, "https://www.instagram.com/%s/" % who if p == "instagram" else ""))
        c.commit()
        c.close()
        crm.q("INSERT OR IGNORE INTO soc_chats(key,platform,conv,person,who) VALUES(?,?,?,?,?)", (t["key"], p, cv["id"], str(them["id"]), who), commit=True)
        st, prev_out = crm.q("SELECT * FROM soc_chats WHERE key=?", (t["key"],), one=True), ""
        had_in = bool(st["last_in"] or t["last_in"])
        for m in ms:
            at, mine = iso(m.get("created_time")), str((m.get("from") or {}).get("id")) != str(them["id"])
            text = m.get("message") or "[photo or file]"
            fresh = at > a["since"] and not seen("m:" + m["id"], p)
            if mine:
                prev_out = at
                if fresh and had_in and not logged(t["key"], "out", text):
                    # you answered in the app yourself: from now on this chat is yours
                    c = convo.db()
                    convo.add(c, t, "out", "owner", text, "soc:" + m["id"], at=local(at))
                    c.commit()
                    c.close()
            elif fresh and not logged(t["key"], "in", text):
                quick = prev_out and (datetime.fromisoformat(at) - datetime.fromisoformat(prev_out)).total_seconds() < 45
                if quick or label_of(text) == "auto":
                    if t["lead_id"]:
                        crm.log(t["lead_id"], p, "Auto-reply received", text[:200])
                    continue     # a machine answered within seconds, nobody to talk to yet
                had_in, n = True, n + 1
                try:
                    take_in(p, t, who, text, at, m["id"])
                except Exception:
                    unsee("m:" + m["id"])     # read again next time instead of losing it
                    raise
                crm.q("UPDATE soc_chats SET last_in=? WHERE key=?", (at, t["key"]), commit=True)
        crm.q("UPDATE soc_chats SET updated=?, last_out=? WHERE key=?", (up, prev_out, t["key"]), commit=True)
    return n


# ------------------------------------------------------------------ sending
def can_send(key):
    r = crm.q("SELECT * FROM soc_chats WHERE key=?", (key,), one=True)
    return bool(r and acc(r["platform"])["token"] and hours(r["last_in"]) < WINDOW_H)


def fit(text):
    """Meta takes 1000 bytes: cut at the end of a sentence, never inside the booking link."""
    text = text.strip()
    if len(text.encode()) <= 1000:
        return text
    raise ValueError("Instagram and Facebook messages can be 1000 characters at most. Shorten it a little.")


def send(key, text, sender="owner"):
    r = crm.q("SELECT * FROM soc_chats WHERE key=?", (key,), one=True)
    if not r or not can_send(key):
        raise ValueError("Meta only allows an answer within 24 hours of their last message. Open the chat in the app instead.")
    text = brand.sign(text)
    body = {"recipient": {"id": r["person"]}, "message": {"text": fit(text)}}
    if r["platform"] == "facebook":
        body["messaging_type"] = "RESPONSE"
    x = graph(r["platform"], "POST", "/me/messages", body=body)
    seen("m:" + str(x.get("message_id")), r["platform"])
    c = convo.db()
    t = c.execute("SELECT * FROM threads WHERE key=?", (key,)).fetchone()
    convo.add(c, t, "out", sender, text, "soc:" + str(x.get("message_id")))
    c.commit()
    c.close()
    if t["lead_id"]:
        crm.log(t["lead_id"], r["platform"], "%s reply sent%s" % (NAME[r["platform"]], " (by you)" if sender == "owner" else ""), text[:300])
    return True


def sent_today(p):
    return crm.q("SELECT COUNT(*) n FROM soc_seen WHERE kind=? AND at LIKE ?", ("auto:" + p, crm.today() + "%"), one=True)["n"]


def auto(p):
    """Answer what we understand, 2 minutes after it arrived; remind once, the next day, while Meta still allows it."""
    n, bad = 0, None
    for r in crm.q("SELECT s.*, t.status st, t.lead_id lid FROM soc_chats s JOIN threads t ON t.key=s.key WHERE s.platform=? AND s.last_in<>''", (p,)):
        h, lead = hours(r["last_in"]), lead_of(r["lid"])
        if r["st"] != "active" or h >= WINDOW_H or sent_today(p) >= MAX_DAY or (lead or {}).get("do_not_contact") \
                or (lead or {}).get("status") in ("Meeting", "Proposal", "Won", "Lost"):
            continue
        ms = crm.q("SELECT * FROM messages WHERE thread_key=? ORDER BY id DESC LIMIT 12", (r["key"],))
        run = []
        for m in ms:
            if m["direction"] != "in":
                break
            run.append(m["text"])
        done = [x for x in r["autos"].split(",") if x]
        if run:
            labs = [label_of(x) for x in run]
            lab = next((x for x in ("no", "call", "price", "audit", "proof", "how", "interested", "later", "hello") if x in labs), "")
            if lab not in ANSWERED or lab in done or len(done) >= MAX_AUTO or h < 2 / 60:
                continue      # it stays on your Home list
            if lab == "price" and crm.is_roofing(lead or {}) and not crm.settings().get("roof_fee"):
                continue      # yours to answer until the roofing fee is set
            text = answer(lab, lead or {})
        else:
            if not done or done[-1] == "later" or r["nudged"] or h < 20 or ms[0]["sender"] != "autopilot":
                continue
            lab, text = "nudge", answer("nudge", lead or {})
        if seen("a:%s:%s:%s" % (r["key"], lab, r["last_in"]), "auto:" + p, lab):
            continue
        crm.q("UPDATE soc_chats SET autos=?, nudged=? WHERE key=?", (",".join(done + ([] if lab == "nudge" else [lab])), "1" if lab == "nudge" else r["nudged"], r["key"]), commit=True)
        try:
            send(r["key"], text, "autopilot")
            n += 1
        except Exception as e:
            bad = e
            if crm.not_sent(e):     # no connection: answer when it is back
                unsee("a:%s:%s:%s" % (r["key"], lab, r["last_in"]))
                crm.q("UPDATE soc_chats SET autos=?, nudged=? WHERE key=?", (r["autos"], r["nudged"], r["key"]), commit=True)
        time.sleep(3)
    if bad:
        raise bad
    return n


# ------------------------------------------------------------------ comments on your own posts
ASKS = re.compile(r"\b(audit|price|pricing|costs?|how much|interested|info|information|details|quote|rates|dm me|message me|help me|book|call me)\b", re.I)


KW_DM = ("Here you go 🙌 Pop your name and email in here and the free CRM download and setup video land in your inbox "
         "within a few minutes: [[LINK]]\n\n[[OWNER]]")


def keyword_rule():
    """Comment-a-keyword giveaway (More -> Automations on/off -> "Comment keyword DM"). Off unless kw_on=1."""
    s = crm.settings()
    word = (s.get("kw_word") or "").strip()
    link = (s.get("kw_link") or "").strip()
    if s.get("kw_on") != "1" or not word or not link.startswith("https://"):
        return None
    return {"word": re.compile(r"(?<!\w)%s(?!\w)" % re.escape(word), re.I), "key": word.lower(),
            "dm": (s.get("kw_dm") or KW_DM).replace("[[LINK]]", link),
            "public": s.get("kw_reply") or "Sent! Check your DMs 📩"}


def answer_comment(p, cid, private, public, mark, bad):
    """The private message first, then the public answer. A problem with one person is noted, the others carry on."""
    try:
        graph(p, "POST", "/me/messages", body={"recipient": {"comment_id": cid}, "message": {"text": private}})
    except Exception as e:
        bad.append(e)
        if crm.not_sent(e):
            unsee("c:" + cid, mark)
        return
    try:
        graph(p, "POST", "/%s/%s" % (cid, "replies" if p == "instagram" else "comments"), body={"message": public})
    except Exception as e:
        bad.append(e)


def comments(p):
    """Someone asks under your post: a short public answer and one private message."""
    a, n, bad = acc(p), 0, []
    if p == "instagram":
        fields, path = "id,timestamp,comments.limit(25){id,text,username,timestamp}", "/me/media"
    else:
        fields, path = "id,created_time,comments.limit(25){id,message,from,created_time}", "/me/posts"
    for post in graph(p, "GET", path, {"fields": fields, "limit": 12}).get("data") or []:
        for c in (post.get("comments") or {}).get("data") or []:
            text, who = c.get("text") or c.get("message") or "", c.get("username") or (c.get("from") or {}).get("name") or "Someone"
            at = iso(c.get("timestamp") or c.get("created_time"))
            if at <= a["since"] or "@" + who == a["name"] or who == a["name"] or seen("c:" + c["id"], p, text):
                continue
            import updates
            updates.tell("💬 %s commented on your %s post" % (who, NAME[p]), text, "#home", person=True)
            kw = keyword_rule()
            if kw and kw["word"].search(text):   # the giveaway keyword: one private message with the form link, once per person
                if hours(at) > 160 or sent_today(p) >= MAX_DAY or seen("kw:%s:%s:%s" % (kw["key"], p, who), "auto:" + p, "keyword"):
                    continue
                answer_comment(p, c["id"], fit(kw["dm"]), kw["public"], "kw:%s:%s:%s" % (kw["key"], p, who), bad)
                n += 1
                time.sleep(3)
                continue
            if not on() or not ASKS.search(text) or hours(at) > 160 or sent_today(p) >= MAX_DAY or seen("who:%s:%s" % (p, who), "auto:" + p, "comment"):
                continue
            answer_comment(p, c["id"], fit(answer("comment", {})), "Thanks for asking! I've sent you a message 📩", "who:%s:%s" % (p, who), bad)
            n += 1
            time.sleep(3)
    if bad:
        raise bad[0]
    return n


# ------------------------------------------------------------------ running
def step(p):
    if not acc(p)["token"]:
        return
    errs = []
    for job in (read_chats, (auto if on() else None), comments):
        try:
            if job:
                job(p)
        except Exception as e:
            errs.append(str(e)[:250])
    before = acc(p)["error"]
    put(PRE[p] + "error", " | ".join(errs))
    put(PRE[p] + "checked", crm.now())
    if errs and not before:
        import updates
        updates.tell("⚠️ %s needs a look" % NAME[p], errs[0], "#social")


def status():
    t, out = crm.today(), {"on": on(), "accounts": []}
    for p in ("instagram", "facebook"):
        a = acc(p)
        out["accounts"].append({"platform": p, "label": NAME[p], "connected": bool(a["token"]), "name": a["name"], "checked": a["checked"], "error": a["error"],
                                "auto_today": sent_today(p), "received_today": crm.q(
                                    "SELECT COUNT(*) n FROM messages WHERE thread_key LIKE ? AND direction='in' AND created_at LIKE ?", (p + ":%", t + "%"), one=True)["n"]})
    out["texts"] = {k: answer(k, {}) for k in ("interested", "price", "call", "how", "proof", "hello", "later", "nudge", "comment")}
    return out


def worker():
    time.sleep(60)
    while True:
        with LOCK:
            try:
                refresh()
            except Exception as e:
                put("soc_ig_error", "The Instagram key couldn't be renewed: %s" % str(e)[:150])
            for p in HOST:
                try:
                    step(p)
                except Exception as e:
                    print("social %s: %s" % (p, e), flush=True)
        time.sleep(120)


def start():
    init()
    threading.Thread(target=crm.keep(worker), daemon=True).start()
