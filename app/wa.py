#!/usr/bin/env python3
"""WhatsApp, straight to Meta (meta.py) or through Zernio until that is connected, run by the CRM itself.

* Daily send: an approved WhatsApp template to a few new leads in your industries (Settings: wa_daily, wa_hour).
* US numbers are never sent the template: Meta doesn't deliver marketing templates to them (error 131049).
* Delivery check: a send only counts once Meta has not failed it; failures are logged with the reason, never retried.
* Reply watcher: every 20 seconds, reads your WhatsApp chats in Zernio, saves their replies to the CRM chat
  tracker (💬 Chats), moves the lead to Replied, stops on STOP / "Not interested", and notices when you
  message someone yourself (the autopilot then leaves that chat to you).
* Replies inside the chat are written by the reply desk, the same as Instagram/LinkedIn,
  or by you from the CRM.

CLI:
  python3 wa.py status            -> settings, template status, today's sends, candidates
  python3 wa.py candidates [N]    -> who the next daily send would go to (sends nothing)
  python3 wa.py poll              -> read replies once
  python3 wa.py send LEAD_ID      -> send the template to one lead now
  python3 wa.py reply LEAD_ID "text"   -> free-form reply in that lead's chat (only within 24h of their last message)
  python3 wa.py reply-phone PHONE "text" -> same, for a chat with someone who isn't a CRM lead
  python3 wa.py inbox             -> chats waiting for an answer (active, their message last, inside the 24h window)
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import crm  # noqa: E402
import convo  # noqa: E402
import localtime  # noqa: E402
import meta  # noqa: E402
import push  # noqa: E402

API = "https://zernio.com/api/v1"
DEFAULTS = {"wa_on": "0", "wa_daily": "20", "wa_hour": "19", "wa_template": "lead_gen_intro_v2", "wa_lang": "en",
            "wa_account": "", "zernio_api_key": "", "wa_owner": ""}
INDUSTRIES = ("Interior Design", "Outdoor Living", "Airbnb / Short-term Rental", "Real Estate", "HVAC & Roofing")
STOP_RE = re.compile(r"^\s*(stop|unsubscribe|remove me|leave me alone|(don'?t|do not) (message|contact|text|email))\b", re.I)   # "not interested" gets one "why?" first
TOLL_FREE_US = ("1800", "1833", "1844", "1855", "1866", "1877", "1888")


# +1 area codes that are NOT the United States (Canada and the Caribbean); every other +1 number is American
NOT_US = set("""204 226 236 249 250 257 263 289 306 343 354 365 367 368 382 387 403 416 418 428 431 437 438 450 460 468 474
506 514 519 548 579 581 584 587 600 604 613 639 647 672 683 705 709 742 753 778 780 782 807 819 825 867 873 879 902 905 942
242 246 264 268 284 345 441 473 649 658 664 721 758 767 784 809 829 849 868 869 876""".split())
REASONS = {"131049": "Meta held this message back. It limits marketing messages, and doesn't deliver them to US numbers at all.",
           "131026": "This number can't receive it: usually it isn't on WhatsApp (an office line, for example).",
           "131050": "This person turned off marketing messages from you.",
           "131047": "More than 24 hours since their last message, so WhatsApp only allows a template.",
           "131037": "Meta hasn't approved the number's display name yet.",
           "131042": "Meta has a problem with the payment method on your WhatsApp Business account."}
LOCK = threading.Lock()


def is_us(phone):
    return phone.startswith("1") and len(phone) == 11 and phone[1:4] not in NOT_US


def likely_mobile(phone):
    """Where a country's numbering shows it, skip landlines: they are almost never on WhatsApp."""
    if phone.startswith("65"):
        return phone[2:3] in ("8", "9")
    if phone.startswith("971"):
        return phone[3:4] == "5"
    if phone.startswith("44"):
        return phone[2:3] == "7" and not phone.startswith("447700900")  # 07700 900xxx is a made-up range used on websites
    if phone.startswith("61"):
        return phone[2:3] == "4"
    if phone.startswith("91"):
        return phone[2:3] in "6789"
    return True


def cfg():
    s = crm.settings()
    return {k: (s.get(k) if s.get(k) not in (None, "") else v) for k, v in DEFAULTS.items()}


def api(method, path, body=None, params=None):
    key = cfg()["zernio_api_key"].strip()
    if not key:
        raise ValueError("Add your Zernio API key in Settings → WhatsApp first.")
    url = API + path + ("?" + urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
                        if params else "")
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                          "User-Agent": "OutreachCRM/1.0"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "ignore")[:400]
            if e.code == 429 and attempt < 3:  # Zernio allows 60 calls a minute: wait as told, then retry
                m = re.search(r'"retryAfterSeconds":\s*(\d+)', msg)
                time.sleep(min(65, int(m.group(1)) if m else 20) + 1)
                continue
            raise RuntimeError("Zernio %s %s: %s" % (e.code, path, msg))


def db_init():
    crm.q("""CREATE TABLE IF NOT EXISTS wa_chats (conversation_id TEXT PRIMARY KEY, lead_id INTEGER, phone TEXT,
             last_seen TEXT DEFAULT '', updated_at TEXT DEFAULT '')""", commit=True)
    meta.init()
    have = {c["name"] for c in crm.q("PRAGMA table_info(wa_chats)")}
    for col in ("name", "last_text", "last_dir", "last_at", "last_in_at", "delivery", "delivery_why"):
        if col not in have:
            crm.q("ALTER TABLE wa_chats ADD COLUMN %s TEXT DEFAULT ''" % col, commit=True)
    if "unread" not in have:
        crm.q("ALTER TABLE wa_chats ADD COLUMN unread INTEGER DEFAULT 0", commit=True)
    crm.q("""CREATE TABLE IF NOT EXISTS wa_calls (id TEXT PRIMARY KEY, direction TEXT, phone TEXT, status TEXT, started_at TEXT,
             seconds INTEGER DEFAULT 0, reason TEXT DEFAULT '', cost REAL DEFAULT 0)""", commit=True)


# ------------------------------------------------------------------ numbers and leads
def phone_of(lead):
    raw = lead.get("whatsapp") or lead.get("phone") or ""
    if len(re.sub(r"\D", "", raw)) < 7:
        return ""
    n = crm.wa_number(raw, crm.settings().get("country_code") or "", lead.get("city") or lead.get("address") or "")
    if len(n) < 10 or len(n) > 15:
        return ""
    if n.startswith(TOLL_FREE_US):          # toll-free numbers aren't on WhatsApp
        return ""
    if n.startswith("44") and not n.startswith("447"):   # UK landline, not a mobile
        return ""
    return n


def lead_for_phone(phone):
    for r in crm.q("SELECT * FROM leads WHERE phone<>'' OR whatsapp<>''"):
        if phone_of(r) == phone:
            return r
    return None


def already_sent(lead_id):
    return bool(crm.q("SELECT 1 FROM activity WHERE lead_id=? AND action IN ('WhatsApp sent','WhatsApp not delivered') "
                      "LIMIT 1", (lead_id,), one=True))


def candidates(n=20):
    out = []
    rows = crm.q("SELECT * FROM leads WHERE status IN ('New','Contacted') AND do_not_contact=0 AND category IN (%s) "
                 "ORDER BY CASE status WHEN 'Contacted' THEN 0 ELSE 1 END, id" % ",".join("?" * len(INDUSTRIES)),
                 INDUSTRIES)
    for r in rows:
        if "off-icp" in (r.get("tags") or "").lower() or already_sent(r["id"]) or not localtime.open_now(r, 9, 18):
            continue
        if crm.NOT_TARGET.search(r.get("company") or "") or crm.q(
                "SELECT 1 FROM activity WHERE lead_id=? AND action='WhatsApp failed' LIMIT 1", (r["id"],), one=True):
            continue
        p = phone_of(r)
        if p and not is_us(p) and likely_mobile(p):
            r["wa"] = p
            out.append(r)
        if len(out) >= n:
            break
    return out


def sent_today():
    return crm.q("SELECT COUNT(*) n FROM activity WHERE action IN ('WhatsApp sent','WhatsApp not delivered') AND created_at LIKE ?",
                 (crm.today() + "%",), one=True)["n"]


# ------------------------------------------------------------------ sending
def chat_id(phone):
    """The chat with this number, if there is one."""
    r = crm.q("SELECT conversation_id c FROM wa_chats WHERE phone=? ORDER BY last_at DESC LIMIT 1", (phone,), one=True)
    return r["c"] if r else ""


def keep(mid, phone, direction, text, at, status="", files=None, template="", reply_to=""):
    """Our own copy of every message, so the chat never depends on another company."""
    crm.q("INSERT OR IGNORE INTO wa_msgs(id,phone,dir,text,at,status,files,template,reply_to) VALUES(?,?,?,?,?,?,?,?,?)",
          (mid, phone, direction, text, at, status, json.dumps(files or []), template, reply_to or ""), commit=True)


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def out_text(cid, phone, text, reply_to=""):
    if meta.on() and (meta.owns_messages() or cid.startswith("wa:") or not cfg()["zernio_api_key"]):
        keep(meta.send_text(phone, text, reply_to), phone, "out", text, utc(), "sent", reply_to=reply_to)
    else:
        api("POST", "/inbox/conversations/%s/messages" % cid, {"accountId": cfg()["wa_account"], "message": text})


def out_template(phone, name, lang, params, shown="", comp=None, files=None):
    """Returns the chat id. `comp` is Meta's full form (photo, video, named blanks); `params` is the simple one."""
    if meta.on():
        mid = meta.send_template(phone, name, lang, params, comp)
        keep(mid, phone, "out", shown or "Template: " + name, utc(), "sent", files=files, template=name)
        return chat_id(phone) or "wa:" + phone
    r = api("POST", "/inbox/conversations", {"accountId": cfg()["wa_account"], "participantId": phone, "templateName": name,
                                              "templateLanguage": lang, "templateParams": params})
    data = r.get("data") or {}
    return data.get("conversationId") or data.get("id") or ""


TPL = {"at": 0, "list": []}


BLANK = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def read_template(t):
    """One approved template, with every blank it needs. `no` says why it can't be sent from here."""
    out = {"name": t["name"], "lang": t.get("language") or "en", "kind": t.get("category") or "", "body": "", "footer": "", "buttons": [],
           "header": None, "fields": [], "no": ""}
    out["id"] = out["name"] + "|" + out["lang"]

    def blanks(part, text, examples):
        seen = []
        for x in BLANK.findall(text or ""):
            if x not in seen:
                seen.append(x)
                ex = examples.get(x) or (examples.get(str(len(seen))) if x.isdigit() else "") or ""
                out["fields"].append({"part": part, "key": x, "example": str(ex)[:60]})

    for x in t.get("components") or []:
        ex = x.get("example") or {}
        if x.get("type") == "HEADER":
            f = x.get("format") or "TEXT"
            out["header"] = {"format": f, "text": x.get("text") or "", "url": (ex.get("header_handle") or [""])[0]}
            if f == "TEXT":
                blanks("header", x.get("text"), dict({str(n + 1): v for n, v in enumerate(ex.get("header_text") or [])},
                                                     **{p["param_name"]: p.get("example") for p in ex.get("header_text_named_params") or []}))
            elif f not in ("IMAGE", "VIDEO", "DOCUMENT"):
                out["no"] = "has a %s at the top" % f.lower()
        elif x.get("type") == "BODY":
            out["body"] = x.get("text") or ""
            blanks("body", out["body"], dict({str(n + 1): v for n, v in enumerate((ex.get("body_text") or [[]])[0])},
                                             **{p["param_name"]: p.get("example") for p in ex.get("body_text_named_params") or []}))
        elif x.get("type") == "FOOTER":
            out["footer"] = x.get("text") or ""
        elif x.get("type") == "BUTTONS":
            for n, b in enumerate(x.get("buttons") or []):
                out["buttons"].append(b.get("text") or b.get("type") or "")
                if b.get("type") == "URL" and "{{" in (b.get("url") or ""):
                    out["fields"].append({"part": "button", "key": str(n), "example": "end of the link"})
                elif b.get("type") not in ("URL", "QUICK_REPLY", "PHONE_NUMBER", "VOICE_CALL"):
                    out["no"] = "has a special button"
        else:
            out["no"] = "is a %s" % str(x.get("type") or "special type").lower().replace("_", " ")
    if out["kind"] not in ("MARKETING", "UTILITY"):
        out["no"] = "is for login codes"
    return out


def templates():
    """Every approved template."""
    if time.time() - TPL["at"] > 60:
        raw = meta.templates() if meta.on() else api("GET", "/whatsapp/templates",
                                                     params={"accountId": cfg()["wa_account"]}).get("templates") or []
        out = [read_template(t) for t in raw if t.get("status") == "APPROVED"]
        for t in out:
            if not meta.on() and ((t["header"] or {}).get("format", "TEXT") != "TEXT"
                                  or any(f["part"] != "body" or not f["key"].isdigit() for f in t["fields"])):
                t["no"] = "needs the direct Meta connection"
        TPL.update(at=time.time(), list=out)
    return TPL["list"]


def fill(t, values):
    """(what they will read, Meta's form of it, attached files)"""
    got = {(f["part"], f["key"]): v for f, v in zip(t["fields"], values)}
    put = lambda part, text: BLANK.sub(lambda m: got.get((part, m.group(1)), ""), text or "")
    comp, files, h = [], [], t["header"]

    def params(part):
        return [dict({"type": "text", "text": got[(part, f["key"])]}, **({} if f["key"].isdigit() else {"parameter_name": f["key"]}))
                for f in sorted((f for f in t["fields"] if f["part"] == part), key=lambda f: int(f["key"]) if f["key"].isdigit() else 0)]

    if h and h["format"] != "TEXT":
        kind = h["format"].lower()
        mid = meta.template_file(t["id"], h["url"], kind)
        comp.append({"type": "header", "parameters": [{"type": kind, kind: {"id": mid}}]})
        files.append({"type": kind, "id": mid})
    elif h and params("header"):
        comp.append({"type": "header", "parameters": params("header")})
    if params("body"):
        comp.append({"type": "body", "parameters": params("body")})
    for f in t["fields"]:
        if f["part"] == "button":
            comp.append({"type": "button", "sub_type": "url", "index": f["key"],
                         "parameters": [{"type": "text", "text": got[("button", f["key"])]}]})
    top = put("header", h["text"]) + "\n\n" if h and h["format"] == "TEXT" and h["text"] else ""
    return top + put("body", t["body"]), comp, files


def start_chat(phone="", lead_id=None, name="", params=(), text=""):
    """New message from the CRM: normal text when they wrote in the last 24 hours, otherwise an approved template."""
    lead = crm.q("SELECT * FROM leads WHERE id=?", (lead_id,), one=True) if lead_id else None
    phone = phone_of(lead) if lead else re.sub(r"\D", "", phone or "").lstrip("0")
    if not 8 <= len(phone) <= 15:
        raise ValueError("That isn't a full WhatsApp number. Include the country code, for example +44 7700 900123.")
    lead = lead or (None if is_owner(phone) else lead_for_phone(phone))
    if lead and lead["do_not_contact"]:
        raise ValueError("They asked not to be contacted.")
    cid = chat_id(phone)
    row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True) if cid else None
    if row and window_open(row["last_in_at"]) and text.strip():
        reply_chat(cid, text)
        return cid
    t = next((x for x in templates() if name in (x["id"], x["name"])), None)
    if not t:
        raise ValueError("They haven't written in the last 24 hours, so pick one of your approved templates.")
    if t["kind"] == "MARKETING" and is_us(phone):
        raise ValueError("Meta doesn't deliver WhatsApp marketing messages to US numbers. Use email, LinkedIn or a call.")
    if t["no"]:
        raise ValueError("This template can't be sent from here: it %s." % t["no"])
    params = [re.sub(r"\s+", " ", str(p)).strip() for p in params or []][:len(t["fields"])]  # Meta refuses line breaks inside a blank
    if len(params) < len(t["fields"]) or not all(params):
        raise ValueError("Fill in every blank in the template.")
    shown, comp, files = fill(t, params)
    cid = out_template(phone, t["name"], t["lang"], params, shown, comp, files)
    at = utc()
    crm.q("INSERT OR IGNORE INTO wa_chats(conversation_id,phone,last_seen) VALUES(?,?,?)", (cid, phone, at), commit=True)
    crm.q("UPDATE wa_chats SET lead_id=COALESCE(?,lead_id), last_at=?, last_dir='out', last_text=?, delivery='sent', delivery_why='' "
          "WHERE conversation_id=?", (lead["id"] if lead else None, at, shown[:200], cid), commit=True)
    convo.record_out("whatsapp", lead["id"] if lead else None, shown, who=phone, sender="owner", source="wa-template",
                     url="https://wa.me/" + phone)
    if lead:
        crm.log(lead["id"], "whatsapp", "WhatsApp sent", "Template %s to +%s" % (t["name"], phone))
        crm.mark_contacted(lead["id"])
    return cid


# first choice: the question-first ("warm_…") messages; the old ones are only used until Meta approves the new ones
BY_INDUSTRY = {"Interior Design": ("warm_opener_interior_v2", "warm_opener_interior", "intro_interior_design"),
               "Outdoor Living": ("warm_opener_outdoor_v2", "warm_opener_outdoor", "intro_outdoor_living"),
               "Airbnb / Short-term Rental": ("warm_opener_rental_v2", "warm_opener_rental", "intro_short_term_rental"),
               "Real Estate": ("warm_opener_realestate_v2", "warm_opener_realestate", "intro_real_estate"),
               "HVAC & Roofing": ("warm_opener_hvac_roofing_v2", "warm_opener_hvac_roofing", "intro_hvac_roofing"),
               "Roofing": ("warm_opener_hvac_roofing_v2", "warm_opener_hvac_roofing", "intro_hvac_roofing")}
GENERAL = ("warm_permission_opener_v2", "warm_permission_opener")


def industry_template(lead):
    """The approved first message written for this lead's industry, or None to use the general one."""
    if not meta.on():
        return None
    ok = {t["name"]: t for t in templates() if not t["no"] and t["kind"] == "MARKETING" and {f["key"] for f in t["fields"]} <= {"first_name", "company"}}
    for name in BY_INDUSTRY.get(lead.get("category") or "", ()) + GENERAL:
        if name in ok:
            return ok[name]
    return None


def send_template(lead, choose=""):
    c = cfg()
    phone = lead.get("wa") or phone_of(lead)
    if not phone:
        raise ValueError("no WhatsApp-able number")
    if is_us(phone):
        raise ValueError("Meta doesn't deliver WhatsApp marketing messages to US numbers. Use email, LinkedIn or a call.")
    name = re.sub(r"\(.*?\)", "", lead.get("name") or "").strip()
    first = name.split()[0] if name and not re.search(r"\b(llc|inc|ltd|group|design|realty|homes)\b", name, re.I) else "there"
    params = [first, crm.niche_of(lead.get("category")), crm.clean_company(lead.get("company")) or "your business"]
    t, used = (next((x for x in templates() if x["name"] == choose and not x["no"]), None) if choose else industry_template(lead)), c["wa_template"]
    if t:
        used = t["name"]
        text, comp, files = fill(t, [{"first_name": params[0], "company": params[2]}[f["key"]] for f in t["fields"]])
        cid = out_template(phone, used, t["lang"], [], text, comp, files)
    else:
        cid = out_template(phone, used, c["wa_lang"], params)
        text = "[WhatsApp template %s] Hi %s, this is [[OWNER]]. I help %s get qualified leads... (%s)" % (used, params[0], params[1], params[2])
    if cid:
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        crm.q("INSERT OR IGNORE INTO wa_chats(conversation_id,phone) VALUES(?,?)", (cid, phone), commit=True)
        crm.q("UPDATE wa_chats SET lead_id=?, phone=?, last_seen=?, updated_at=?, last_at=?, last_dir='out', last_text=?, "
              "delivery='sent', delivery_why='' WHERE conversation_id=?",
              (lead["id"], phone, at, crm.now(), at, (text if t else "Template: " + used)[:200], cid), commit=True)
    crm.after_sending(lambda: crm.log(lead["id"], "whatsapp", "WhatsApp sent", "Template %s to +%s" % (used, phone)),
                      lambda: crm.mark_contacted(lead["id"]),
                      lambda: convo.record_out("whatsapp", lead["id"], text, who=phone, source="wa-template", url="https://wa.me/" + phone))
    return cid


def open_chat(cid):
    row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
    if not row:
        raise ValueError("That chat wasn't found. Refresh the page.")
    if not window_open(row["last_in_at"]):
        raise ValueError("More than 24 hours since their last message. WhatsApp doesn't allow a normal message now.")
    return row


def mine(row, msg_id):
    m = crm.q("SELECT * FROM wa_msgs WHERE id=? AND phone=?", (msg_id, row["phone"]), one=True)
    if not m:
        raise ValueError("That message wasn't found.")
    return m


def reply_chat(cid, text, sender="owner", reply_to=""):
    """Free-form message in one exact chat, lead or not (optionally as a reply to one of the messages)."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a message first.")
    row = open_chat(cid)
    if reply_to:
        mine(row, reply_to)
    out_text(cid, row["phone"], text, reply_to)
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    crm.q("UPDATE wa_chats SET last_text=?, last_dir='out', last_at=?, unread=0, delivery='sent', delivery_why='' "
          "WHERE conversation_id=?", (text[:200], at, cid), commit=True)
    convo.record_out("whatsapp", row["lead_id"], text, who=row["phone"], sender=sender, source="wa-reply")
    if row["lead_id"]:
        crm.log(row["lead_id"], "whatsapp", "WhatsApp reply sent" + (" (by you)" if sender == "owner" else ""), text[:300])


# ---- chat extras: files, reactions, corrections, blue ticks
KINDS = {"image/jpeg": "image", "image/png": "image", "video/mp4": "video", "video/3gpp": "video",
         "audio/aac": "audio", "audio/amr": "audio", "audio/mpeg": "audio", "audio/mp4": "audio", "audio/ogg": "audio",
         "application/pdf": "document", "text/plain": "document", "text/csv": "document",
         "application/msword": "document", "application/vnd.ms-excel": "document", "application/vnd.ms-powerpoint": "document",
         "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "document",
         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "document",
         "application/vnd.openxmlformats-officedocument.presentationml.presentation": "document"}
LIMIT = {"image": 5, "video": 16, "audio": 16, "document": 25}     # MB (WhatsApp's own limits; documents capped for this server)


def prepare_file(data, mime, name):
    """(kind, bytes, mime, name) WhatsApp accepts. Other photos become JPEG; anything else unknown goes as a document."""
    mime = (mime or "").split(";")[0].lower()
    if mime.startswith("image/") and mime not in KINDS:
        try:
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(data)).convert("RGB")
            out = io.BytesIO()
            im.save(out, "JPEG", quality=88)
            data, mime, name = out.getvalue(), "image/jpeg", re.sub(r"\.\w+$", "", name or "photo") + ".jpg"
        except Exception:
            mime = "application/octet-stream"
    kind = KINDS.get(mime) or "document"
    if kind == "image" and len(data) > 5 * 1024 * 1024:
        kind = "document"            # big photos still arrive, as a file in full quality
    if mime not in KINDS:
        mime = "application/pdf" if (name or "").lower().endswith(".pdf") else mime or "application/octet-stream"
    if len(data) > LIMIT[kind] * 1024 * 1024:
        raise ValueError("That file is too big for WhatsApp (%s MB at most for %s)." % (LIMIT[kind], {"image": "a photo", "video": "a video", "audio": "an audio file", "document": "a document here"}[kind]))
    return kind, data, mime, name or "file"


def send_file(cid, data, mime, name="", caption="", reply_to="", sender="owner"):
    if not meta.on():
        raise ValueError("Files need the direct Meta connection (Messages → Meta connection).")
    row = open_chat(cid)
    if reply_to:
        mine(row, reply_to)
    if not data:
        raise ValueError("The file is empty.")
    kind, data, mime, name = prepare_file(data, mime, name)
    media_id = meta.upload(data, mime, name)
    mid = meta.send_file(row["phone"], kind, media_id, caption, name, reply_to)
    shown = caption or (name if kind == "document" else "")
    keep(mid, row["phone"], "out", shown, utc(), "sent", files=[{"type": kind, "id": media_id, "name": name}], reply_to=reply_to)
    label = "📎 " + (name if kind == "document" else kind) + (": " + caption if caption else "")
    crm.q("UPDATE wa_chats SET last_text=?, last_dir='out', last_at=?, unread=0, delivery='sent', delivery_why='' WHERE conversation_id=?",
          (label[:200], utc(), cid), commit=True)
    convo.record_out("whatsapp", row["lead_id"], label, who=row["phone"], sender=sender, source="wa-reply")
    if row["lead_id"]:
        crm.log(row["lead_id"], "whatsapp", "WhatsApp file sent", label[:300])
    return mid


def react(cid, msg_id, emoji):
    if not meta.on():
        raise ValueError("Reactions need the direct Meta connection.")
    row = open_chat(cid)
    mine(row, msg_id)
    if emoji and len(emoji) > 8:
        raise ValueError("Pick one emoji.")
    meta.send_reaction(row["phone"], msg_id, emoji or "")
    crm.q("UPDATE wa_msgs SET my_react=? WHERE id=?", (emoji or "", msg_id), commit=True)


def correct(cid, msg_id, text):
    """WhatsApp doesn't let a business edit a sent message, so the fix goes as a reply to it, marked as a correction."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Write the corrected message first.")
    row = open_chat(cid)
    m = mine(row, msg_id)
    if m["dir"] != "out":
        raise ValueError("You can only correct your own messages.")
    reply_chat(cid, "✏️ Correction: " + text, reply_to=msg_id)
    crm.q("UPDATE wa_msgs SET fixed=? WHERE id=?", (text, msg_id), commit=True)


def their_reaction(phone, r, at):
    """They reacted to a message. Returns True when it is shown on that message (no new bubble)."""
    target = crm.q("SELECT id, dir FROM wa_msgs WHERE id=? AND phone=?", (r.get("message_id") or "", phone), one=True)
    if not target:
        return False
    emoji = r.get("emoji") or ""
    crm.q("UPDATE wa_msgs SET reacted=? WHERE id=?", (emoji, target["id"]), commit=True)
    if emoji:
        crm.q("UPDATE wa_chats SET last_text=?, last_dir='in', last_at=MAX(COALESCE(last_at,''),?), unread=COALESCE(unread,0)+1 "
              "WHERE phone=?", ("Reacted %s to a message" % emoji, at, phone), commit=True)
        row = crm.q("SELECT lead_id FROM wa_chats WHERE phone=? AND lead_id IS NOT NULL", (phone,), one=True)
        if row:
            crm.log(row["lead_id"], "whatsapp", "WhatsApp reaction", "Reacted %s" % emoji)
    return True


def seen(cid, typing=False):
    """Blue ticks for their newest message (and "typing…" while you write)."""
    row = crm.q("SELECT phone FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
    last = row and crm.q("SELECT id, at FROM wa_msgs WHERE phone=? AND dir='in' ORDER BY at DESC, rowid DESC LIMIT 1", (row["phone"],), one=True)
    if not last or not meta.on() or not str(last["id"]).startswith("wamid."):
        return False
    if typing and not window_open(last["at"]):
        return False
    try:
        meta.mark_read(last["id"], typing)
        return True
    except Exception:
        return False


def window_open(last_in_at):
    """WhatsApp allows normal messages for 24 hours after their last message."""
    return bool(last_in_at) and last_in_at[:19] > (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")


def reply(lead_id, text, sender="autopilot"):
    """Free-form message in an existing chat (WhatsApp allows it within 24h of their last message)."""
    row = crm.q("SELECT * FROM wa_chats WHERE lead_id=? ORDER BY updated_at DESC LIMIT 1", (lead_id,), one=True)
    if not row:
        raise ValueError("No WhatsApp chat with this lead yet.")
    out_text(row["conversation_id"], row["phone"], text)
    convo.record_out("whatsapp", lead_id, text, who=row["phone"], sender=sender, source="wa-reply")
    crm.log(lead_id, "whatsapp", "WhatsApp reply sent" + (" (by you)" if sender == "owner" else ""), text[:300])


def reply_phone(phone, text, sender="autopilot"):
    phone = re.sub(r"\D", "", phone)
    row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
    if not row:
        raise ValueError("No WhatsApp chat with +%s." % phone)
    if row["lead_id"]:
        return reply(row["lead_id"], text, sender)
    out_text(row["conversation_id"], row["phone"], text)
    convo.record_out("whatsapp", None, text, who=phone, sender=sender, source="wa-reply")


def inbox():
    """Active WhatsApp chats whose last message is theirs and still inside WhatsApp's 24-hour reply window."""
    c = convo.db()
    cutoff = (datetime.now() - timedelta(hours=23)).strftime("%Y-%m-%d %H:%M")
    out = []
    for t in c.execute("SELECT * FROM threads WHERE platform='whatsapp' AND status='active' AND last_in<>'' "
                       "AND last_in>=? AND (last_out='' OR last_in>last_out OR (last_in=last_out AND "
                       "(SELECT direction FROM messages WHERE thread_key=threads.key ORDER BY id DESC LIMIT 1)='in'))",
                       (cutoff,)).fetchall():
        d = convo.show(c, t, 20)
        if d["status"] == "active":
            row = crm.q("SELECT phone FROM wa_chats WHERE lead_id=? OR phone=? LIMIT 1",
                        (t["lead_id"], convo.handle_of(t["who"])), one=True)
            d["phone"] = row["phone"] if row else convo.handle_of(t["who"])
            out.append(d)
    c.commit()
    c.close()
    return out


def daily_run(report=print):
    c = cfg()
    if c["wa_on"] != "1":
        return 0
    room = min(3, max(0, int(c["wa_daily"]) - sent_today()))  # a few at a time, so replies are still read every 5 min
    n = 0
    for lead in candidates(room):
        try:
            send_template(lead)
            n += 1
            report("WhatsApp sent to %s (+%s)" % (lead["company"] or lead["name"], lead["wa"]))
        except Exception as e:
            if crm.not_sent(e):      # no connection: they stay on the list
                _status("no connection to WhatsApp, trying again in 5 minutes")
                break
            crm.log(lead["id"], "whatsapp", "WhatsApp failed", str(e)[:300])
            report("failed %s: %s" % (lead["id"], e))
            err = str(e).lower()
            if any(k in err for k in ("401", "403", "template", "display name", "131037", "paused", "restricted",
                                      "quality", "limit", "payment", "billing")):
                crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_status',?)",
                      ("%s: stopped today's sends: %s" % (crm.now(), str(e)[:220]),), commit=True)
                crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_stop_day',?)", (crm.today(),), commit=True)
                break  # an account-level problem: every send would fail the same way, so stop for today
        time.sleep(45)
    return n


# ------------------------------------------------------------------ reply watcher
def _ts(s):
    return (s or "")[:19]


def poll(report=lambda *a: None):
    with LOCK:  # the page's "check now" and the background watcher never read the same message twice
        return _poll(report)


def owners():
    return re.sub(r"[^\d,]", "", cfg()["wa_owner"]).split(",")


def is_owner(phone):
    return phone in owners()


def seen_message(mid):
    return bool(mid) and bool(crm.q("SELECT 1 FROM messages WHERE source=? LIMIT 1", ("wa:" + mid,), one=True))


def why(m):
    e = m.get("deliveryError") or {}
    code = str(e.get("code") or "")
    return REASONS.get(code) or (e.get("title") or e.get("message") or "WhatsApp couldn't deliver it.")[:200]


def note_delivery(row, msgs):
    """Save what happened to our newest message; a failed template stops counting as sent."""
    out = [m for m in msgs if m.get("direction") != "incoming"]
    if not out:
        return
    m = max(out, key=lambda x: x.get("createdAt") or "")
    st = (m.get("deliveryStatus") or "sent").lower()
    crm.q("UPDATE wa_chats SET delivery=?, delivery_why=? WHERE conversation_id=?",
          (st, why(m) if st == "failed" else "", row["conversation_id"]), commit=True)
    template = [x for x in out if (x.get("metadata") or {}).get("templateName")]
    if row["lead_id"] and template and all((x.get("deliveryStatus") or "") == "failed" for x in template):
        crm.q("UPDATE activity SET action='WhatsApp not delivered', detail=detail || ' — ' || ? WHERE lead_id=? AND "
              "action='WhatsApp sent' AND detail LIKE ?", (why(template[0]), row["lead_id"], "%+" + row["phone"]), commit=True)


def save_head(cid, msgs, name=""):
    """What the chat list shows: last message, when they last wrote."""
    if not msgs:
        return
    m = max(msgs, key=lambda x: x.get("createdAt") or "")
    inn = [x.get("createdAt") or "" for x in msgs if x.get("direction") == "incoming"]
    crm.q("UPDATE wa_chats SET last_text=?, last_dir=?, last_at=?, last_in_at=MAX(COALESCE(last_in_at,''),?), "
          "name=CASE WHEN ?<>'' THEN ? ELSE name END WHERE conversation_id=?",
          (text_of(m)[:200], "in" if m.get("direction") == "incoming" else "out", _ts(m.get("createdAt")),
           _ts(max(inn)) if inn else "", name, name, cid), commit=True)


def text_of(m):
    return m.get("message") or ("[%s]" % ", ".join(a.get("type", "file") for a in m.get("attachments") or [])
                                if m.get("attachments") else "[message]")


def messages_of(cid, n=30):
    """From Zernio, saving our own copy on the way."""
    row = crm.q("SELECT phone FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
    r = api("GET", "/inbox/conversations/%s/messages" % cid,
            params={"accountId": cfg()["wa_account"], "sortOrder": "desc", "limit": n})
    out = sorted(r.get("messages") or [], key=lambda m: m.get("createdAt") or "")
    for m in out if row else []:
        st = (m.get("deliveryStatus") or "") if m.get("direction") != "incoming" else ""
        bad = why(m) if st == "failed" else ""
        files = [{"type": a.get("type") or "file", "url": a.get("url") if str(a.get("url") or "").startswith("https://") else ""}
                 for a in m.get("attachments") or []]
        keep(m.get("id") or "", row["phone"], "in" if m.get("direction") == "incoming" else "out", m.get("message") or "",
             _ts(m.get("createdAt")), st, files, (m.get("metadata") or {}).get("templateName") or "")
        crm.q("UPDATE wa_msgs SET status=?, why=? WHERE id=? AND status<>?", (st, bad, m.get("id"), st), commit=True)
    return out


def take_in(cid, lid, phone, name, mid, text, at):
    """Everything that happens when somebody writes to you, whichever way it arrived."""
    convo.record_in("whatsapp", lid, text, who=phone,
                    source="wa:" + mid, url="https://wa.me/" + phone)
    crm.q("UPDATE wa_chats SET unread=unread+1 WHERE conversation_id=?", (cid,), commit=True)
    who_is = crm.q("SELECT company, name FROM leads WHERE id=?", (lid,), one=True) if lid else None
    if at > (datetime.now(timezone.utc) - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S"):
        push.notify("🟢 " + ((who_is and (who_is["company"] or who_is["name"])) or name or "+" + phone), text,
                    "#whatsapp=" + cid, cid)
    if is_owner(phone):
        cdb = convo.db()
        cdb.execute("UPDATE threads SET status='owner' WHERE key=?",
                    (convo.thread(cdb, "whatsapp", phone, None)["key"],))
        cdb.commit()
        cdb.close()
    if lid:
        crm.log(lid, "whatsapp", "WhatsApp reply received", text[:300])
        st = crm.q("SELECT status FROM leads WHERE id=?", (lid,), one=True)
        import funnel
        if st and st["status"] in ("New", "Contacted") and funnel.classify(text) != "auto":
            crm.set_status(lid, "Replied")
    if STOP_RE.search(text):
        cdb = convo.db()
        t = convo.thread(cdb, "whatsapp", phone, lid)
        cdb.execute("UPDATE threads SET status='closed', note='Asked to stop on WhatsApp' WHERE key=?",
                    (t["key"],))
        cdb.commit()
        cdb.close()
        if lid:
            crm.q("UPDATE leads SET do_not_contact=1 WHERE id=?", (lid,), commit=True)
            crm.log(lid, "whatsapp", "Opted out", "Said: %s" % text[:120])


def incoming(phone, name, mid, text, at, files=None, reply_to=""):
    """A new message straight from Meta."""
    with LOCK:
        shown = text or "[%s]" % ", ".join(f["type"] for f in files or []) or "[message]"
        if crm.q("SELECT 1 FROM wa_msgs WHERE id=?", (mid,), one=True):
            return
        half = seen_message(mid)     # a first try stopped half-way: finish it, without counting it twice
        cid = chat_id(phone)
        if not cid:
            cid = "wa:" + phone
            lead = None if is_owner(phone) or not phone.isdigit() else lead_for_phone(phone)
            ref = re.search(r"\(ref (\d{1,7})\)", text or "")
            if not lead and ref:
                lead = crm.q("SELECT * FROM leads WHERE id=?", (int(ref.group(1)),), one=True)
                if lead:
                    crm.q("UPDATE leads SET whatsapp=? WHERE id=? AND COALESCE(whatsapp,'')=''", ("+" + phone, lead["id"]), commit=True)
                    crm.log(lead["id"], "whatsapp", "Started a WhatsApp chat", "From the link in your email (+%s)" % phone)
            crm.q("INSERT OR IGNORE INTO wa_chats(conversation_id,lead_id,phone,last_seen) VALUES(?,?,?,?)",
                  (cid, lead["id"] if lead else None, phone, at), commit=True)
        row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
        crm.q("UPDATE wa_chats SET last_text=?, last_dir='in', last_at=MAX(COALESCE(last_at,''),?), last_in_at=MAX(COALESCE(last_in_at,''),?), "
              "last_seen=MAX(COALESCE(last_seen,''),?), name=CASE WHEN ?<>'' THEN ? ELSE name END WHERE conversation_id=?",
              (shown[:200], at, at, at, name, name, cid), commit=True)
        if not half:
            take_in(cid, row["lead_id"], phone, name, mid, shown, at)
        keep(mid, phone, "in", text, at, files=files, reply_to=reply_to)


RANK = {"": 0, "sent": 1, "delivered": 2, "read": 3, "played": 3, "failed": 4}


def status_update(mid, st, err):
    """Delivered / read / failed, reported by Meta for a message we sent."""
    m = crm.q("SELECT * FROM wa_msgs WHERE id=?", (mid,), one=True)
    if not m:  # the report can beat our own save by a moment
        time.sleep(1.5)
        m = crm.q("SELECT * FROM wa_msgs WHERE id=?", (mid,), one=True)
    if not m or RANK.get(st, 0) <= RANK.get(m["status"], 0):
        return
    st = "read" if st == "played" else st
    reason = why({"deliveryError": err}) if st == "failed" else ""
    crm.q("UPDATE wa_msgs SET status=?, why=? WHERE id=?", (st, reason, mid), commit=True)
    newest = crm.q("SELECT id FROM wa_msgs WHERE phone=? AND dir='out' ORDER BY at DESC, rowid DESC LIMIT 1", (m["phone"],), one=True)
    if newest and newest["id"] == mid:
        crm.q("UPDATE wa_chats SET delivery=?, delivery_why=? WHERE phone=?", (st, reason, m["phone"]), commit=True)
    if st == "failed" and m["template"]:
        row = crm.q("SELECT lead_id FROM wa_chats WHERE phone=? AND lead_id IS NOT NULL", (m["phone"],), one=True)
        if row:
            crm.q("UPDATE activity SET action='WhatsApp not delivered', detail=detail || ' — ' || ? WHERE lead_id=? AND "
                  "action='WhatsApp sent' AND detail LIKE ?", (reason, row["lead_id"], "%+" + m["phone"] + "%"), commit=True)


def _poll(report):
    c = cfg()
    if not c["zernio_api_key"]:
        return 0  # (kept on next to Meta: a reply that Meta routes to Zernio is still seen; repeats are skipped by message id)
    state = crm.settings().get("wa_poll_since") or (datetime.now(timezone.utc) - timedelta(days=2)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    started = (datetime.now(timezone.utc) - timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ")  # small overlap: nothing slips between two checks
    r = api("GET", "/inbox/conversations", params={"accountId": c["wa_account"], "platform": "whatsapp",
                                                   "updatedSince": state, "limit": 100})
    new = 0
    for conv in r.get("data") or []:
        cid, phone = conv.get("id"), re.sub(r"\D", "", conv.get("participantId") or "")
        owner = is_owner(phone)  # your own number: shown and notified, but never answered automatically
        row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
        if not row and crm.q("SELECT 1 FROM wa_chats WHERE conversation_id=?", ("wa:" + phone,), one=True):
            crm.q("UPDATE wa_chats SET conversation_id=? WHERE conversation_id=?", (cid, "wa:" + phone), commit=True)  # same chat
            row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
        if not row:
            lead = None if owner else lead_for_phone(phone)
            crm.q("INSERT OR IGNORE INTO wa_chats(conversation_id,lead_id,phone,last_seen,updated_at) VALUES(?,?,?,?,?)",
                  (cid, lead["id"] if lead else None, phone, _ts(state), crm.now()), commit=True)
            row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
        changed = _ts(conv.get("lastMessageAt") or conv.get("updatedAt") or "")
        if changed and changed == row["updated_at"]:
            continue  # nothing new in this chat
        time.sleep(1.1)  # stay under Zernio's 60 calls a minute
        msgs = messages_of(cid)
        name = conv.get("participantName") or ""
        save_head(cid, msgs, "" if name == phone else name)
        note_delivery(row, msgs)
        last = row["last_seen"] or ""
        for m in msgs:
            at = _ts(m.get("createdAt"))
            if at < (row["last_seen"] or "") or seen_message(m.get("id")):
                continue
            text = text_of(m)
            lid, who = row["lead_id"], phone
            if m.get("direction") == "incoming":
                take_in(cid, lid, phone, name, m.get("id") or "", text, at)
                new += 1
                report("reply from +%s: %s" % (phone, text[:80]))
            elif (m.get("sentVia") or (m.get("metadata") or {}).get("sentVia")) == "human" and not meta.on():
                # you wrote to them yourself (Zernio app / WhatsApp): the autopilot leaves this chat to you
                convo.record_out("whatsapp", lid, text, who=who, sender="owner", source="wa:" + (m.get("id") or ""))
                if lid:
                    crm.log(lid, "whatsapp", "WhatsApp reply sent (by you)", text[:300])
            last = max(last, at)
        crm.q("UPDATE wa_chats SET last_seen=?, updated_at=? WHERE conversation_id=?", (last, changed or crm.now(), cid),
              commit=True)
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_poll_since',?)", (started,), commit=True)
    return new


def sync_all():
    """Once: read every existing chat so the inbox, delivery results and names are complete. Notifies nobody."""
    c, cur, n = cfg(), None, 0
    for _ in range(20):
        r = api("GET", "/inbox/conversations", params={"accountId": c["wa_account"], "platform": "whatsapp", "limit": 100,
                                                       "cursor": cur})
        for conv in r.get("data") or []:
            cid, phone = conv.get("id"), re.sub(r"\D", "", conv.get("participantId") or "")
            row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
            time.sleep(1.5)
            msgs = messages_of(cid)
            if not row:
                lead = None if is_owner(phone) else lead_for_phone(phone)
                crm.q("INSERT OR IGNORE INTO wa_chats(conversation_id,lead_id,phone,last_seen,updated_at) VALUES(?,?,?,?,?)",
                      (cid, lead["id"] if lead else None, phone, _ts(max([m.get("createdAt") or "" for m in msgs] or [""])),
                       _ts(conv.get("updatedAt"))), commit=True)
                row = crm.q("SELECT * FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
            name = conv.get("participantName") or ""
            save_head(cid, msgs, "" if name == phone else name)
            note_delivery(row, msgs)
            n += 1
        cur = (r.get("pagination") or {}).get("nextCursor")
        if not cur or not (r.get("pagination") or {}).get("hasMore"):
            break
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_synced',?)", (crm.now(),), commit=True)
    return n


def check_delivery():
    """Meta reports a failure seconds after the send: look again at recent messages still marked 'sent'."""
    if meta.on():
        return  # Meta reports delivery by itself
    since = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
    for row in crm.q("SELECT * FROM wa_chats WHERE delivery='sent' AND last_at>? ORDER BY last_at DESC LIMIT 8", (since,)):
        time.sleep(1.5)
        note_delivery(row, messages_of(row["conversation_id"], 10))


# ------------------------------------------------------------------ calls
def call_config():
    return api("GET", "/whatsapp/calling", params={"accountId": cfg()["wa_account"]})


def calls_status():
    calls = crm.q("SELECT * FROM wa_calls ORDER BY started_at DESC LIMIT 30")
    if meta.on():
        return {"direct": True, "on": meta.cfg()["meta_calls"] == "1", "link": "https://wa.me/call/" + __import__("brand").wa_number(), "number": "+" + __import__("brand").wa_number(),
                "forward": "", "outbound": True, "balance_cents": None, "calls": calls}
    c = call_config()
    try:
        bal = api("GET", "/balance").get("spendableCents")
    except Exception:
        bal = None
    return {"on": bool(c.get("callingEnabled")), "link": c.get("callDeepLink") or "", "number": c.get("phoneNumber") or "",
            "forward": (c.get("forwardTo") or "").replace("tel:", ""), "outbound": not c.get("outboundDisabled"),
            "balance_cents": bal, "calls": calls, "direct": False}


def calls_set(on, forward=""):
    if meta.on():
        return meta.set_calls(on)
    c = call_config()
    path = "/phone-numbers/%s/whatsapp/calling" % c["phoneNumberDocId"]
    acc = cfg()["wa_account"]
    if not on:
        api("DELETE", path, params={"accountId": acc})
    else:
        n = re.sub(r"[^\d]", "", forward or c.get("forwardTo") or "")
        if not 10 <= len(n) <= 15:
            raise ValueError("Enter the phone number that should ring, with its country code.")
        body = {"accountId": acc, "forwardTo": "tel:+" + n, "recordingEnabled": False, "maxCallDurationSeconds": 3600}
        api("PATCH" if c.get("callingEnabled") else "POST", path, body)
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_calls_on',?)", ("1" if on else "0",), commit=True)


def poll_calls():
    """Call history and missed-call notifications."""
    for x in api("GET", "/whatsapp/calls", params={"accountId": cfg()["wa_account"], "limit": 20}).get("calls") or []:
        cid, inbound = x.get("_id") or x.get("id"), x.get("direction") == "inbound"
        if not cid:
            continue
        phone = re.sub(r"\D", "", (x.get("from") if inbound else x.get("to")) or "")
        old = crm.q("SELECT * FROM wa_calls WHERE id=?", (cid,), one=True)
        secs, done = int(x.get("durationSeconds") or 0), x.get("status") in ("ended", "failed", "missed")
        crm.q("INSERT OR REPLACE INTO wa_calls(id,direction,phone,status,started_at,seconds,reason,cost) VALUES(?,?,?,?,?,?,?,?)",
              (cid, x.get("direction") or "", phone, x.get("status") or "", _ts(x.get("startedAt")), secs,
               x.get("endReason") or "", float((x.get("billing") or {}).get("totalCostUSD") or 0)), commit=True)
        if done and not (old and old["status"] in ("ended", "failed", "missed")):
            lead = lead_for_phone(phone)
            who = (lead and (lead["company"] or lead["name"])) or "+" + phone
            if lead:
                crm.log(lead["id"], "whatsapp", "WhatsApp call", "%s, %d seconds" % ("They called" if inbound else "You called", secs))
            if inbound and not secs:
                push.notify("📞 Missed WhatsApp call", who, "#whatsapp", "call:" + cid)


def chats():
    """The WhatsApp inbox list, newest first."""
    rows = crm.q("SELECT w.*, l.company, l.name lead_name, l.status lead_status, l.do_not_contact dnc FROM wa_chats w "
                 "LEFT JOIN leads l ON l.id=w.lead_id WHERE w.last_at<>'' ORDER BY w.last_at DESC LIMIT 400")
    return [{"id": r["conversation_id"], "lead_id": r["lead_id"], "phone": r["phone"],
             "who": r["company"] or r["lead_name"] or r["name"] or "+" + r["phone"], "stage": r["lead_status"] or "",
             "text": r["last_text"], "dir": r["last_dir"], "at": r["last_at"], "unread": r["unread"] or 0,
             "wrote": bool(r["last_in_at"]), "open": window_open(r["last_in_at"]), "stop": bool(r["dnc"]),
             "delivery": r["delivery"], "why": r["delivery_why"]} for r in rows]


def chat(cid):
    row = crm.q("SELECT 1 FROM wa_chats WHERE conversation_id=?", (cid,), one=True)
    if not row:
        raise ValueError("That chat wasn't found.")
    if not meta.on() or (cfg()["zernio_api_key"] and not cid.startswith("wa:") and not meta.owns_messages()):
        try:
            save_head(cid, messages_of(cid, 50))
        except Exception:
            pass  # WhatsApp can't be reached right now: show our own saved copy instead of an error
    head = next((x for x in chats() if x["id"] == cid), None)
    if not head:
        raise ValueError("That chat wasn't found.")
    rows = crm.q("SELECT * FROM (SELECT rowid AS rid, * FROM wa_msgs WHERE phone=? ORDER BY at DESC, rowid DESC LIMIT 80) ORDER BY at, rid",
                 (head["phone"],))
    byid = {m["id"]: m for m in rows}

    def quote(i):
        q = byid.get(i) or (crm.q("SELECT dir, text, files FROM wa_msgs WHERE id=?", (i,), one=True) if i else None)
        if not q:
            return None
        f = json.loads(q["files"] or "[]")
        return {"dir": q["dir"], "text": (q["text"] or ("📎 " + (f[0].get("name") or f[0]["type"]) if f else ""))[:160]}
    return {"chat": head, "messages": [{"id": m["id"], "dir": m["dir"], "text": m["text"], "at": m["at"], "status": m["status"],
                                         "why": m["why"], "files": json.loads(m["files"] or "[]"), "reply": quote(m["reply_to"]),
                                         "reacted": m["reacted"] or "", "my_react": m["my_react"] or "", "fixed": m["fixed"] or ""}
                                        for m in rows]}


def read(cid):
    crm.q("UPDATE wa_chats SET unread=0 WHERE conversation_id=?", (cid,), commit=True)
    seen(cid)


def _status(text):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('wa_status',?)", ("%s: %s" % (crm.now(), text[:200]),), commit=True)


def sender():
    """Daily template send and delivery check, apart from the reply watcher so a send never delays your messages."""
    while True:
        try:
            if cfg()["zernio_api_key"] or meta.on():
                if not meta.on() and not crm.settings().get("wa_synced"):
                    sync_all()
                check_delivery()
                c = cfg()
                if c["wa_on"] == "1" and datetime.now().hour >= int(c["wa_hour"]) and sent_today() < int(c["wa_daily"]) \
                        and crm.settings().get("wa_stop_day") != crm.today():
                    if daily_run(report=lambda *a: None):
                        _status("%d sent today" % sent_today())
        except Exception as e:
            _status(str(e))
        time.sleep(300)


def worker():
    """Started by the CRM: reads replies every 20 seconds, calls every minute (when calling is on)."""
    db_init()
    convo.db().close()
    threading.Thread(target=crm.keep(sender), daemon=True).start()
    threading.Thread(target=crm.keep(meta.worker), daemon=True).start()
    n = 0
    while True:
        try:
            poll()
            if n % 3 == 0 and not meta.on() and crm.settings().get("wa_calls_on") == "1":
                poll_calls()
        except Exception as e:
            _status(str(e))
        n += 1
        time.sleep(20)


def template_status():
    c = cfg()
    if meta.on():
        return next((t.get("status") for t in meta.templates() if t.get("name") == c["wa_template"]), "not found")
    r = api("GET", "/whatsapp/templates", params={"accountId": c["wa_account"], "name": c["wa_template"]})
    t = (r.get("templates") or [{}])[0]
    return t.get("status") or "not found"


def main():
    a = sys.argv[1:]
    crm.init_db()
    db_init()
    cmd = a[0] if a else "status"
    if cmd == "status":
        c = cfg()
        print(json.dumps({k: ("set" if k == "zernio_api_key" and v else v) for k, v in c.items()}, indent=1))
        print("sent today:", sent_today(), "| candidates now:", len(candidates(500)))
        if c["zernio_api_key"]:
            print("template", c["wa_template"], "status:", template_status())
    elif cmd == "candidates":
        for l in candidates(int(a[1]) if len(a) > 1 else 20):
            print(l["id"], "+" + l["wa"], l["category"], "|", l["company"] or l["name"], "|", l["city"])
    elif cmd == "poll":
        print("new replies:", poll(report=print))
    elif cmd == "send":
        lead = crm.q("SELECT * FROM leads WHERE id=?", (int(a[1]),), one=True)
        print("conversation", send_template(lead))
    elif cmd == "reply":
        reply(int(a[1]), a[2])
        print("sent")
    elif cmd == "reply-phone":
        reply_phone(a[1], a[2])
        print("sent")
    elif cmd == "inbox":
        print(json.dumps(inbox(), indent=1, default=str))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()


BC_FIELDS = {"first_name", "company"}


def broadcast_templates():
    """Approved marketing messages the CRM can fill in by itself (first name, company)."""
    return [t["name"] for t in templates() if t["kind"] == "MARKETING" and not t["no"] and {f["key"] for f in t["fields"]} <= BC_FIELDS]


def audience(cat="", status="New"):
    """Who a broadcast would reach, and why the others are left out."""
    sts = ("New", "Contacted") if status == "all" else (status,)
    rows = crm.q("SELECT * FROM leads WHERE status IN (%s) AND COALESCE(do_not_contact,0)=0 AND (whatsapp<>'' OR phone<>'')%s ORDER BY id DESC"
                 % (",".join("?" * len(sts)), " AND category=?" if cat else ""), sts + ((cat,) if cat else ()))
    chats = {r["lead_id"] for r in crm.q("SELECT lead_id FROM wa_chats WHERE lead_id IS NOT NULL")}
    ok, why = [], {}
    for l in rows:
        p = phone_of(l)
        w = ("no usable number" if not p else "US number (Meta blocks marketing there)" if is_us(p) else "probably a landline" if not likely_mobile(p)
             else "already messaged on WhatsApp" if l["id"] in chats else "")
        if w:
            why[w] = why.get(w, 0) + 1
        else:
            ok.append({"id": l["id"], "who": crm.clean_company(l["company"]) or l["name"] or "lead %d" % l["id"], "city": l["city"] or "",
                       "category": l["category"] or ""})
    return {"people": ok, "left_out": why}


def bulk(ids, cap=30, template=""):
    """WhatsApp button with several leads ticked: each gets the approved first message for its industry, from the CRM itself.
    Leads already in a chat, opted out, without a mobile, or in the US are skipped and listed."""
    sent, skipped, retry = [], [], []
    for lid in [int(i) for i in ids][:cap]:
        l = crm.q("SELECT * FROM leads WHERE id=?", (lid,), one=True)
        if not l:
            continue
        who = crm.clean_company(l["company"]) or l["name"] or "lead %d" % lid
        phone = phone_of(l)
        why = ("asked not to be contacted" if l["do_not_contact"] else "no WhatsApp number" if not phone
               else "US number: Meta doesn't deliver marketing messages there" if is_us(phone)
               else "already in a WhatsApp chat: open their chat instead" if crm.q("SELECT 1 FROM wa_chats WHERE lead_id=? OR phone=?", (lid, phone), one=True)
               else "already a client or closed" if l["status"] in ("Won", "Lost") else "")
        if why:
            skipped.append({"who": who, "why": why})
            continue
        try:
            send_template(dict(l, wa=phone), template)
            sent.append(who)
        except Exception as e:
            skipped.append({"who": who, "why": str(e)[:160]})
            if crm.not_sent(e):
                retry.append(lid)
        time.sleep(1)
    return {"sent": sent, "skipped": skipped, "more": max(0, len(ids) - cap), "retry": retry}
