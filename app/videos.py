#!/usr/bin/env python3
"""Videos (Leads → Videos): one personal video per business, sent BY HAND. This file never sends anything.
It keeps the list, plays or downloads the video, and remembers what you ticked as sent (so the lead moves to Contacted
and the email autopilot leaves it alone).
Add a batch:  python3 videos.py load batch.json   (videos and covers go in vid_media/<slug>.mp4 and .jpg)"""
import json
import os
import re
import sys
import threading
from datetime import datetime

import crm

MEDIA = os.path.join(crm.DATA, "vid_media")
LOCK = threading.Lock()
# button -> how it is written in the lead's history
SENT = {"ig": ("social", "Message sent on Instagram"), "fb": ("social", "Message sent on Facebook"),
        "li": ("linkedin", "LinkedIn connection request"), "la": ("linkedin", "LinkedIn message sent"),
        "em": ("email", "Email sent (outside CRM)"), "form": ("social", "Message sent on website form"),
        "f1": ("social", "Follow-up message sent"), "f2": ("social", "Last follow-up message sent")}
FIRST = ("ig", "fb", "li", "em", "form")


def init():
    os.makedirs(MEDIA, exist_ok=True)
    crm.q("""CREATE TABLE IF NOT EXISTS lead_videos (lead_id INTEGER PRIMARY KEY, batch TEXT, pos INTEGER, slug TEXT,
             data TEXT DEFAULT '{}', sent TEXT DEFAULT '{}', skip INTEGER DEFAULT 0, before TEXT DEFAULT '')""", commit=True)


def slug_of(lead_id):
    init()
    r = crm.q("SELECT slug FROM lead_videos WHERE lead_id=?", (lead_id,), one=True)
    return r["slug"] if r else ""


def listing():
    init()
    today = crm.today()
    out, used = [], {k: 0 for k in SENT}
    for r in crm.q("SELECT v.*, l.status, l.do_not_contact FROM lead_videos v JOIN leads l ON l.id=v.lead_id ORDER BY v.batch DESC, v.pos"):
        sent = {k: v["at"] for k, v in json.loads(r["sent"]).items()}
        for k, at in sent.items():
            used[k] += at[:10] == today
        first = min([at for k, at in sent.items() if k in FIRST] or [""])
        days = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(first[:10], "%Y-%m-%d")).days if first else 0
        if r["do_not_contact"] or r["skip"] or r["status"] not in ("New", "Contacted"):
            state = "done"
        elif not first:
            state = "todo"
        elif (days >= 3 and "f1" not in sent) or (days >= 7 and "f2" not in sent):
            state = "follow"
        else:
            state = "sent"
        out.append(dict(json.loads(r["data"]), id=r["lead_id"], batch=r["batch"], slug=r["slug"], sent=sent, state=state, days=days,
                        status=r["status"], dnc=bool(r["do_not_contact"]), skip=r["skip"]))
    return {"items": out, "used": used, "address": crm.settings().get("postal_address") or ""}


def mark(lead_id, ch, on):
    """Tick or untick one button. Unticking takes back exactly what the tick wrote."""
    init()
    lead_id = int(lead_id)
    with LOCK:
        r = crm.q("SELECT * FROM lead_videos WHERE lead_id=?", (lead_id,), one=True)
        lead = crm.q("SELECT status, last_contacted FROM leads WHERE id=?", (lead_id,), one=True)
        if not r or not lead:
            raise ValueError("This business has no video.")
        if ch == "skip":
            crm.q("UPDATE lead_videos SET skip=? WHERE lead_id=?", (1 if on else 0, lead_id), commit=True)
            return
        if ch not in SENT:
            raise ValueError("Unknown button.")
        sent, before = json.loads(r["sent"]), r["before"]
        if on and ch not in sent:
            if not sent:
                before = json.dumps([lead["status"], lead["last_contacted"] or ""])
            chan, action = SENT[ch]
            act = crm.q("INSERT INTO activity(lead_id,channel,action,detail,created_at) VALUES(?,?,?,?,?)",
                        (lead_id, chan, action, "Personal video, sent by hand", crm.now()), commit=True)
            sent[ch] = {"at": crm.now(), "act": act}
            crm.mark_contacted(lead_id)
        elif not on and ch in sent:
            crm.q("DELETE FROM activity WHERE id=? AND lead_id=?", (sent.pop(ch)["act"], lead_id), commit=True)
            if not sent and before and lead["status"] == "Contacted":
                st, last = json.loads(before)
                crm.set_status(lead_id, st)
                crm.q("UPDATE leads SET last_contacted=? WHERE id=?", (last, lead_id), commit=True)
        crm.q("UPDATE lead_videos SET sent=?, before=? WHERE lead_id=?", (json.dumps(sent), before, lead_id), commit=True)


def serve(h, slug, kind, download=False):
    """Send a video or cover. Safari only plays video when the server answers 'Range' requests, so do that."""
    if not re.fullmatch(r"[a-z0-9-]{1,80}", slug or "") or kind not in ("mp4", "jpg"):
        return h.send({"error": "not found"}, 404)
    path = os.path.join(MEDIA, slug + "." + kind)
    if not os.path.isfile(path):
        return h.send({"error": "not found"}, 404)
    size = os.path.getsize(path)
    a, b, code = 0, size - 1, 200
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (h.headers.get("Range") or "").strip())
    if m and (m[1] or m[2]):
        a, b = (int(m[1]), min(int(m[2] or size - 1), size - 1)) if m[1] else (max(0, size - int(m[2])), size - 1)
        code = 206
        if a > b:
            h.send_response(416)
            h.send_header("Content-Range", "bytes */%d" % size)
            h.send_header("Content-Length", "0")
            return h.end_headers()
    h.send_response(code)
    h.send_header("Content-Type", "video/mp4" if kind == "mp4" else "image/jpeg")
    h.send_header("Accept-Ranges", "bytes")
    h.send_header("Content-Length", str(b - a + 1))
    h.send_header("Cache-Control", "private, max-age=3600")
    if code == 206:
        h.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, size))
    if download:
        h.send_header("Content-Disposition", 'attachment; filename="%s.%s"' % (slug, kind))
    h.end_headers()
    with open(path, "rb") as f:
        f.seek(a)
        left = b - a + 1
        while left > 0:
            part = f.read(min(262144, left))
            if not part:
                break
            h.wfile.write(part)
            left -= len(part)


def load(path):
    init()
    n = 0
    for i, x in enumerate(json.load(open(path, encoding="utf-8"))):
        lid, batch, slug = x.pop("id"), x.pop("batch"), x.pop("slug")
        if not crm.q("SELECT 1 FROM leads WHERE id=?", (lid,), one=True) or not os.path.isfile(os.path.join(MEDIA, slug + ".mp4")):
            print("left out (no lead or no video):", lid, slug)
            continue
        crm.q("INSERT INTO lead_videos(lead_id,batch,pos,slug,data) VALUES(?,?,?,?,?) ON CONFLICT(lead_id) DO UPDATE SET "
              "batch=excluded.batch,pos=excluded.pos,slug=excluded.slug,data=excluded.data", (lid, batch, i, slug, json.dumps(x)), commit=True)
        n += 1
    print(n, "businesses loaded")


if __name__ == "__main__" and sys.argv[1:2] == ["load"]:
    load(sys.argv[2])
