"""Brand settings: everything that makes this CRM *yours* lives here, in one place.

All values are stored in the `settings` table and edited in the app under
More -> Brand & setup (or on the first-run setup wizard). Nothing personal is hard-coded.

Message text in the code uses placeholders such as [[OWNER]] or [[BOOK]].
`sign(text)` swaps them for your values right before a message is shown or sent,
so changing a setting changes every message straight away, no restart needed.
"""
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("CRM_DB") or os.path.join(HERE, "crm_data.db")

DEFAULTS = {
    "brand_name": "My CRM",            # shown in the app header, browser tab and installed app
    "brand_short": "CRM",              # short name for the phone home screen
    "brand_logo": "",                  # URL or /logo upload; empty = coloured square
    "brand_color": "#623cef",          # main colour
    "brand_color2": "#623cef",         # second colour for gradients
    "owner_name": "",                  # your name, used to sign messages
    "business_name": "",               # your business, used in proposals and forms
    "business_email": "",              # shown on proposals
    "booking_link": "",                # your Calendly (or any booking page) link
    "service": "Facebook & Instagram lead generation",   # what you sell, in a few words
    "proof_line": "Happy to show you real examples on a short call.",  # one true sentence of proof
    "wa_number": "",                   # your WhatsApp number, digits only with country code
    "page_name": "",                   # your Facebook Page name (used to check Meta keys)
    "fb_page_id": "",                  # your Facebook Page ID (optional: the Page key must match it)
    "website": "",                     # your website, shown on proposals
    "proof_stats": "",                 # up to 4 lines "1,200+ | leads generated" for proposals
    "case_studies": "",                # lines "Client | Industry | What you did | Result" for proposals
    "setup_done": "0",                 # 1 once the first-run wizard is finished
}

# placeholder -> settings key
TOKENS = {
    "[[OWNER]]": "owner_first",
    "[[OWNER_FULL]]": "owner_name",
    "[[BRAND]]": "brand_name",
    "[[BUSINESS]]": "business_name",
    "[[BOOK]]": "booking_link",
    "[[PROOF]]": "proof_line",
    "[[WA]]": "wa_number",
    "[[SERVICE]]": "service",
    "[[PAGE]]": "page_name",
    "[[EMAIL]]": "business_email",
}


def get():
    """All brand values, with defaults filled in."""
    b = dict(DEFAULTS)
    try:
        c = sqlite3.connect(DB_PATH)
        for k, v in c.execute("SELECT key, value FROM settings WHERE key IN (%s)" % ",".join("?" * len(DEFAULTS)),
                              tuple(DEFAULTS)):
            if v is not None and v != "":
                b[k] = v
        # older installs keep the sender name in my_name
        if not b["owner_name"]:
            r = c.execute("SELECT value FROM settings WHERE key='my_name'").fetchone()
            if r and r[0]:
                b["owner_name"] = r[0]
        c.close()
    except sqlite3.Error:
        pass
    b["owner_first"] = (b["owner_name"].split(" ")[0] if b["owner_name"] else "") or b["business_name"] or b["brand_name"]
    b["wa_number"] = "".join(ch for ch in b["wa_number"] if ch.isdigit())
    if not b["booking_link"]:
        b["booking_link"] = "(add your booking link in More -> Brand & setup)"
    return b


def owner():
    return get()["owner_first"]


def book():
    return get()["booking_link"]


def wa_number():
    return get()["wa_number"]


def sign(text):
    """Swap [[PLACEHOLDERS]] for your brand values. Safe on any type: non-strings pass through."""
    if isinstance(text, str):
        if "[[" not in text:
            return text
        b = get()
        for tok, key in TOKENS.items():
            if tok in text:
                text = text.replace(tok, str(b.get(key, "")))
        return text
    if isinstance(text, dict):
        return {k: sign(v) for k, v in text.items()}
    if isinstance(text, (list, tuple)):
        return type(text)(sign(v) for v in text)
    return text


def manifest():
    b = get()
    return {"name": b["brand_name"], "short_name": b["brand_short"], "start_url": "/#home", "scope": "/",
            "display": "standalone", "background_color": "#12151b", "theme_color": b["brand_color"],
            "icons": [{"src": b["brand_logo"] or "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}]}


def sign_json(body):
    """Like sign(), for text that is already JSON: values are escaped so the JSON stays valid."""
    import json
    b = get()
    for tok, key in TOKENS.items():
        if tok in body:
            body = body.replace(tok, json.dumps(str(b.get(key, "")))[1:-1])
    return body
