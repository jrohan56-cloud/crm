"""Free email verifier (no API, no account).

Checks, in order:
  1. format        - looks like a real address
  2. disposable    - throwaway inbox services (mailinator etc.)
  3. domain        - the domain has mail servers (MX records, via the Mac's own `dig`)
  4. mailbox       - asks the domain's mail server if the inbox exists (SMTP "RCPT TO"), then sends QUIT.
                     No email is ever sent. Also detects "accept-all" servers that say yes to everything.

Result status:
  valid    - mailbox confirmed (or a big provider like Gmail whose domain is fine; they hide mailbox checks)
  risky    - server accepts every address (can't confirm this one), or it's a role inbox on an accept-all domain
  invalid  - bad format, throwaway domain, no mail server, or the server said the mailbox doesn't exist
  unknown  - server didn't answer or asked to try later
"""
import random
import re
import smtplib
import socket
import os
import string
import shutil
import subprocess
import threading
import time

FORMAT = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
DISPOSABLE = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "temp-mail.org", "yopmail.com",
    "trashmail.com", "getnada.com", "sharklasers.com", "dispostable.com", "maildrop.cc", "throwawaymail.com",
    "fakeinbox.com", "mintemail.com", "mohmal.com", "emailondeck.com", "tempinbox.com", "spamgourmet.com",
}
# big providers don't reveal whether a mailbox exists (or block checks): trust the domain only
BIG_PROVIDERS = ("gmail.com", "googlemail.com", "yahoo.", "hotmail.", "outlook.", "live.", "msn.com", "aol.com",
                 "icloud.com", "me.com", "mac.com", "protonmail.", "proton.me", "btinternet.com", "comcast.net",
                 "att.net", "verizon.net", "sbcglobal.net", "ymail.com", "rocketmail.com")
ROLE = re.compile(r"^(info|hello|hi|contact|office|admin|sales|enquir\w*|inquir\w*|support|team|mail|studio|"
                  r"reception|bookings?|reservations?|projects?|design)@", re.I)
HELO = "mail-check.local"
# a 5xx that is about US (our IP / policy), not about the mailbox: don't call the address invalid
BLOCKED = re.compile(r"block|spamhaus|barracuda|blacklist|listed|policy|denied|reputation|"
                     r"client host|your ip|dynamic|residential|rbl|not permitted|access denied", re.I)

_mx_cache, _catchall_cache, _lock = {}, {}, threading.Lock()


def _mx_nslookup(domain):
    """The same lookup with nslookup, which Windows has built in. None = the lookup itself failed."""
    hosts = None
    try:
        r = subprocess.run(["nslookup", "-type=MX", domain], capture_output=True, text=True, errors="ignore", timeout=15)
        out = r.stdout + r.stderr
        found = re.findall(r"(?:preference\s*=\s*(\d+),\s*)?mail exchanger\s*=\s*(?:(\d+)\s+)?(\S+)", out, re.I)
        hosts = [h.rstrip(".") for _, h in sorted((int(a or b or 0), h) for a, b, h in found) if h.rstrip(".")]
        if not hosts:
            if re.search(r"timed out|no response|no servers", out, re.I):
                hosts = None
            else:
                try:   # no MX: mail goes to the domain itself if it has an address
                    socket.gethostbyname(domain)
                    hosts = [domain]
                except socket.gaierror:
                    hosts = [] if re.search(r"non-existent|nxdomain|can't find", out, re.I) else None
    except Exception:
        hosts = None
    with _lock:
        _mx_cache[domain] = hosts
    return hosts


def mx_hosts(domain):
    with _lock:
        if domain in _mx_cache:
            return _mx_cache[domain]
    hosts = []
    try:
        if not shutil.which("dig"):   # Windows
            return _mx_nslookup(domain)
        out = subprocess.run(["dig", "+short", "+time=4", "+tries=2", "MX", domain],
                             capture_output=True, text=True, timeout=15).stdout
        pairs = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit():
                pairs.append((int(parts[0]), parts[1].rstrip(".")))
        hosts = [h for _, h in sorted(pairs) if h and h != "."]
        if not hosts:  # no MX: mail goes to the domain itself if it has an address
            a = subprocess.run(["dig", "+short", "+time=4", "+tries=2", "A", domain],
                               capture_output=True, text=True, timeout=15).stdout.strip()
            if re.search(r"^\d+\.\d+\.\d+\.\d+$", a, re.M):
                hosts = [domain]
    except Exception:
        hosts = None  # lookup itself failed: can't say
    with _lock:
        _mx_cache[domain] = hosts
    return hosts


def _rcpt(host, addresses):
    """Return {address: smtp_code} from one connection, or raise."""
    codes = {}
    s = smtplib.SMTP(timeout=12)
    try:
        s.connect(host, 25)
        s.helo(HELO)
        code, _ = s.mail("")  # empty sender, like a bounce: nothing is sent
        if code >= 400:
            raise smtplib.SMTPResponseException(code, b"sender refused")
        for a in addresses:
            codes[a] = s.rcpt(a)
    finally:
        try:
            s.quit()
        except Exception:
            s.close()
    return codes


def verify(email):
    email = (email or "").strip().lower()
    res = {"email": email, "status": "unknown", "reason": ""}
    if not FORMAT.match(email):
        return dict(res, status="invalid", reason="not a valid email format")
    domain = email.split("@")[1]
    if domain in DISPOSABLE:
        return dict(res, status="invalid", reason="throwaway email service")
    hosts = mx_hosts(domain)
    if hosts is None:
        return dict(res, reason="couldn't look up the domain (check internet)")
    if not hosts:
        return dict(res, status="invalid", reason="domain has no mail server")
    if domain.startswith(BIG_PROVIDERS) or any(b in domain for b in BIG_PROVIDERS if b.endswith(".")):
        return dict(res, status="valid", reason="%s address, domain accepts mail" % domain.split(".")[0].title())
    if os.environ.get("CRM_NO_PORT25"):
        return dict(res, reason="waiting for the mailbox check from your Mac")  # Google Cloud blocks port 25
    fake = "".join(random.choice(string.ascii_lowercase) for _ in range(14)) + "@" + domain
    for host in hosts[:2]:
        try:
            codes = _rcpt(host, [email, fake])
        except (socket.timeout, OSError, smtplib.SMTPException) as ex:
            res["reason"] = "mail server didn't answer (%s)" % type(ex).__name__
            continue
        (code, msg), fake_code = codes.get(email, (0, b"")), codes.get(fake, (0, b""))[0]
        msg = msg.decode("utf-8", "ignore").lower() if isinstance(msg, bytes) else str(msg).lower()
        if code >= 500 and BLOCKED.search(msg):
            res["reason"] = ("Microsoft 365 email: domain receives mail, but Microsoft blocks mailbox checks "
                             "from home internet" if "outlook.com" in host else
                             "domain receives mail, but its server blocks mailbox checks from home internet")
            continue
        if code in (250, 251):
            if fake_code in (250, 251):
                return dict(res, status="risky", reason="server accepts any address (accept-all), can't confirm"
                            + ("; shared inbox like info@" if ROLE.match(email) else ""))
            return dict(res, status="valid", reason="mailbox exists")
        if code in (550, 551, 553, 554, 511):
            return dict(res, status="invalid", reason="mail server says this mailbox doesn't exist")
        if 400 <= code < 500:
            return dict(res, reason="server asked to try later (greylisting)")
        res["reason"] = "unexpected server reply %s" % code
    return res


if __name__ == "__main__":
    import sys
    for e in sys.argv[1:]:
        print(verify(e))
        time.sleep(0.5)
