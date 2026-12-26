"""Lead's local time, so messages go out in their working hours (Mon-Fri), not yours."""
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET, CT, MT, PT = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"
STATE = {}
for tz, st in ((ET, "NY NJ CT MA RI NH VT ME PA DE MD DC VA WV NC SC GA FL OH MI IN KY"),
               (CT, "IL WI MN IA MO AR LA MS AL TN TX OK KS NE SD ND"),
               (MT, "CO UT NM WY MT ID"), (PT, "CA NV OR WA")):
    for x in st.split():
        STATE[x] = tz
STATE["AZ"] = "America/Phoenix"
CITY = {CT: "chicago austin dallas houston nashville garland round rock san antonio fort worth",
        MT: "denver salt lake utah centennial arvada millcreek greenwood village westminster boulder",
        PT: "los angeles san diego san jose las vegas seattle beverly hills el segundo sacramento bellevue burbank "
            "whittier tijuana san francisco portland orange county california santa",
        "America/Phoenix": "phoenix scottsdale tempe mesa gilbert chandler"}


def tz_of(lead):
    city, addr = (lead.get("city") or ""), (lead.get("address") or "")
    both = city + " " + addr
    if re.search(r"singapore", both, re.I):
        return "Asia/Singapore"
    if re.search(r"\bUK\b|united kingdom|england|scotland|wales", both, re.I):
        return "Europe/London"
    if re.search(r"\b(UAE|United Arab Emirates|Dubai|Abu Dhabi)\b", both, re.I):
        return "Asia/Dubai"
    if re.search(r"\baustralia\b", both, re.I):
        for rx, tz in ((r"\bperth\b|\bWA\b|western australia", "Australia/Perth"), (r"\badelaide\b|\bSA\b|south australia", "Australia/Adelaide"),
                       (r"brisbane|gold coast|sunshine coast|\bQLD\b|queensland", "Australia/Brisbane"), (r"\bdarwin\b|\bNT\b", "Australia/Darwin")):
            if re.search(rx, both, re.I):
                return tz
        return "Australia/Sydney"
    if re.search(r"\bindia\b", both, re.I):
        return "Asia/Kolkata"
    m = re.search(r"\b([A-Z]{2})\s+\d{5}\b", addr) or re.search(r",\s*([A-Z]{2})\b(?!\w)", city)
    if m and m.group(1) in STATE:
        return STATE[m.group(1)]
    c = city.split(",")[0].strip().lower()
    if c:
        for tz, names in CITY.items():
            if c in names:
                return tz
    return ET


def region(lead):
    tz = tz_of(lead)
    return "US" if tz.startswith("America") else tz


def open_now(lead, start=8, end=17, at=None):
    t = (at or datetime.now(timezone.utc)).astimezone(ZoneInfo(tz_of(lead)))
    return t.weekday() < 5 and start <= t.hour < end
