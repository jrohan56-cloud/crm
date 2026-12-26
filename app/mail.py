#!/usr/bin/env python3
"""Your email inside the CRM (Messages → Email): read the inbox and sent mail, reply in the same thread, write new emails.
It uses the mailbox already connected in Settings (IMAP to read, SMTP to send). Messages are shown as plain text only."""
import email as emaillib
import html
import imaplib
import re
import ssl
import time
from email import policy
from email.header import decode_header, make_header
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

import brand  # noqa: E402
import crm

FOLDERS = {"inbox": "INBOX", "sent": '"[Gmail]/Sent Mail"'}
_cache = {}


def hdr(v):
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:
        return v or ""


def connect(write=False, folder="inbox"):
    s = crm.settings()
    if not s.get("smtp_email") or not s.get("smtp_password"):
        raise ValueError("Connect your email in Settings first.")
    m = imaplib.IMAP4_SSL(crm._imap_host(s), 993, ssl_context=ssl.create_default_context(), timeout=30)
    m.login(s["smtp_email"], s["smtp_password"].replace(" ", ""))
    box = FOLDERS.get(folder, "INBOX")
    typ, _ = m.select(box, readonly=not write)
    if typ != "OK" and folder == "sent":
        m.select('"[Google Mail]/Sent Mail"', readonly=not write)
    return m


def lead_by_email():
    out = {}
    for l in crm.q("SELECT id, email, company, name, status FROM leads WHERE email<>''"):
        for e in re.split(r"[;,\s]+", (l["email"] or "").lower()):
            if e:
                out[e] = l
    return out


def listing(folder="inbox", search="", limit=50):
    key = (folder, search, limit)
    if key in _cache and time.time() - _cache[key][0] < 45:
        return _cache[key][1]
    m = connect(folder=folder)
    try:
        if search:
            typ, data = m.uid("SEARCH", "X-GM-RAW", '"%s"' % search.replace('"', "")[:80])
        else:
            typ, data = m.uid("SEARCH", None, "ALL")
        uids = (data[0] or b"").split()[-limit:][::-1]
        rows = []
        if uids:
            typ, parts = m.uid("FETCH", b",".join(uids), "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])")
            leads = lead_by_email()
            for p in parts:
                if not isinstance(p, tuple):
                    continue
                meta = p[0].decode("utf-8", "ignore")
                uid = re.search(r"UID (\d+)", meta).group(1)
                h = emaillib.message_from_bytes(p[1])
                frm, to = parseaddr(hdr(h.get("From"))), parseaddr(hdr(h.get("To")))
                other = (to if folder == "sent" else frm)[1].lower()
                try:
                    at = parsedate_to_datetime(h.get("Date")).astimezone().strftime("%Y-%m-%d %H:%M")
                except Exception:
                    at = ""
                l = leads.get(other)
                rows.append({"uid": uid, "from": frm[0] or frm[1], "from_email": frm[1], "to": to[0] or to[1], "to_email": to[1],
                             "subject": hdr(h.get("Subject")) or "(no subject)", "at": at, "seen": "\\Seen" in meta,
                             "lead_id": l["id"] if l else None, "lead": (crm.clean_company(l["company"]) or l["name"]) if l else ""})
        rows.sort(key=lambda r: r["at"], reverse=True)
    finally:
        try:
            m.logout()
        except Exception:
            pass
    unread = sum(1 for r in rows if not r["seen"]) if folder == "inbox" else 0
    out = {"folder": folder, "rows": rows, "unread": unread, "me": crm.settings().get("smtp_email", "")}
    _cache[key] = (time.time(), out)
    return out


def text_of(msg):
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        body = part.get_content() if part else ""
        if part is not None and part.get_content_type() == "text/html":
            body = re.sub(r"(?is)<(script|style).*?</\1>", "", body)
            body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", body)
            body = html.unescape(re.sub(r"<[^>]+>", "", body))
    except Exception:
        body = ""
    body = re.sub(r"\n{3,}", "\n\n", body.replace("\r", "")).strip()
    return body[:30000]


def read(folder, uid):
    m = connect(write=(folder == "inbox"), folder=folder)
    try:
        typ, parts = m.uid("FETCH", str(int(uid)).encode(), "(BODY.PEEK[])")
        raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
        if not raw:
            raise ValueError("That email is gone.")
        if folder == "inbox":
            m.uid("STORE", str(int(uid)).encode(), "+FLAGS", "(\\Seen)")
    finally:
        try:
            m.logout()
        except Exception:
            pass
    _cache.clear()
    msg = emaillib.message_from_bytes(raw, policy=policy.default)
    frm = parseaddr(str(msg.get("From") or ""))
    tos = getaddresses([str(msg.get("To") or ""), str(msg.get("Cc") or "")])
    files = [hdr(p.get_filename()) for p in msg.iter_attachments() if p.get_filename()]
    other = (tos[0][1] if folder == "sent" and tos else frm[1]).lower()
    l = lead_by_email().get(other)
    try:
        at = parsedate_to_datetime(msg.get("Date")).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        at = ""
    return {"uid": str(uid), "folder": folder, "from": frm[0] or frm[1], "from_email": frm[1], "to": ", ".join(t[1] for t in tos if t[1]),
            "subject": str(msg.get("Subject") or "(no subject)"), "at": at, "body": text_of(msg), "files": files,
            "message_id": str(msg.get("Message-ID") or ""), "references": str(msg.get("References") or ""),
            "reply_to": parseaddr(str(msg.get("Reply-To") or ""))[1] or (other if folder == "sent" else frm[1]),
            "lead_id": l["id"] if l else None, "lead": (crm.clean_company(l["company"]) or l["name"]) if l else "",
            "lead_status": l["status"] if l else ""}


def send(to, subject, text, lead_id=None, reply_of=None):
    """reply_of = the message dict from read(): keeps the reply in the same thread."""
    to = (to or "").strip()
    if not re.match(r"^[^@\s,;]+@[^@\s,;]+\.[A-Za-z]{2,}$", to):
        raise ValueError("Write one valid email address.")
    text = brand.sign((text or "").strip())
    if not text:
        raise ValueError("Write your message first.")
    subject = (subject or "").strip() or "(no subject)"
    s = dict(crm.settings(), email_footer="")      # a personal email: no marketing footer
    if not lead_id:
        l = lead_by_email().get(to.lower())
        lead_id = l["id"] if l else None
    if lead_id:
        lead = crm.q("SELECT do_not_contact FROM leads WHERE id=?", (int(lead_id),), one=True)
        if lead and lead["do_not_contact"]:
            raise ValueError("This lead asked not to be contacted.")
    msg = crm.build_msg(s, to, subject, text)
    if "List-Unsubscribe" in msg:
        del msg["List-Unsubscribe"]
    if reply_of and reply_of.get("message_id"):
        msg["In-Reply-To"] = reply_of["message_id"]
        msg["References"] = (reply_of.get("references", "") + " " + reply_of["message_id"]).strip()
    server = crm.smtp_connect(s)
    try:
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass
    _cache.clear()
    if lead_id:
        import convo
        convo.record_out("email", int(lead_id), text, who=to, sender="owner", source="mail")
        crm.log(int(lead_id), "email", "Email reply sent" if reply_of else "Email sent", "%s | %s" % (subject[:80], text[:200]))
        crm.mark_contacted(int(lead_id))
    return True


def reply(folder, uid, text):
    m = read(folder, uid)
    subj = m["subject"] if m["subject"].lower().startswith("re:") else "Re: " + m["subject"]
    return send(m["reply_to"], subj, text, m["lead_id"], reply_of=m)


def compose_for(lead_id, template_id=None):
    """Start of a new email to a lead: their address, and a template filled in for them if you pick one."""
    l = crm.q("SELECT * FROM leads WHERE id=?", (int(lead_id),), one=True)
    if not l:
        raise ValueError("Lead not found.")
    out = {"lead_id": l["id"], "to": (l["email"] or "").split(",")[0].strip(), "who": crm.clean_company(l["company"]) or l["name"],
           "subject": "", "body": "", "do_not_contact": bool(l["do_not_contact"])}
    if template_id:
        t = crm.q("SELECT * FROM templates WHERE id=? AND channel='email'", (int(template_id),), one=True)
        if t:
            s = crm.settings()
            out.update(subject=crm.render(t["subject"], dict(l), s), body=crm.render(t["body"], dict(l), s).replace("{button}", "").strip())
    return out
