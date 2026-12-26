#!/usr/bin/env python3
"""Post scheduler (More → Posts), your own Zernio: write once, publish to Instagram and Facebook at a set time, straight to Meta.

Instagram: one picture + caption (Meta needs a picture; JPEG, 4:5 to 1.91:1, the CRM converts uploads to fit).
Facebook Page: picture + text, or text only.
LinkedIn: no server posting without LinkedIn approval, so at the set time your phone gets "time to post", with the text ready
and a button that opens LinkedIn with it filled in; tap "I posted it" after.
Pictures you upload are kept on the server and shown to Meta at https://<server>:8443/m/<file> (the public receiver).
Results (likes, comments) are read back for 14 days.
"""
import base64
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timedelta

import crm

MEDIA = os.path.join(crm.DATA, "post_media")
PUBLIC = (os.environ.get("CRM_PUBLIC_URL") or "http://localhost:8766").rstrip("/")   # your public address (see INSTALL.md)
LIMIT = {"instagram": 2200, "facebook": 63206, "linkedin": 3000}
PLATFORMS = ("instagram", "facebook", "linkedin")
LOCK = threading.Lock()


def init():
    os.makedirs(MEDIA, exist_ok=True)
    crm.q("""CREATE TABLE IF NOT EXISTS posts (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT DEFAULT '', image TEXT DEFAULT '',
             platforms TEXT DEFAULT '[]', at TEXT DEFAULT '', status TEXT DEFAULT 'draft', results TEXT DEFAULT '{}',
             created TEXT, updated TEXT, checked TEXT DEFAULT '')""", commit=True)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def connected():
    import social
    return {p: bool(social.acc(p)["token"] and social.acc(p)["id"]) for p in ("instagram", "facebook")} | {"linkedin": True}


# ------------------------------------------------------------------ pictures
def upload(data_url):
    """A picture from the phone or computer → a JPEG Instagram accepts, kept on the server. Returns its public link."""
    from PIL import Image, ImageOps
    m = re.match(r"^data:image/(png|jpe?g|webp|heic|gif);base64,(.+)$", data_url or "", re.S)
    if not m:
        raise ValueError("Choose a JPEG, PNG or WebP picture.")
    raw = base64.b64decode(m.group(2))
    if len(raw) > 12 * 1024 * 1024:
        raise ValueError("That picture is over 12 MB. Pick a smaller one.")
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    im.thumbnail((1440, 1800))
    w, h = im.size
    ratio = w / h
    if ratio < 0.8 or ratio > 1.91:     # Instagram only takes 4:5 up to 1.91:1: add a plain border instead of cutting
        tw, th = (round(h * 0.8), h) if ratio < 0.8 else (w, round(w / 1.91))
        canvas = Image.new("RGB", (tw, th), (255, 255, 255))
        canvas.paste(im, ((tw - w) // 2, (th - h) // 2))
        im = canvas
    name = secrets.token_hex(10) + ".jpg"
    im.save(os.path.join(MEDIA, name), "JPEG", quality=88, optimize=True)
    return "%s/m/%s" % (PUBLIC, name)


def media_file(name):
    """For the public receiver: the bytes of one uploaded picture, or None."""
    if not re.match(r"^[0-9a-f]{20}\.jpg$", name or ""):
        return None
    p = os.path.join(MEDIA, name)
    return open(p, "rb").read() if os.path.exists(p) else None


# ------------------------------------------------------------------ saving
def clean(p):
    text = (p.get("text") or "").strip()
    plats = [x for x in p.get("platforms") or [] if x in PLATFORMS]
    img = (p.get("image") or "").strip()
    if not plats:
        raise ValueError("Choose where to post it.")
    if not text and not img:
        raise ValueError("Write something or add a picture.")
    if img and not img.startswith("https://"):
        raise ValueError("The picture link must start with https://")
    if "instagram" in plats and not img:
        raise ValueError("Instagram needs a picture. Add one, or untick Instagram.")
    for x in plats:
        if len(text) > LIMIT[x]:
            raise ValueError("Too long for %s: %d of %d characters." % (x.title(), len(text), LIMIT[x]))
    at = (p.get("at") or "").replace("T", " ")[:16]
    status = p.get("status") if p.get("status") in ("draft", "scheduled") else "draft"
    if status == "scheduled":
        if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", at):
            raise ValueError("Choose the date and time to post.")
    return dict(text=text, image=img, platforms=json.dumps(plats), at=at, status=status)


def save(p):
    d = clean(p)
    if p.get("id"):
        cur = crm.q("SELECT status FROM posts WHERE id=?", (int(p["id"]),), one=True)
        if cur and cur["status"] in ("posted", "posting", "partial"):
            raise ValueError("This post is already out. Make a copy to post it again.")
        crm.q("UPDATE posts SET text=?, image=?, platforms=?, at=?, status=?, results='{}', updated=? WHERE id=?",
              (d["text"], d["image"], d["platforms"], d["at"], d["status"], now(), int(p["id"])), commit=True)
        return int(p["id"])
    return crm.q("INSERT INTO posts(text,image,platforms,at,status,results,created,updated) VALUES(?,?,?,?,?,'{}',?,?)",
                 (d["text"], d["image"], d["platforms"], d["at"], d["status"], now(), now()), commit=True)


def post_now(p):
    p = dict(p, status="scheduled", at=now())
    pid = save(p)
    run_one(pid)
    return pid


def delete(pid):
    crm.q("DELETE FROM posts WHERE id=? AND status IN ('draft','scheduled','failed','waiting')", (int(pid),), commit=True)


def as_dict(r):
    d = dict(r)
    d["platforms"], d["results"] = json.loads(d["platforms"] or "[]"), json.loads(d["results"] or "{}")
    return d


def overview():
    rows = [as_dict(r) for r in crm.q("SELECT * FROM posts ORDER BY CASE WHEN at='' THEN created ELSE at END DESC LIMIT 300")]
    return {"posts": rows, "connected": connected(), "limits": LIMIT,
            "best": ["Tue 09:00", "Wed 12:00", "Thu 18:00"]}


# ------------------------------------------------------------------ publishing
def publish(platform, text, image):
    import social
    a = social.acc(platform)
    if platform == "instagram":
        c = social.graph("instagram", "POST", "/%s/media" % a["id"], body={"image_url": image, "caption": text})
        cid = c["id"]
        for _ in range(12):     # Meta fetches the picture first
            st = social.graph("instagram", "GET", "/" + cid, {"fields": "status_code"}).get("status_code")
            if st in ("FINISHED", None):
                break
            if st == "ERROR":
                raise RuntimeError("Instagram couldn't use the picture. Try a different one.")
            time.sleep(5)
        m = social.graph("instagram", "POST", "/%s/media_publish" % a["id"], body={"creation_id": cid})
        info = social.graph("instagram", "GET", "/" + m["id"], {"fields": "permalink"})
        return {"id": m["id"], "url": info.get("permalink") or ""}
    if platform == "facebook":
        if image:
            r = social.graph("facebook", "POST", "/%s/photos" % a["id"], body={"url": image, "caption": text, "published": True})
            pid = r.get("post_id") or r["id"]
        else:
            pid = social.graph("facebook", "POST", "/%s/feed" % a["id"], body={"message": text})["id"]
        info = social.graph("facebook", "GET", "/" + pid, {"fields": "permalink_url"})
        return {"id": pid, "url": info.get("permalink_url") or ""}
    raise ValueError("unknown platform")


def linkedin_link(text):
    return "https://www.linkedin.com/feed/?shareActive=true&text=" + urllib.parse.quote(text[:2900])


def run_one(pid):
    with LOCK:
        r = crm.q("SELECT * FROM posts WHERE id=?", (int(pid),), one=True)
        if not r or r["status"] not in ("scheduled", "waiting"):
            return
        p = as_dict(r)
        crm.q("UPDATE posts SET status='posting' WHERE id=?", (p["id"],), commit=True)
    res, con = dict(p["results"]), connected()
    for x in p["platforms"]:
        if res.get(x, {}).get("ok") or (x == "linkedin" and res.get(x, {}).get("manual")):
            continue      # done, or the LinkedIn reminder already went
        if x == "linkedin":
            res[x] = {"ok": False, "manual": True, "url": linkedin_link(p["text"]), "error": ""}
            tell("🔗 Time to post on LinkedIn", p["text"][:120], "#posts=%d" % p["id"])
            continue
        if not con[x]:
            res[x] = {"ok": False, "waiting": True, "error": "Connect your %s key first (More → Instagram and Facebook). It posts as soon as you do." % x.title()}
            continue
        try:
            out = publish(x, p["text"], p["image"])
            res[x] = {"ok": True, "id": out["id"], "url": out["url"], "at": now()}
        except Exception as e:
            res[x] = {"ok": False, "error": str(e)[:300]}
        crm.q("UPDATE posts SET results=? WHERE id=?", (json.dumps(res), p["id"]), commit=True)
    auto = [x for x in p["platforms"] if x != "linkedin"]
    oks = [x for x in auto if res.get(x, {}).get("ok")]
    waiting = any(res.get(x, {}).get("waiting") for x in auto)
    status = ("posted" if len(oks) == len(auto) else "waiting" if waiting and not [x for x in auto if res[x].get("error") and not res[x].get("waiting")]
              else "partial" if oks else "failed") if auto else "posted"
    crm.q("UPDATE posts SET status=?, results=?, updated=? WHERE id=?", (status, json.dumps(res), now(), p["id"]), commit=True)
    if status in ("failed", "partial"):
        tell("⚠️ A post didn't go out everywhere", "; ".join("%s: %s" % (k, v["error"][:80]) for k, v in res.items() if v.get("error")), "#posts=%d" % p["id"])


def after_restart():
    """A post that was going out when the CRM stopped: nobody knows if it made it, so you decide. It never goes out twice."""
    init()
    for r in crm.q("SELECT * FROM posts WHERE status='posting'"):
        p = as_dict(r)
        res = dict(p["results"])
        for x in p["platforms"]:
            if x != "linkedin" and not res.get(x, {}).get("ok"):
                res[x] = {"ok": False, "error": "The CRM restarted while posting. Look on %s first: if it isn't there, post it again." % x.title()}
        crm.q("UPDATE posts SET status='failed', results=?, updated=? WHERE id=?", (json.dumps(res), now(), p["id"]), commit=True)
        tell("⚠️ Check one post", "The CRM restarted while it was going out: %s" % p["text"][:100], "#posts=%d" % p["id"])


def linkedin_done(pid):
    r = crm.q("SELECT * FROM posts WHERE id=?", (int(pid),), one=True)
    if r:
        res = json.loads(r["results"] or "{}")
        res["linkedin"] = {"ok": True, "manual": True, "at": now()}
        crm.q("UPDATE posts SET results=? WHERE id=?", (json.dumps(res), int(pid)), commit=True)


def stats():
    """Likes and comments, read back for posts from the last 14 days, at most every 6 hours each."""
    import social
    since = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d %H:%M")
    six = (datetime.now() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M")
    for r in crm.q("SELECT * FROM posts WHERE status IN ('posted','partial') AND at>=? AND (checked='' OR checked<?) LIMIT 10", (since, six)):
        res = json.loads(r["results"] or "{}")
        for x, v in res.items():
            if not v.get("ok") or not v.get("id") or x == "linkedin":
                continue
            try:
                if x == "instagram":
                    i = social.graph("instagram", "GET", "/" + v["id"], {"fields": "like_count,comments_count"})
                    v.update(likes=i.get("like_count", 0), comments=i.get("comments_count", 0))
                else:
                    i = social.graph("facebook", "GET", "/" + v["id"], {"fields": "reactions.summary(true).limit(0),comments.summary(true).limit(0)"})
                    v.update(likes=((i.get("reactions") or {}).get("summary") or {}).get("total_count", 0),
                             comments=((i.get("comments") or {}).get("summary") or {}).get("total_count", 0))
            except Exception:
                pass
        crm.q("UPDATE posts SET results=?, checked=? WHERE id=?", (json.dumps(res), now(), r["id"]), commit=True)


def tell(title, body, url):
    try:
        import updates
        updates.tell(title, body, url, person=True)
    except Exception:
        pass


def tick():
    for r in crm.q("SELECT id FROM posts WHERE status='scheduled' AND at<>'' AND at<=?", (now(),)):
        run_one(r["id"])
    con = connected()   # keys connected later: the waiting ones go out now
    if con["instagram"] or con["facebook"]:
        for r in crm.q("SELECT id, platforms, results FROM posts WHERE status='waiting'"):
            res = json.loads(r["results"] or "{}")
            if any(res.get(x, {}).get("waiting") and con.get(x) for x in json.loads(r["platforms"])):
                run_one(r["id"])
    stats()


def worker():
    init()
    time.sleep(40)
    while True:
        try:
            if crm.settings().get("posts_on", "1") == "1":
                tick()
        except Exception as e:
            crm.q("INSERT OR REPLACE INTO settings(key,value) VALUES('posts_status',?)", ("%s: %s" % (crm.now(), str(e)[:200]),), commit=True)
        time.sleep(60)


def start():
    init()
    threading.Thread(target=crm.keep(worker), daemon=True).start()
