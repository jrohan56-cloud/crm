#!/usr/bin/env python3
"""Notifications on your own phone (Web Push). The text is encrypted on this server for your phone only.

Works once the CRM is opened at its secure https address and added to the phone's home screen.
Needs python3-cryptography. The signing key is kept in push_key.pem (readable by this user only).
"""
import base64
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import crm

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder
KEYFILE = os.path.join(DATA, "push_key.pem")
# only real push services: the server never posts to an address somebody else made up
HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com")


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def ready():
    try:
        import cryptography  # noqa: F401
        return True
    except ImportError:
        return False


def init():
    crm.q("""CREATE TABLE IF NOT EXISTS push_subs (endpoint TEXT PRIMARY KEY, p256dh TEXT, auth TEXT, device TEXT,
             created_at TEXT, last_ok TEXT DEFAULT '', last_error TEXT DEFAULT '')""", commit=True)


def _key():
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    if not os.path.exists(KEYFILE):
        k = ec.generate_private_key(ec.SECP256R1())
        pem = k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
        fd = os.open(KEYFILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
    with open(KEYFILE, "rb") as f:
        return ser.load_pem_private_key(f.read(), None)


def _raw(pub):
    from cryptography.hazmat.primitives import serialization as ser
    return pub.public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)


def public_key():
    return b64(_raw(_key().public_key()))


def _vapid(endpoint):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    u = urllib.parse.urlparse(endpoint)
    head = b64(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64(json.dumps({"aud": "%s://%s" % (u.scheme, u.netloc), "exp": int(time.time()) + 12 * 3600,
                             "sub": "https://example.com"}).encode())
    k = _key()
    r, s = decode_dss_signature(k.sign(("%s.%s" % (head, claims)).encode(), ec.ECDSA(hashes.SHA256())))
    return "vapid t=%s.%s.%s, k=%s" % (head, claims, b64(r.to_bytes(32, "big") + s.to_bytes(32, "big")),
                                       b64(_raw(k.public_key())))


def encrypt(data, p256dh, auth):
    """RFC 8291 (aes128gcm): only the phone that made this subscription can read it."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    ua = unb64(p256dh)
    eph = ec.generate_private_key(ec.SECP256R1())
    me = _raw(eph.public_key())
    secret = eph.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua))
    kdf = lambda salt, info, n, ikm: HKDF(hashes.SHA256(), n, salt, info).derive(ikm)
    ikm = kdf(unb64(auth), b"WebPush: info\0" + ua + me, 32, secret)
    salt = os.urandom(16)
    cek = kdf(salt, b"Content-Encoding: aes128gcm\0", 16, ikm)
    nonce = kdf(salt, b"Content-Encoding: nonce\0", 12, ikm)
    return salt + struct.pack(">IB", 4096, len(me)) + me + AESGCM(cek).encrypt(nonce, data + b"\x02", None)


def subscribe(sub, device=""):
    ep, keys = sub.get("endpoint") or "", sub.get("keys") or {}
    u = urllib.parse.urlparse(ep)
    if u.scheme != "https" or u.port or not (u.hostname in HOSTS or (u.hostname or "").endswith(".push.apple.com")):
        raise ValueError("This browser's notification service isn't supported.")
    if len(unb64(keys.get("p256dh") or "")) != 65 or len(unb64(keys.get("auth") or "")) != 16:
        raise ValueError("The phone sent an incomplete notification key. Try again.")
    init()
    crm.q("INSERT OR REPLACE INTO push_subs(endpoint,p256dh,auth,device,created_at) VALUES(?,?,?,?,?)",
          (ep, keys["p256dh"], keys["auth"], device[:60], crm.now()), commit=True)


def unsubscribe(endpoint):
    init()
    crm.q("DELETE FROM push_subs WHERE endpoint=?", (endpoint,), commit=True)


def status():
    init()
    return {"ready": ready(), "devices": crm.q("SELECT device, created_at, last_ok, last_error FROM push_subs")}


def send_now(title, body, url="#whatsapp", tag="", ttl=86400):
    """Returns how many phones accepted it."""
    if not ready():
        return 0
    init()
    data = json.dumps({"title": title[:80], "body": (body or "")[:300], "url": url, "tag": tag}).encode()
    n = 0
    for s in crm.q("SELECT * FROM push_subs"):
        try:
            req = urllib.request.Request(s["endpoint"], data=encrypt(data, s["p256dh"], s["auth"]), method="POST", headers={
                "Authorization": _vapid(s["endpoint"]), "Content-Encoding": "aes128gcm", "TTL": str(ttl),
                "Urgency": "high", "Content-Type": "application/octet-stream"})
            with urllib.request.urlopen(req, timeout=20):
                pass
            n += 1
            crm.q("UPDATE push_subs SET last_ok=?, last_error='' WHERE endpoint=?", (crm.now(), s["endpoint"]), commit=True)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):   # notifications were turned off on that phone
                unsubscribe(s["endpoint"])
            else:
                crm.q("UPDATE push_subs SET last_error=? WHERE endpoint=?",
                      ("%s: %s" % (e.code, e.read().decode("utf-8", "ignore")[:150]), s["endpoint"]), commit=True)
        except Exception as e:
            crm.q("UPDATE push_subs SET last_error=? WHERE endpoint=?", (str(e)[:150], s["endpoint"]), commit=True)
    return n


def notify(title, body, url="#whatsapp", tag="", ttl=86400):
    """Sends in the background so a slow push service never holds up the CRM."""
    threading.Thread(target=send_now, args=(title, body, url, tag, ttl), daemon=True).start()
