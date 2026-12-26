"""WhatsApp Flows: a 2-screen form inside WhatsApp. Screen 1 asks 3 quick questions, screen 2 picks a real
Calendly time and the email for the invite. No server endpoint is needed: the free times travel with the message,
and the answers come back as a normal WhatsApp message (nfm_reply), which books the call like the time buttons do."""
import json, re, secrets, urllib.request, urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo
import crm, meta, wa, funnel, localtime

SLOTS = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}}},
         "__example__": [{"id": "2026-12-18T10:00:00Z", "title": "Fri 18 Dec, 10am"}, {"id": "other", "title": "None of these work"}]}
GOAL = [{"id": "more", "title": "More enquiries"}, {"id": "better", "title": "Better quality enquiries"}, {"id": "both", "title": "Both"}]
BUDGET = [{"id": "none", "title": "Not running ads yet"}, {"id": "lt500", "title": "Under $500 a month"},
          {"id": "500_2000", "title": "$500 to $2,000 a month"}, {"id": "gt2000", "title": "Over $2,000 a month"}]
WHEN = [{"id": "asap", "title": "As soon as possible"}, {"id": "1_3m", "title": "In the next 1 to 3 months"},
        {"id": "exploring", "title": "Just exploring for now"}]
TITLES = {x["id"]: x["title"] for x in GOAL + BUDGET + WHEN}

FLOW = {"version": "6.0", "screens": [
    {"id": "QUALIFY", "title": "Quick questions",
     "data": {"slots": SLOTS, "email": {"type": "string", "__example__": "sam@example.com"}},
     "layout": {"type": "SingleColumnLayout", "children": [
         {"type": "TextSubheading", "text": "3 quick questions, so the call is useful for you"},
         {"type": "RadioButtonsGroup", "name": "goal", "label": "What helps most?", "required": True, "data-source": GOAL},
         {"type": "Dropdown", "name": "budget", "label": "Ad budget", "required": True, "data-source": BUDGET},
         {"type": "Dropdown", "name": "when", "label": "When to start?", "required": True, "data-source": WHEN},
         {"type": "Footer", "label": "Next", "on-click-action": {"name": "navigate", "next": {"type": "screen", "name": "BOOK"},
          "payload": {"goal": "${form.goal}", "budget": "${form.budget}", "when": "${form.when}",
                      "slots": "${data.slots}", "email": "${data.email}"}}}]}},
    {"id": "BOOK", "title": "Pick a time", "terminal": True, "success": True,
     "data": {"goal": {"type": "string", "__example__": "more"}, "budget": {"type": "string", "__example__": "none"},
              "when": {"type": "string", "__example__": "asap"}, "slots": SLOTS, "email": {"type": "string", "__example__": "sam@example.com"}},
     "layout": {"type": "SingleColumnLayout", "children": [
         {"type": "TextBody", "text": "A free 15-minute call with [[OWNER]]. Times are in your local time."},
         {"type": "RadioButtonsGroup", "name": "slot", "label": "Pick a time", "required": True, "data-source": "${data.slots}"},
         {"type": "TextInput", "name": "email", "label": "Email for the invite", "input-type": "email", "required": True,
          "init-value": "${data.email}"},
         {"type": "Footer", "label": "Book my call", "on-click-action": {"name": "complete", "payload": {
             "goal": "${data.goal}", "budget": "${data.budget}", "when": "${data.when}", "slot": "${form.slot}", "email": "${form.email}"}}}]}}]}


def setting(k):
    r = crm.q("SELECT value FROM settings WHERE key=?", (k,), one=True)
    return r["value"] if r else ""


def put_setting(k, v):
    crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, v), commit=True)


def upload_json(flow_id, data):
    b = secrets.token_hex(12)
    part = lambda n, v: ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, n, v)).encode()
    body = part("name", "flow.json") + part("asset_type", "FLOW_JSON") + (
        "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"flow.json\"\r\nContent-Type: application/json\r\n\r\n" % b
    ).encode() + json.dumps(data).encode() + ("\r\n--%s--\r\n" % b).encode()
    req = urllib.request.Request(meta.GRAPH + "/%s/assets" % flow_id, data=body, headers={
        "Authorization": "Bearer " + meta.cfg()["meta_token"], "Content-Type": "multipart/form-data; boundary=" + b})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"error": e.read().decode("utf-8", "ignore")[:800]}


def setup(publish=True):
    """Creates (or updates while still a draft) the form at Meta. Returns what happened."""
    fid = setting("wa_form_id")
    if not fid:
        r = meta.graph("POST", "/%s/flows" % meta.cfg()["meta_waba_id"], {"name": "Call booking", "categories": ["APPOINTMENT_BOOKING"]})
        fid = r["id"]
        put_setting("wa_form_id", fid)
    r = upload_json(fid, FLOW)
    if r.get("error") or r.get("validation_errors"):
        return {"id": fid, "ok": False, "problem": r.get("error") or r.get("validation_errors")}
    if publish:
        meta.graph("POST", "/%s/publish" % fid, {})
        put_setting("wa_form_live", "1")
    return {"id": fid, "ok": True, "published": publish}


def ready():
    return meta.on() and setting("wa_form_live") == "1" and bool(setting("wa_form_id"))


def times(lead, n=9):
    """Up to n free Calendly times in their working hours (no more than 3 a day), as form options."""
    tz, out, per = ZoneInfo(localtime.tz_of(lead)), [], {}
    today = datetime.now(tz).date()
    for s in funnel._slots["times"]:
        t = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz)
        part = 0 if t.hour < 12 else 1 if t.hour < 16 else 2          # morning, afternoon, early evening: one each a day
        if t.weekday() > 4 or not 8 <= t.hour < 20 or t.date() == today or (t.date(), part) in per:
            continue
        per[(t.date(), part)] = 1
        m = (":%02d" % t.minute) if t.minute else ""
        out.append({"id": s, "title": "%s %d %s, %d%s%s" % (t.strftime("%a"), t.day, t.strftime("%b"), t.hour % 12 or 12, m,
                                                             "am" if t.hour < 12 else "pm")})
        if len(out) == n:
            break
    return out + [{"id": "other", "title": "None of these work"}]


def send_form(lead, phone, intro="", what="booking form"):
    """Sends the form in an open chat. Returns True when sent."""
    import flows
    if not ready():
        return False
    row = crm.q("SELECT * FROM wa_chats WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,), one=True)
    if not row or not wa.window_open(row["last_in_at"]):
        return False
    ts = times(lead)
    token = "crm-%d-%s" % (lead["id"], secrets.token_hex(4))
    flows.put("form:" + phone, {"token": token, "times": {x["id"]: x["title"] for x in ts}, "at": flows.utc()})
    email = (lead.get("email") or "").split(",")[0].strip()
    body = (intro or "To find a good time, here's a quick form: 3 questions and then you pick a time that suits you. "
            "It takes about 20 seconds 🙂")
    msg = {"type": "interactive", "interactive": {"type": "flow", "body": {"text": body[:1020]}, "action": {"name": "flow", "parameters": {
        "flow_message_version": "3", "flow_token": token, "flow_id": setting("wa_form_id"), "flow_cta": "Pick a time",
        "flow_action": "navigate", "flow_action_payload": {"screen": "QUALIFY", "data": {"slots": ts, "email": email}}}}}}
    r = meta.graph("POST", "/%s/messages" % meta.cfg()["meta_phone_id"],
                   dict({"messaging_product": "whatsapp", "recipient_type": "individual"}, **msg, **meta.to_field(phone)))
    shown = body + "\n[Form: Pick a time]"
    wa.keep(r["messages"][0]["id"], phone, "out", shown, flows.utc(), "sent")
    crm.q("UPDATE wa_chats SET last_text=?, last_dir='out', last_at=?, delivery='sent', delivery_why='' WHERE conversation_id=?",
          (shown[:200], flows.utc(), row["conversation_id"]), commit=True)
    crm.log(lead["id"], "whatsapp", "WhatsApp reply sent", "(%s) %s" % (what, shown[:280]))
    return True


def summary(d):
    parts = [TITLES.get(d.get(k) or "", "") for k in ("goal", "budget", "when")]
    return "📋 Form: " + " · ".join(p for p in parts if p)


def answered(phone, d):
    """The form came back: save the answers on the lead, then book the time (or send the booking page)."""
    import flows
    sent = flows.st("form:" + phone) or {}
    row = crm.q("SELECT lead_id FROM wa_chats WHERE phone=? AND lead_id IS NOT NULL", (phone,), one=True)
    lead = crm.q("SELECT * FROM leads WHERE id=?", (row["lead_id"],), one=True) if row else None
    if not lead:
        return
    lead = dict(lead)
    if d.get("flow_token") and sent.get("token") and d["flow_token"] != sent["token"]:
        sent = {}                      # an older form: still fine, but its times may have gone
    answers = {k: TITLES.get(d.get(k) or "", d.get(k) or "") for k in ("goal", "budget", "when")}
    note = "WhatsApp form: wants %(goal)s; ad budget: %(budget)s; start: %(when)s" % answers
    if note not in (lead.get("notes") or ""):
        crm.log(lead["id"], "whatsapp", "WhatsApp form answered", note)
        crm.q("UPDATE leads SET notes=TRIM(COALESCE(notes,'') || ' | ' || ?, ' |') WHERE id=?", (note, lead["id"]), commit=True)
    for t in (("form-" + (d.get("budget") or "")), ("form-" + (d.get("when") or ""))):
        flows.tag(lead, t, note)
    email = (d.get("email") or "").strip()
    if email and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        crm.q("UPDATE leads SET email=? WHERE id=? AND COALESCE(email,'')=''", (email, lead["id"]), commit=True)
        lead["email"] = lead.get("email") or email
    if lead.get("status") in ("New", "Contacted"):
        crm.set_status(lead["id"], "Replied")
    slot = d.get("slot") or ""
    label = (sent.get("times") or {}).get(slot) or ""
    if slot and slot != "other" and label:
        future = datetime.fromisoformat(slot.replace("Z", "+00:00")) > datetime.now().astimezone()
        if future:
            if email:                   # the invite goes to the email they typed in the form
                lead["email"] = email
            return flows.book(lead, phone, label, slot)
    flows.send(lead, phone, "Thanks for filling that in 🙏 Pick any time that suits you here and it goes straight into my calendar: %s"
               % funnel.BOOK, what="booking link after form")
