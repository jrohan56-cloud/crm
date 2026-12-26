#!/usr/bin/env python3
"""WhatsApp straight from the CRM to Meta (Cloud API), with no other company in between: messages and calls.

Off until you paste your own Meta app's details in WhatsApp -> Meta connection. Until then wa.py keeps using Zernio.

Meta reports new messages and calls to a small receiver on 127.0.0.1:8766. Only that receiver is made public
(Tailscale Funnel, port 8443), never the CRM itself, and it drops anything not signed with your app secret.
"""
import hashlib
import os
import hmac
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import brand  # noqa: E402
import crm

GRAPH = "https://graph.facebook.com/v24.0"
HOOK_PORT = int(os.environ.get("CRM_HOOK_PORT") or 8766)
HOOK_PATH = "/wa-hook"
KEYS = ("meta_token", "meta_app_secret", "meta_app_id", "meta_phone_id", "meta_waba_id", "meta_verify", "meta_on", "meta_calls")
WAKE = threading.Event()


def cfg():
    s = crm.settings()
    c = {k: (s.get(k) or "").strip() for k in KEYS}
    return c


def put(k, v):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, v), commit=True)


def on():
    c = cfg()
    return c["meta_on"] == "1" and bool(c["meta_token"])


def graph(method, path, body=None, params=None, token=None):
    url = GRAPH + path + ("?" + urllib.parse.urlencode(params) if params else "")
    body = brand.sign(body)   # fill in [[OWNER]], [[BOOK]] ... from your brand settings
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": "Bearer " + (token or cfg()["meta_token"]), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            err = json.loads(raw).get("error") or {}
        except ValueError:
            err = {}
        code = err.get("code")
        more = (err.get("error_data") or {}).get("details") or err.get("error_user_msg") or ""
        if code == 138038:
            more = "Another app handles calls for this number. In Meta Business Suite, set your own app as the one for calls."
        raise RuntimeError("Meta: %s (error %s)%s" % (err.get("message") or "request refused", code or e.code, " " + more if more else ""))


def init():
    crm.q("""CREATE TABLE IF NOT EXISTS wa_msgs (id TEXT PRIMARY KEY, phone TEXT, dir TEXT, text TEXT, at TEXT,
             status TEXT DEFAULT '', why TEXT DEFAULT '', files TEXT DEFAULT '', template TEXT DEFAULT '')""", commit=True)
    crm.q("CREATE INDEX IF NOT EXISTS wa_msgs_phone ON wa_msgs(phone, at)", commit=True)
    for col in ("reply_to", "reacted", "my_react", "fixed"):      # replies, reactions both ways, corrections
        try:
            crm.q("ALTER TABLE wa_msgs ADD COLUMN %s TEXT DEFAULT ''" % col, commit=True)
        except Exception:
            pass
    crm.q("CREATE TABLE IF NOT EXISTS wa_events (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT, at TEXT, done INTEGER DEFAULT 0, "
          "error TEXT DEFAULT '')", commit=True)
    crm.q("""CREATE TABLE IF NOT EXISTS wa_ring (id TEXT PRIMARY KEY, phone TEXT, name TEXT, sdp TEXT, state TEXT, at REAL,
             answered REAL DEFAULT 0)""", commit=True)
    if "debug" not in {c["name"] for c in crm.q("PRAGMA table_info(wa_ring)")}:
        crm.q("ALTER TABLE wa_ring ADD COLUMN debug TEXT DEFAULT ''", commit=True)
    if "dir" not in {c["name"] for c in crm.q("PRAGMA table_info(wa_ring)")}:
        crm.q("ALTER TABLE wa_ring ADD COLUMN dir TEXT DEFAULT 'in'", commit=True)


# ------------------------------------------------------------------ connecting
def status():
    c = cfg()
    ev = crm.q("SELECT at, error FROM wa_events ORDER BY id DESC LIMIT 1", one=True)
    return {"on": on(), "warning": routing_warning() if on() else "", "app_id": c["meta_app_id"], "phone_id": c["meta_phone_id"], "waba_id": c["meta_waba_id"],
            "token_set": bool(c["meta_token"]), "secret_set": bool(c["meta_app_secret"]), "calls": c["meta_calls"] == "1",
            "hook": hook_url(), "last_event": (ev or {}).get("at") or "", "last_error": (ev or {}).get("error") or "",
            "zernio": bool(crm.settings().get("zernio_api_key"))}


def hook_url():
    return crm.settings().get("meta_hook_url") or ""


def save(d):
    for k in ("meta_token", "meta_app_secret", "meta_app_id", "meta_phone_id", "meta_waba_id"):
        v = str(d.get(k) or "").strip()
        if not v or v == "********":
            continue
        if k.endswith("_id") and not re.fullmatch(r"\d{5,25}", v):
            raise ValueError("The IDs are numbers only. Check " + k.replace("meta_", "").replace("_", " ") + ".")
        if not re.fullmatch(r"[A-Za-z0-9_\-|.]+", v):
            raise ValueError("That key has spaces or odd characters in it. Copy it again.")
        put(k, v)


def connect():
    """Checks everything before switching over; if any step fails, the CRM keeps using Zernio."""
    c = cfg()
    for k, name in (("meta_app_id", "App ID"), ("meta_app_secret", "App secret"), ("meta_token", "Access token")):
        if not c[k]:
            raise ValueError("Add the %s first." % name)
    if not hook_url():
        raise ValueError("The public address for Meta isn't switched on yet. Set CRM_PUBLIC_URL and open port 8766 (see INSTALL.md).")
    n = graph("GET", "/" + c["meta_phone_id"], params={"fields": "display_phone_number,verified_name,quality_rating"})
    listed = graph("GET", "/%s/phone_numbers" % c["meta_waba_id"], params={"fields": "id"}).get("data") or []
    if c["meta_phone_id"] not in [x.get("id") for x in listed]:
        raise ValueError("That phone number isn't in this WhatsApp Business account.")
    if not c["meta_verify"]:
        put("meta_verify", secrets.token_urlsafe(24))
        c = cfg()
    graph("POST", "/%s/subscriptions" % c["meta_app_id"], {
        "object": "whatsapp_business_account", "callback_url": hook_url(), "verify_token": c["meta_verify"],
        "fields": "messages,calls"}, token="%s|%s" % (c["meta_app_id"], c["meta_app_secret"]))
    graph("POST", "/%s/subscribed_apps" % c["meta_waba_id"], {})
    put("meta_on", "1")
    return {"number": n.get("display_phone_number"), "name": n.get("verified_name"), "warning": routing_warning()}


ROLES = {"at": 0, "mine": False}


def owns_messages():
    """True when Meta hands customer messages to our own app. If another app has them, Meta refuses our normal replies (131070)."""
    if time.time() - ROLES["at"] > 600:
        try:
            r = graph("GET", "/%s/routing_roles" % cfg()["meta_phone_id"]).get("roles") or []
            ROLES.update(at=time.time(), mine="customer_service" in r)
        except Exception as e:
            if "routing is not enabled" in str(e):
                ROLES.update(at=time.time(), mine=True)
            else:
                return ROLES["mine"]
    return ROLES["mine"]


def routing_warning():
    """Meta lets only one business's apps answer calls on a number, when its Conversation Routing is on."""
    try:
        roles = graph("GET", "/%s/routing_roles" % cfg()["meta_phone_id"]).get("roles") or []
    except Exception:
        return ""  # routing isn't enabled: every connected app gets everything
    miss = [n for k, n in (("customer_service", "messages"), ("calls", "calls")) if k not in roles]
    return "In Meta Business Suite, make your own app the one that handles %s for this number." % " and ".join(miss) if miss else ""


def disconnect():
    if cfg()["meta_calls"] == "1":
        set_calls(False)
    put("meta_on", "0")


def set_calls(want):
    c = cfg()
    if want and not on():
        raise ValueError("Connect your Meta app first.")
    graph("POST", "/%s/settings" % c["meta_phone_id"], {"calling": dict(
        {"status": "ENABLED" if want else "DISABLED"},
        # While a SIP phone line is on (Zernio used one), Meta sends the CRM no calls at all.
        **({"sip": {"status": "DISABLED"}, "srtp_key_exchange_protocol": "DTLS", "audio": {"additional_codecs": []}} if want else {}))})
    put("meta_calls", "1" if want else "0")


# ------------------------------------------------------------------ sending
def to_field(phone):
    return {"to": phone} if phone.isdigit() else {"recipient": phone}


def send_text(phone, text, reply_to=""):
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "type": "text",
            "text": {"body": text, "preview_url": False}}
    if reply_to:
        body["context"] = {"message_id": reply_to}
    r = graph("POST", "/%s/messages" % cfg()["meta_phone_id"], dict(body, **to_field(phone)))
    return r["messages"][0]["id"]


def send_file(phone, kind, media_id, caption="", filename="", reply_to=""):
    """A photo, video, audio file or document you attach in a chat (uploaded first with upload())."""
    part = {"id": media_id}
    if caption and kind != "audio":
        part["caption"] = caption[:1020]
    if kind == "document" and filename:
        part["filename"] = filename[:240]
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "type": kind, kind: part}
    if reply_to:
        body["context"] = {"message_id": reply_to}
    r = graph("POST", "/%s/messages" % cfg()["meta_phone_id"], dict(body, **to_field(phone)))
    return r["messages"][0]["id"]


def send_reaction(phone, message_id, emoji):
    """React to a message (an empty emoji takes the reaction away)."""
    r = graph("POST", "/%s/messages" % cfg()["meta_phone_id"], dict(
        {"messaging_product": "whatsapp", "recipient_type": "individual", "type": "reaction",
         "reaction": {"message_id": message_id, "emoji": emoji}}, **to_field(phone)))
    return r["messages"][0]["id"]


def mark_read(message_id, typing=False):
    """Blue ticks on their message; with typing=True they also see "typing…" for up to 25 seconds."""
    body = {"messaging_product": "whatsapp", "status": "read", "message_id": message_id}
    if typing:
        body["typing_indicator"] = {"type": "text"}
    graph("POST", "/%s/messages" % cfg()["meta_phone_id"], body)


def send_template(phone, name, lang, params, comp=None):
    if comp is None:
        comp = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}] if params else []
    r = graph("POST", "/%s/messages" % cfg()["meta_phone_id"], dict(
        {"messaging_product": "whatsapp", "recipient_type": "individual", "type": "template",
         "template": {"name": name, "language": {"code": lang}, "components": comp}}, **to_field(phone)))
    return r["messages"][0]["id"]


def meta_link(url):
    u = urllib.parse.urlparse(url or "")
    return u.scheme == "https" and (u.hostname or "").endswith((".fbcdn.net", ".facebook.com", ".whatsapp.net", ".fbsbx.com"))


FILES_LOCK = threading.Lock()


def template_file(tid, url, kind):
    """A template's own photo or video. Meta wants it uploaded before sending; an upload lasts 30 days, so it is reused."""
    key = tid + "|" + urllib.parse.urlparse(url).path
    with FILES_LOCK:
        crm.q("CREATE TABLE IF NOT EXISTS wa_files (key TEXT PRIMARY KEY, id TEXT, at REAL)", commit=True)
        old = crm.q("SELECT * FROM wa_files WHERE key=?", (key,), one=True)
        if old and time.time() - old["at"] < 25 * 86400:
            return old["id"]
        if not meta_link(url):
            raise ValueError("Meta gave no usable %s for this template." % kind)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8"}), timeout=60) as r:
            data, mime = r.read(101 * 1024 * 1024), (r.headers.get("Content-Type") or "").split(";")[0]
        if mime not in ("image/jpeg", "image/png", "video/mp4", "video/3gpp", "application/pdf"):
            raise ValueError("This template's %s is in a format WhatsApp can't send." % kind)
        mid = upload(data, mime)
        crm.q("INSERT OR REPLACE INTO wa_files(key,id,at) VALUES(?,?,?)", (key, mid, time.time()), commit=True)
        return mid


def upload(data, mime, filename=""):
    b = secrets.token_hex(16)
    part = lambda n, v: ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, n, v)).encode()
    body = part("messaging_product", "whatsapp") + part("type", mime) + (
        "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
        % (b, re.sub(r'[^\w. -]', '_', filename)[:120] or "file." + mime.split("/")[1].split("+")[0], mime)).encode() + data + ("\r\n--%s--\r\n" % b).encode()
    req = urllib.request.Request(GRAPH + "/%s/media" % cfg()["meta_phone_id"], data=body, headers={
        "Authorization": "Bearer " + cfg()["meta_token"], "Content-Type": "multipart/form-data; boundary=" + b})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode())["id"]
    except urllib.error.HTTPError as e:
        raise RuntimeError("Meta didn't take the file (error %s): %s" % (e.code, e.read().decode("utf-8", "ignore")[:200]))


def templates():
    return graph("GET", "/%s/message_templates" % cfg()["meta_waba_id"], params={
        "limit": 100, "fields": "name,language,status,category,components"}).get("data") or []


def media(mid):
    """A photo, voice note or file somebody sent. Returns (bytes, type)."""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{3,200}", mid or ""):
        raise ValueError("Unknown file.")
    info = graph("GET", "/" + mid)
    u = urllib.parse.urlparse(info.get("url") or "")
    if u.scheme != "https" or not (u.hostname or "").endswith((".fbcdn.net", ".facebook.com", ".whatsapp.net", ".fbsbx.com")):
        raise ValueError("Meta gave no usable link for this file.")
    req = urllib.request.Request(info["url"], headers={"Authorization": "Bearer " + cfg()["meta_token"], "User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read(30 * 1024 * 1024), (info.get("mime_type") or "application/octet-stream").split(";")[0]


# ------------------------------------------------------------------ calls
def ring_now():
    """Calls still waiting for an answer. Meta gives up after about a minute."""
    crm.q("UPDATE wa_ring SET state='missed' WHERE state='ringing' AND at<?", (time.time() - 60,), commit=True)
    return crm.q("SELECT id, phone, name FROM wa_ring WHERE state='ringing' ORDER BY at DESC LIMIT 1", one=True) or {}


def ring_get(cid):
    r = crm.q("SELECT * FROM wa_ring WHERE id=?", (cid,), one=True)
    if not r:
        raise ValueError("That call is no longer there.")
    return {"id": r["id"], "name": r["name"], "phone": r["phone"], "state": r["state"], "sdp": r["sdp"]}


def call_debug(cid, info):
    """Sound numbers from the browser during a call, to see where a voice gets lost."""
    crm.q("UPDATE wa_ring SET debug=? WHERE id=?", (json.dumps(info)[:12000], cid), commit=True)


def call_action(cid, action, sdp=""):
    r = crm.q("SELECT * FROM wa_ring WHERE id=?", (cid,), one=True)
    if not r or action not in ("pre_accept", "accept", "reject", "terminate"):
        raise ValueError("That call is no longer there.")
    if action in ("pre_accept", "accept", "reject") and r["state"] not in ("ringing", "connecting"):
        raise ValueError("This call has already ended.")
    if action == "pre_accept":  # the first device to answer gets the call
        if not claim(cid):
            raise ValueError("Already answered on another device.")
    body = {"messaging_product": "whatsapp", "call_id": cid, "action": action}
    if sdp:
        body["session"] = {"sdp_type": "answer", "sdp": sdp}
    try:
        graph("POST", "/%s/calls" % cfg()["meta_phone_id"], body)
    except Exception:
        if action == "pre_accept":
            crm.q("UPDATE wa_ring SET state='ringing' WHERE id=? AND state='connecting'", (cid,), commit=True)
        raise
    if action == "accept":
        crm.q("UPDATE wa_ring SET state='live', answered=? WHERE id=?", (time.time(), cid), commit=True)
    elif action in ("reject", "terminate"):
        crm.q("UPDATE wa_ring SET state=? WHERE id=?", ("rejected" if action == "reject" else "ended", cid), commit=True)


CLAIM = threading.Lock()


def claim(cid):
    with CLAIM:
        r = crm.q("SELECT state FROM wa_ring WHERE id=?", (cid,), one=True)
        if not r or r["state"] != "ringing":
            return False
        crm.q("UPDATE wa_ring SET state='connecting' WHERE id=?", (cid,), commit=True)
        return True


# ------------------------------------------------------------------ what Meta tells us
def iso(ts):
    return datetime.fromtimestamp(int(ts or time.time()), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def parse_message(m):
    """(text to show, files) for any kind of WhatsApp message."""
    t = m.get("type") or ""
    if t == "text":
        return (m.get("text") or {}).get("body") or "", []
    if t == "button":
        return (m.get("button") or {}).get("text") or "", []
    if t == "interactive":
        i = m.get("interactive") or {}
        if i.get("type") == "call_permission_reply":
            said = (i.get("call_permission_reply") or {}).get("response")
            return "Allowed you to call them" if said == "accept" else "Didn't allow calls" if said else "Answered your call request", []
        if i.get("type") == "nfm_reply":
            import waform
            try:
                return waform.summary(json.loads((i.get("nfm_reply") or {}).get("response_json") or "{}")), []
            except Exception:
                return "📋 Form: answered", []
        return ((i.get("button_reply") or i.get("list_reply") or {}).get("title") or "[%s]" % (i.get("type") or "reply")), []
    if t in ("image", "video", "audio", "document", "sticker"):
        f = m.get(t) or {}
        return f.get("caption") or f.get("filename") or "", [{"type": "voice note" if f.get("voice") else t, "id": f.get("id") or ""}]
    if t == "location":
        l = m.get("location") or {}
        return "Location: %s %s,%s" % (l.get("name") or "", l.get("latitude"), l.get("longitude")), []
    if t == "reaction":
        return "Reacted " + ((m.get("reaction") or {}).get("emoji") or "(removed)"), []
    return "[%s]" % (t or "message"), []


def handle(body):
    """Every message on its own: one odd message never loses the others. Raises at the end if something is worth another try."""
    if not isinstance(body, dict):
        return
    bad = []
    for e in body.get("entry") or []:
        for ch in (e or {}).get("changes") or []:
            v = ch.get("value") or {}
            parts = [(k, x) for k in ("messages", "statuses", "calls") for x in v.get(k) or []]
            for k, x in parts:
                try:
                    handle_one({"entry": [{"changes": [dict(ch, value=dict({a: b for a, b in v.items() if a not in ("messages", "statuses", "calls")}, **{k: [x]}))]}]})
                except Exception as ex:
                    bad.append(ex)
    if bad:
        raise next((x for x in bad if crm.not_sent(x)), bad[0])


def handle_one(body):
    import wa
    c = cfg()
    for e in body.get("entry") or []:
        for ch in e.get("changes") or []:
            v = ch.get("value") or {}
            if (v.get("metadata") or {}).get("phone_number_id") not in (None, c["meta_phone_id"]):
                continue
            names, ids = {}, {}
            for p in v.get("contacts") or []:
                key = p.get("wa_id") or p.get("user_id") or ""
                names[key] = (p.get("profile") or {}).get("name") or ""
                ids[p.get("user_id") or ""] = p.get("wa_id") or ""
            who = lambda x: x.get("from") or ids.get(x.get("from_user_id") or "") or x.get("from_user_id") or ""
            if ch.get("field") == "messages":
                for m in v.get("messages") or []:
                    phone = who(m)
                    if not phone or m.get("type") in ("system", "unsupported"):
                        continue
                    ok = (m.get("interactive") or {}).get("call_permission_reply") or {}
                    if ok and (ok.get("response_source") == "automatic" or ok.get("response") == "accept" and crm.q(
                            "SELECT 1 FROM wa_ring WHERE phone=? AND at>?", (phone, time.time() - 300), one=True)):
                        continue  # WhatsApp adds this by itself after every call, nobody wrote to you
                    if m.get("type") == "reaction" and wa.their_reaction(phone, m.get("reaction") or {}, iso(m.get("timestamp"))):
                        continue  # shown on the message they reacted to
                    text, files = parse_message(m)
                    if m.get("type") == "document" and files:
                        files[0]["name"] = (m.get("document") or {}).get("filename") or ""
                    fresh = not crm.q("SELECT 1 FROM wa_msgs WHERE id=?", (m.get("id"),), one=True)
                    wa.incoming(phone, names.get(phone, ""), m.get("id"), text, iso(m.get("timestamp")), files,
                                reply_to=(m.get("context") or {}).get("id") or "")
                    nfm = (m.get("interactive") or {}).get("nfm_reply") if m.get("type") == "interactive" else None
                    import flows
                    if nfm and (fresh or flows.st("form-again:" + m["id"])):
                        import waform
                        flows.forget("form-again:" + m["id"])
                        try:
                            waform.answered(phone, json.loads(nfm.get("response_json") or "{}"))
                        except Exception as ex:
                            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_form_error',?)", (str(ex)[:300],), commit=True)
                            if crm.not_sent(ex):      # no connection: book it when it is back
                                flows.put("form-again:" + m["id"], "1")
                                raise
                for s in v.get("statuses") or []:
                    wa.status_update(s.get("id"), s.get("status") or "", (s.get("errors") or [{}])[0])
            elif ch.get("field") == "calls":
                for s in v.get("statuses") or []:
                    on_call_status(s)
                for x in v.get("calls") or []:
                    on_call(x, who(x), names.get(who(x), ""))


def ring_phone(cid, who):
    """Alerts again every few seconds while it rings, so a locked phone is hard to miss. Old alerts are never delivered late."""
    import push
    for n in range(5):
        r = crm.q("SELECT state FROM wa_ring WHERE id=?", (cid,), one=True)
        if not r or r["state"] != "ringing":
            return
        push.notify("📞 %s is calling" % who, "WhatsApp call. Tap now to answer.", "#call=" + cid, "call%d" % n, 30)
        time.sleep(7)


# ------------------------------------------------------------------ calling people back
def may_call(phone):
    """What Meta allows with this person right now: {"call": bool, "ask": bool}. People who called you allow it for 7 days."""
    key = "user_wa_id" if phone.isdigit() else "recipient"
    acts = {a.get("action_name"): a.get("can_perform_action") for a in
            graph("GET", "/%s/call_permissions" % cfg()["meta_phone_id"], params={key: phone}).get("actions") or []}
    return {"call": bool(acts.get("start_call")), "ask": bool(acts.get("send_call_permission_request"))}


def dial(phone, sdp):
    """Start a WhatsApp call to somebody who allowed it. Returns the call id; Meta's answer arrives as an event."""
    import wa
    if not on() or cfg()["meta_calls"] != "1":
        raise ValueError("Turn on WhatsApp calls first.")
    if "m=audio" not in sdp:
        raise ValueError("The browser didn't prepare the call. Try again.")
    # Meta refuses the whole call if the browser's private ".local" addresses are in it
    sdp = "\r\n".join(x for x in re.split(r"\r?\n", sdp) if x and not (x.startswith("a=candidate") and ".local" in x)) + "\r\n"
    if not may_call(phone)["call"]:
        raise ValueError("They haven't allowed calls from you yet. Ask them first, or call by phone.")
    r = graph("POST", "/%s/calls" % cfg()["meta_phone_id"], dict(
        {"messaging_product": "whatsapp", "action": "connect", "session": {"sdp_type": "offer", "sdp": sdp}}, **to_field(phone)))
    cid = r["calls"][0]["id"]
    lead = wa.lead_for_phone(phone) if phone.isdigit() else None
    chat = crm.q("SELECT name FROM wa_chats WHERE phone=?", (phone,), one=True)
    who = (lead and (lead["company"] or lead["name"])) or (chat and chat["name"]) or "+" + phone
    # Meta's events can arrive before this line, so keep what they already saved
    crm.q("INSERT OR IGNORE INTO wa_ring(id,phone,name,sdp,state,at,dir) VALUES(?,?,?,'','dialing',?,'out')", (cid, phone, who, time.time()), commit=True)
    crm.q("UPDATE wa_ring SET phone=?, name=?, dir='out' WHERE id=?", (phone, who, cid), commit=True)
    return cid


def ask_to_call(phone):
    """Asks for permission with WhatsApp's own Allow button. Works while the 24-hour window is open."""
    import wa
    row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY last_at DESC", (phone,), one=True)
    if not row or not wa.window_open(row["last_in_at"]):
        raise ValueError("You can ask this only within 24 hours of their last message.")
    if row["lead_id"] and crm.q("SELECT 1 FROM leads WHERE id=? AND do_not_contact=1", (row["lead_id"],), one=True):
        raise ValueError("They asked not to be contacted.")
    text = "Is it okay if I call you here on WhatsApp?"
    r = graph("POST", "/%s/messages" % cfg()["meta_phone_id"], dict(
        {"messaging_product": "whatsapp", "recipient_type": "individual", "type": "interactive", "interactive": {
            "type": "call_permission_request", "action": {"name": "call_permission_request"}, "body": {"text": text}}}, **to_field(phone)))
    wa.keep(r["messages"][0]["id"], phone, "out", text, wa.utc(), "sent")
    crm.q("UPDATE wa_chats SET last_text=?, last_dir='out', last_at=?, delivery='sent', delivery_why='' WHERE conversation_id=?",
          (text, wa.utc(), row["conversation_id"]), commit=True)


def on_out_call(x, phone):
    """Progress of a call you started: Meta's sound answer, then the end."""
    cid = x.get("id")
    crm.q("INSERT OR IGNORE INTO wa_ring(id,phone,name,sdp,state,at,dir) VALUES(?,?,?,'','dialing',?,'out')", (cid, phone, "+" + phone, time.time()),
          commit=True)
    if x.get("event") == "connect":
        crm.q("UPDATE wa_ring SET sdp=? WHERE id=? AND state IN ('dialing','calling','live')", ((x.get("session") or {}).get("sdp") or "", cid), commit=True)


def on_call_status(s):
    st = {"RINGING": "calling", "ACCEPTED": "live", "REJECTED": "rejected"}.get(s.get("status"))
    if st == "live":
        crm.q("UPDATE wa_ring SET state='live', answered=? WHERE id=? AND dir='out' AND state IN ('dialing','calling')", (time.time(), s.get("id")), commit=True)
    elif st:
        crm.q("UPDATE wa_ring SET state=? WHERE id=? AND dir='out' AND state IN ('dialing','calling')", (st, s.get("id")), commit=True)


def on_call(x, phone, name):
    import push
    import wa
    cid, inbound = x.get("id"), x.get("direction") != "BUSINESS_INITIATED"
    if not cid:
        return
    if not inbound:
        phone = re.sub(r"\D", "", str(x.get("to") or "")) or x.get("to_user_id") or phone
        known = crm.q("SELECT phone FROM wa_ring WHERE id=?", (cid,), one=True)
        phone = known["phone"] if known else phone
        if x.get("event") == "connect":
            return on_out_call(x, phone)
    lead = wa.lead_for_phone(phone) if phone.isdigit() else None
    who = (lead and (lead["company"] or lead["name"])) or name or "+" + phone
    if x.get("event") == "connect":
        born = int(x.get("timestamp") or time.time())
        if crm.q("SELECT 1 FROM wa_ring WHERE id=?", (cid,), one=True):
            return
        late = time.time() - born > 55
        crm.q("INSERT INTO wa_ring(id,phone,name,sdp,state,at) VALUES(?,?,?,?,?,?)",
              (cid, phone, who, (x.get("session") or {}).get("sdp") or "", "missed" if late else "ringing", born), commit=True)
        if not late:
            threading.Thread(target=ring_phone, args=(cid, who), daemon=True).start()
    elif x.get("event") == "terminate":
        r = crm.q("SELECT * FROM wa_ring WHERE id=?", (cid,), one=True) or {"state": "", "at": time.time(), "answered": 0}
        if crm.q("SELECT 1 FROM wa_calls WHERE id=?", (cid,), one=True):
            return
        secs = int(x.get("duration") or (time.time() - r["answered"] if r["answered"] else 0))
        errs = x.get("errors") or ([x["error"]] if isinstance(x.get("error"), dict) else [])
        end = " ".join([str(x.get("status") or "")] + ["%s %s" % (e.get("code"), e.get("message") or e.get("title") or "") for e in errs]).strip()
        crm.q("UPDATE wa_ring SET state='ended', sdp='' WHERE id=?", (cid,), commit=True)
        crm.q("INSERT INTO wa_calls(id,direction,phone,status,started_at,seconds,reason) VALUES(?,?,?,?,?,?,?)",
              (cid, "inbound" if inbound else "outbound", phone, "ended", iso(r["at"]), secs, (r["state"] + " | " + end)[:200]), commit=True)
        if lead:
            crm.log(lead["id"], "whatsapp", "WhatsApp call", ("They called, %d seconds" % secs if secs else "Missed call") if inbound
                    else "You called, %d seconds" % secs if secs else "You called, no answer")
        if inbound and not secs and r["state"] != "rejected":
            push.notify("📞 Missed call from %s" % who, "Tap to call back.", "#callback=" + phone, "missed")


TRIES = {}


def worker():
    """Every event is saved first, then handled, so a restart loses nothing."""
    init()
    threading.Thread(target=crm.keep(serve), daemon=True).start()
    while True:
        try:
            for ev in crm.q("SELECT * FROM wa_events WHERE done=0 ORDER BY id LIMIT 50"):
                err = ""
                try:
                    handle(json.loads(ev["body"]))
                except Exception as e:
                    err = "%s: %s" % (type(e).__name__, str(e)[:200])
                    n = TRIES[ev["id"]] = TRIES.get(ev["id"], 0) + 1
                    if n < 4 or crm.not_sent(e) and n < 700:      # a busy database or no connection: again in 10 seconds
                        crm.q("UPDATE wa_events SET error=? WHERE id=?", ("trying again: " + err, ev["id"]), commit=True)
                        continue
                crm.q("UPDATE wa_events SET done=1, error=?, body=CASE WHEN ?='' THEN '' ELSE body END WHERE id=?",
                      (err, err, ev["id"]), commit=True)
            crm.q("DELETE FROM wa_events WHERE done=1 AND error='' AND id<(SELECT MAX(id) FROM wa_events)-200", commit=True)
        except Exception:
            time.sleep(5)
        WAKE.wait(10)
        WAKE.clear()


class Hook(BaseHTTPRequestHandler):
    timeout = 15
    server_version, sys_version = "hook", ""

    def log_message(self, *a):
        pass

    def out(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def page(self, code, body, go=""):
        """Public form pages (forms.py): HTML with strict headers. Everything else on this port stays a webhook."""
        if body and b"[[" in body:
            body = brand.sign(body.decode("utf-8")).encode("utf-8")
        self.send_response(303 if go else code)
        if go:
            self.send_header("Location", go)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src https: data:; "
                         "form-action 'self' https://calendly.com; base-uri 'none'; frame-ancestors *")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/m/"):
            import posts
            data = posts.media_file(u.path[3:])
            if not data:
                return self.out(404)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path.startswith("/f/") and re.match(r"^[a-z0-9-]{3,60}$", u.path[3:]):
            import forms
            body = forms.page(u.path[3:])
            return self.page(200, body) if body else self.out(404)
        p = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        want = cfg()["meta_verify"]
        ch = p.get("hub.challenge") or ""
        if u.path == HOOK_PATH and want and p.get("hub.mode") == "subscribe" and ch.isalnum() and len(ch) < 200 \
                and hmac.compare_digest(p.get("hub.verify_token", "").encode(), want.encode()):
            return self.out(200, ch.encode())
        self.out(404)

    def do_POST(self):
        self.close_connection = True
        n = self.headers.get("Content-Length") or ""
        fp = urllib.parse.urlparse(self.path).path
        if fp.startswith("/f/") and re.match(r"^[a-z0-9-]{3,60}$", fp[3:]):
            if not n.isdigit() or int(n) > 20000:
                return self.out(413)
            import forms
            form = urllib.parse.parse_qs(self.rfile.read(int(n)).decode("utf-8", "ignore"), keep_blank_values=True)
            visitor = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            try:
                code, body, go = forms.submit(fp[3:], form, visitor)
            except Exception as e:
                crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('forms_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
                code, body, go = 500, forms.page_html("Sorry", b"".decode() + "<p class=lead>Something went wrong. Please try again in a minute.</p>"), ""
            return self.page(code, body, go) if body else self.out(code)
        secret = cfg()["meta_app_secret"]
        if urllib.parse.urlparse(self.path).path != HOOK_PATH or not n.isdigit() or int(n) > 1000000 or not secret:
            return self.out(404)
        raw = self.rfile.read(int(n))
        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest((self.headers.get("X-Hub-Signature-256") or "").encode(), sig.encode()):
            return self.out(403)
        crm.q("INSERT INTO wa_events(body,at) VALUES(?,?)", (raw.decode("utf-8", "ignore"), crm.now()), commit=True)
        WAKE.set()
        self.out(200, b"ok")


def serve():
    ThreadingHTTPServer((os.environ.get("CRM_HOOK_BIND") or "127.0.0.1", HOOK_PORT), Hook).serve_forever()
