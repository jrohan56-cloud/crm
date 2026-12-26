#!/usr/bin/env python3
"""Builds a client proposal PDF for a lead in the Proposal stage (Meta ads lead generation, monthly fee).

Each lead's proposal details (price, ad budget, areas, goals ...) are kept in the `proposals` table and edited on the
CRM's Proposals page. Anything left blank falls back to sensible defaults for the lead's industry.

  python3 proposal.py LEAD_ID [out.pdf]     -> writes the PDF (default: proposals/<company>-proposal.pdf)
"""
import json
import os
import re
import sqlite3
import sys
from datetime import date, timedelta

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, NextPageTemplate, PageBreak, PageTemplate,
                                Paragraph, Spacer, Table, TableStyle)

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.dirname(os.environ.get("CRM_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm_data.db"))  # your data folder
DB = os.environ.get("CRM_DB") or os.path.join(HERE, "crm_data.db")
OUT_DIR = os.path.join(DATA, "proposals")
import brand  # noqa: E402
B = brand.get()
CAL = B["booking_link"]
ME = {"name": B["owner_name"] or B["business_name"] or B["brand_name"], "title": B["service"],
      "email": B["business_email"], "site": B.get("website") or ""}

W, H = letter
M = 54
NAVY = colors.HexColor("#1F2A36"); GOLD = colors.HexColor("#B08D57"); DARK2 = colors.HexColor("#2A3847")
SAND = colors.HexColor("#F4EFE7"); INK = colors.HexColor("#2B2B2B"); MUTED = colors.HexColor("#6B6B6B")
LIGHT = colors.HexColor("#C9D1DA"); LINE = colors.HexColor("#E3DCCF")

# ------------------------------------------------------------------ industry defaults
INDUSTRY = {
    "interior": dict(
        outcome="booked design consultations", buyer="homeowners planning a design project",
        unit="consultation",
        questions=["What kind of project is it? (new build, remodel, full furnishing, single room)",
                   "Where is the home?", "When do you want to start?",
                   "What is your rough investment range for the project?", "Best phone and email to reach you"],
        creative="your finished projects: real rooms, real finishes and before/after reveals, as photos, "
                 "carousels and short video walk-throughs",
        goals=["A steady, predictable flow of design consultations from Facebook and Instagram",
               "Only serious homeowners with real budgets, not browsers",
               "Clear numbers every month: leads, consultations booked and cost per lead"]),
    "outdoor": dict(
        outcome="booked on-site estimates", buyer="homeowners planning an outdoor project",
        unit="estimate",
        questions=["What are you planning? (patio, pergola, outdoor kitchen, deck, landscaping)",
                   "Where is the property, and do you own it?", "When do you want it finished?",
                   "What is your rough budget?", "Best phone and email to reach you"],
        creative="your finished backyards and before/after transformations, as photos, carousels and short videos",
        goals=["More booked on-site estimates from homeowners in your service area",
               "Fewer tyre-kickers: leads that have a budget and a timeline",
               "Clear numbers every month: leads, estimates booked and cost per lead"]),
    "rental": dict(
        outcome="qualified property-owner enquiries", buyer="property owners looking for management or bookings",
        unit="enquiry",
        questions=["How many properties do you have, and where?", "Are they listed today? On which platforms?",
                   "What would you like help with? (full management, pricing, listing, cleaning)",
                   "When would you like to start?", "Best phone and email to reach you"],
        creative="your best listings, owner results and guest reviews, as photos, carousels and short videos",
        goals=["More owners asking about your management service",
               "Owners with properties in the areas you cover",
               "Clear numbers every month: enquiries, calls booked and cost per enquiry"]),
    "realestate": dict(
        outcome="qualified buyer and seller appointments", buyer="people planning to buy or sell a home",
        unit="appointment",
        questions=["Are you looking to buy, sell, or both?", "Which area?", "What is your price range?",
                   "When are you planning to move?", "Are you working with an agent already?",
                   "Best phone and email to reach you"],
        creative="your listings, sold results and local market videos, as photos, carousels and short videos",
        goals=["A steady flow of buyer and seller leads from Facebook and Instagram",
               "Leads with a real timeline and price range",
               "Clear numbers every month: leads, appointments booked and cost per lead"]),
    "hvac": dict(
        outcome="booked inspections and estimates", buyer="homeowners who need a repair, replacement or new install",
        unit="booked job",
        questions=["What do you need? (repair, replacement, new install, inspection)", "Where is the property?",
                   "How soon do you need it done?", "Do you own the home?", "Best phone and email to reach you"],
        creative="your crews at work, finished jobs, seasonal offers and customer reviews, as photos and short videos",
        goals=["More booked inspections and estimates, especially in your busy seasons",
               "Homeowners in your service area who need the work soon",
               "Clear numbers every month: leads, jobs booked and cost per lead"]),
}


def industry_of(category):
    c = (category or "").lower()
    for key, words in (("interior", ("interior", "design")), ("outdoor", ("outdoor", "landscap", "patio", "pool")),
                       ("rental", ("airbnb", "rental", "vacation", "short-term")),
                       ("hvac", ("hvac", "roof", "heating", "plumb")), ("realestate", ("real estate", "realt", "property"))):
        if any(w in c for w in words):
            return INDUSTRY[key]
    return INDUSTRY["interior"]


# ------------------------------------------------------------------ data
FIELDS = ("price", "ad_budget", "areas", "goals", "lead_target", "contact", "company", "notes")


def db():
    c = sqlite3.connect(DB, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS proposals (
        lead_id INTEGER PRIMARY KEY, price TEXT DEFAULT '1000', ad_budget TEXT DEFAULT '', areas TEXT DEFAULT '',
        goals TEXT DEFAULT '', lead_target TEXT DEFAULT '', contact TEXT DEFAULT '', company TEXT DEFAULT '',
        notes TEXT DEFAULT '', status TEXT DEFAULT 'draft', sent_at TEXT DEFAULT '', sent_to TEXT DEFAULT '',
        updated_at TEXT DEFAULT '')""")
    return c


def first_name(name):
    name = re.sub(r"\(.*?\)", "", name or "").strip()
    return name.split()[0] if name else ""


def clean_company(company):
    return re.split(r"\s+[-|–]\s+", company or "")[0].strip()


def details(lead, row):
    """Merge the saved proposal fields with defaults for this lead."""
    row = dict(row or {})
    ind = industry_of(lead.get("category"))
    price = re.sub(r"[^\d.]", "", str(row.get("price") or "1000")) or "1000"
    price_n = float(price)
    lines = lambda t: [x.strip(" -•\t") for x in re.split(r"[\n;]+", t or "") if x.strip(" -•\t")]
    return dict(
        ind=ind,
        contact=(row.get("contact") or first_name(lead.get("name")) or "there").strip(),
        company=(row.get("company") or clean_company(lead.get("company")) or lead.get("name") or "your business").strip(),
        city=(lead.get("city") or "").strip(),
        price=("$%s" % format(int(price_n), ",")) if price_n == int(price_n) else "$%.2f" % price_n,
        ad_budget=(row.get("ad_budget") or "$1,500 – $3,000 per month").strip(),
        areas=lines(row.get("areas")),
        goals=lines(row.get("goals")) or ind["goals"],
        lead_target=(row.get("lead_target") or "").strip(),
        notes=(row.get("notes") or "").strip(),
    )


# ------------------------------------------------------------------ styles
def S(name, **kw):
    base = dict(fontName="Helvetica", fontSize=10.5, leading=15, textColor=INK, alignment=TA_LEFT)
    base.update(kw)
    return ParagraphStyle(name, **base)


BODY = S("body")
SMALL = S("small", fontSize=9, leading=12.5, textColor=MUTED)
KICK = S("kick", fontName="Helvetica-Bold", fontSize=9, leading=12, textColor=GOLD, spaceAfter=4)
H1 = S("h1", fontName="Helvetica-Bold", fontSize=24, leading=29, textColor=NAVY, spaceAfter=10)
H2 = S("h2", fontName="Helvetica-Bold", fontSize=13.5, leading=18, textColor=NAVY, spaceBefore=12, spaceAfter=5)
LEAD = S("lead", fontSize=12, leading=17.5, textColor=INK, spaceAfter=8)
BUL = S("bul", leftIndent=14, bulletIndent=2, spaceAfter=3)
CELL = S("cell", fontSize=10, leading=14)
CELLB = S("cellb", fontName="Helvetica-Bold", fontSize=10, leading=14, textColor=NAVY)
WHITE = S("white", textColor=colors.white)


def bullets(items, style=BUL, mark="•"):
    return [Paragraph(t, style, bulletText=mark) for t in items]


def section(kick, title):
    return [Paragraph(kick.upper(), KICK), Paragraph(title, H1)]


def box(flowables, bg=SAND, bar=GOLD, pad=14, width=W - 2 * M):
    t = Table([[flowables]], colWidths=[width])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), bg), ("LINEBEFORE", (0, 0), (0, -1), 3, bar),
                           ("LEFTPADDING", (0, 0), (-1, -1), pad), ("RIGHTPADDING", (0, 0), (-1, -1), pad),
                           ("TOPPADDING", (0, 0), (-1, -1), pad - 2), ("BOTTOMPADDING", (0, 0), (-1, -1), pad)]))
    return t


def grid(rows, widths, head=True, zebra=True):
    t = Table(rows, colWidths=widths, repeatRows=1 if head else 0)
    st = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 9),
          ("RIGHTPADDING", (0, 0), (-1, -1), 9), ("TOPPADDING", (0, 0), (-1, -1), 7),
          ("BOTTOMPADDING", (0, 0), (-1, -1), 7), ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE)]
    if head:
        st += [("BACKGROUND", (0, 0), (-1, 0), NAVY)]
    if zebra:
        st += [("BACKGROUND", (0, r), (-1, r), SAND) for r in range(2 if head else 1, len(rows), 2)]
    t.setStyle(TableStyle(st))
    return t


def hcell(t):
    return Paragraph(t, S("hc", fontName="Helvetica-Bold", fontSize=9.5, leading=13, textColor=colors.white))


# ------------------------------------------------------------------ build
def _brand():
    global B, CAL, ME
    B = brand.get()
    CAL = B["booking_link"]
    ME = {"name": B["owner_name"] or B["business_name"] or B["brand_name"], "title": B["service"],
          "email": B["business_email"], "site": B.get("website") or ""}


def build(lead, row, out):
    _brand()
    d = details(lead, row)
    ind = d["ind"]
    today = date.today()
    valid = today + timedelta(days=14)
    co, who = d["company"], d["contact"]
    where = ", ".join(d["areas"]) if d["areas"] else (d["city"] or "your service area")
    target = d["lead_target"] or ("set together at kickoff, once the ad budget is final (example: at $2,000 a "
                                  "month in ads, a typical starting target is 25 to 40 qualified leads)")

    def on_cover(c, doc):
        c.saveState()
        c.setFillColor(NAVY); c.rect(0, 0, W, H, fill=1, stroke=0)
        c.setFillColor(GOLD); c.rect(M, H - 70, 46, 3, fill=1, stroke=0)
        c.setFont("Helvetica-Bold", 10); c.drawString(M, H - 90, "PROPOSAL")
        c.setFillColor(LIGHT); c.setFont("Helvetica", 9)
        c.drawString(M, 40, "%s  ·  %s  ·  %s" % (ME["name"], ME["email"], ME["site"]))
        c.drawString(M, 56, "Prepared %s  ·  Valid until %s" % ("%d %s" % (today.day, today.strftime("%B %Y")),
                                                                          "%d %s" % (valid.day, valid.strftime("%B %Y"))))
        c.restoreState()

    def on_page(c, doc):
        c.saveState()
        c.setFillColor(GOLD); c.rect(M, H - 38, 30, 2.5, fill=1, stroke=0)
        c.setFillColor(MUTED); c.setFont("Helvetica", 8.5)
        c.drawRightString(W - M, H - 40, "Proposal for %s" % co)
        c.setStrokeColor(LINE); c.line(M, 46, W - M, 46)
        c.drawString(M, 32, "%s  ·  %s  ·  %s" % (ME["name"], ME["email"], ME["site"]))
        c.drawRightString(W - M, 32, "Page %d" % doc.page)
        c.restoreState()

    doc = BaseDocTemplate(out, pagesize=letter, leftMargin=M, rightMargin=M, topMargin=62, bottomMargin=62,
                          title="Proposal for %s" % co, author=ME["name"],
                          subject="Meta ads lead generation proposal")
    fr = Frame(M, 62, W - 2 * M, H - 124, id="f", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    cover_fr = Frame(M, 70, W - 2 * M, H - 190, id="c", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate("cover", [cover_fr], onPage=on_cover),
                          PageTemplate("body", [fr], onPage=on_page)])
    st = []

    # ---- 1. cover
    st += [Paragraph("Meta ads that bring %s %s" % (co, ind["outcome"]),
                     S("ct", fontName="Helvetica-Bold", fontSize=34, leading=40, textColor=colors.white)),
           Spacer(1, 16),
           Paragraph("A done-for-you Facebook and Instagram lead system for %s in %s. Prepared for %s at %s."
                     % (ind["buyer"], where, who, co), S("cl", fontSize=14, leading=20, textColor=LIGHT)),
           Spacer(1, 34)]
    tiles = [("%s" % d["price"], "per month", "management fee"),
             ("$0", "setup fee", "setup is included"),
             ("30 days", "lead guarantee", "hit the target or no fee")]
    cells = [[Paragraph(n, S("tn", fontName="Helvetica-Bold", fontSize=26, leading=30, textColor=GOLD)),
              Paragraph(l, S("tl", fontName="Helvetica-Bold", fontSize=10.5, leading=14, textColor=colors.white)),
              Paragraph(s, S("ts", fontSize=9, leading=12, textColor=LIGHT))] for n, l, s in tiles]
    tw = (W - 2 * M - 24) / 3
    t = Table([cells], colWidths=[tw] * 3)
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), DARK2), ("LINEABOVE", (0, 0), (-1, 0), 3, GOLD),
                           ("LEFTPADDING", (0, 0), (-1, -1), 16), ("TOPPADDING", (0, 0), (-1, -1), 16),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 18), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    st += [t, Spacer(1, 40),
           Paragraph("INSIDE", S("in", fontName="Helvetica-Bold", fontSize=10, textColor=GOLD, spaceAfter=8))]
    for i, item in enumerate(["Your goals", "The plan", "What's included", "Timeline: the first 30 days",
                              "Investment and the guarantee", "Results I've delivered",
                              "What I need from you, terms and next steps"], 1):
        st.append(Paragraph("%d.&nbsp;&nbsp;%s" % (i, item), S("ii", fontSize=12, leading=21, textColor=colors.white)))
    st += [NextPageTemplate("body"), PageBreak()]

    # ---- 2. goals
    st += section("1 · Your goals", "What %s wants from this" % co)
    st.append(Paragraph("Hi %s, thank you for your time. Here is what I understood about %s and what this "
                        "proposal is built to deliver." % (who, co), LEAD))
    st.append(Paragraph("Your goals", H2))
    st += bullets(d["goals"])
    if d["notes"]:
        st += [Paragraph("What I heard from you", H2), Paragraph(d["notes"].replace("\n", "<br/>"), BODY)]
    st.append(Paragraph("What success looks like", H2))
    st.append(grid([[hcell("Measure"), hcell("What we track")],
                    [Paragraph("Qualified leads", CELLB), Paragraph("People in %s who answer the qualifying "
                     "questions the way you want. This is the number the guarantee is based on." % where, CELL)],
                    [Paragraph("%s%s booked" % (ind["unit"][0].upper(), ind["unit"][1:] + "s"), CELLB),
                     Paragraph("How many of those leads book a %s with your team." % ind["unit"], CELL)],
                    [Paragraph("Cost per qualified lead", CELLB),
                     Paragraph("Ad spend divided by qualified leads, tracked by area and by ad.", CELL)],
                    [Paragraph("Signed projects", CELLB),
                     Paragraph("You tell me which leads became clients, so the budget moves to the ads and areas "
                               "that bring real revenue, not just form fills.", CELL)]],
                   [150, W - 2 * M - 150]))

    # ---- 3. plan
    st += [PageBreak()] + section("2 · The plan", "A lead system, not just ads")
    st.append(Paragraph("Ads alone don't book %ss. The system below finds the right people, filters out the "
                        "wrong ones, and gets serious leads into your calendar while they're still interested."
                        % ind["unit"], LEAD))
    steps = [("1", "Ads that reach the right people",
              "Facebook and Instagram ads shown to %s in %s. The ads use %s." % (ind["buyer"], where, ind["creative"])),
             ("2", "An instant form that qualifies",
              "People enquire without leaving Facebook or Instagram. The form asks the questions below, so you "
              "only spend time on serious leads."),
             ("3", "Fast follow-up",
              "Every new lead gets an instant email (and text, if you'd like) with your booking link, and your team "
              "is notified straight away. Leads contacted in the first 5 minutes are far more likely to book."),
             ("4", "Optimise toward booked %ss" % ind["unit"],
              "Each week I move budget to the ads, audiences and areas that produce qualified leads at the lowest "
              "cost, and pause what doesn't work.")]
    rows = [[Paragraph(n, S("sn", fontName="Helvetica-Bold", fontSize=18, leading=22, textColor=GOLD)),
             [Paragraph(t, CELLB), Spacer(1, 2), Paragraph(x, CELL)]] for n, t, x in steps]
    st.append(grid(rows, [34, W - 2 * M - 34], head=False))
    if d["areas"]:
        st.append(Paragraph("Split by area", H2))
        st.append(Paragraph("Each area gets its own ad set and budget, so we can see which one books %ss at the "
                            "best cost and move money there:" % ind["unit"], BODY))
        st += bullets(d["areas"])
    st.append(Paragraph("The qualifying questions", H2))
    st.append(Paragraph("A starting list. We'll finalise the wording together before launch.", SMALL))
    st += [Paragraph(q, BUL, bulletText="%d." % i) for i, q in enumerate(ind["questions"], 1)]

    # ---- 4. included
    st += [PageBreak()] + section("3 · What's included", "Everything for %s" % d["price"] + " a month")
    inc = [("Strategy", "Audience plan, offer angle, area split and budget plan, built around cost per qualified lead."),
           ("Account and tracking setup", "Business Manager check, Meta Pixel and Conversions API, lead form "
            "tracking and UTMs, so every lead is attributed to the ad that brought it."),
           ("Ad creatives", "4 to 6 new ads every month: static images, carousels and short videos made from your "
            "photos and project footage, with copy written and tested by me. Video editing is done by my team."),
           ("Campaigns and lead forms", "All campaigns, ad sets and instant forms built and launched, including the "
            "qualifying questions and a thank-you screen with your booking link."),
           ("Lead follow-up", "Leads sent to your inbox or CRM in real time, plus an automatic first reply with your "
            "booking link. I can connect it to the tools you already use."),
           ("Daily monitoring and weekly optimisation", "Budgets, audiences and ads adjusted every week; poor "
            "performers paused; winners scaled."),
           ("Reporting", "A short weekly update by email and a monthly report: spend, leads, cost per lead, "
            "%ss booked, by area and by ad, straight from Ads Manager." % ind["unit"]),
           ("Monthly review call", "30 minutes each month to go through results and plan the next month."),
           ("Direct access to me", "Email or message me any time; replies within one business day.")]
    st.append(grid([[hcell("What you get"), hcell("Details")]] +
                   [[Paragraph(a, CELLB), Paragraph(b, CELL)] for a, b in inc], [150, W - 2 * M - 150]))
    st.append(Paragraph("Not included", H2))
    st += bullets(["Ad spend: paid by you directly to Meta from your own card, so you always own the account "
                   "and the data.",
                   "Paid software, if you want a new CRM or texting tool (I'll recommend low-cost options).",
                   "Photo or video shoots and website redesigns. I work with the photos and footage you have."])

    # ---- 5. timeline
    st += [PageBreak()] + section("4 · Timeline", "The first 30 days")
    tl = [("Days 1 – 3", "Kickoff", "30-minute kickoff call. You share ad account access, photos/footage and your "
           "booking link. We agree the qualified-lead definition and the 30-day target."),
          ("Days 3 – 7", "Build", "Tracking, audiences, lead forms, follow-up emails and the first set of ads. "
           "You approve everything before it goes live."),
          ("Day 7", "Launch", "Campaigns go live. Leads start coming in, usually within the first few days."),
          ("Days 8 – 21", "Test", "Different ads, audiences and areas tested side by side. You get a weekly update."),
          ("Days 22 – 30", "Scale", "Budget moved behind what produces qualified leads at the best cost."),
          ("Day 30", "Review", "Results call against the target. You decide whether to continue month to month.")]
    st.append(grid([[hcell("When"), hcell("Step"), hcell("What happens")]] +
                   [[Paragraph(a, CELLB), Paragraph(b, CELLB), Paragraph(c, CELL)] for a, b, c in tl],
                   [80, 70, W - 2 * M - 150]))
    st.append(Spacer(1, 14))
    st.append(box([Paragraph("After the first month", CELLB), Spacer(1, 3),
                   Paragraph("We keep testing new creatives every month, scale the areas that work, and add "
                             "retargeting for people who engaged but didn't enquire.", CELL)]))

    # ---- 6. investment
    st += [PageBreak()] + section("5 · Investment", "Simple, monthly, guaranteed")
    inv = [[hcell("Item"), hcell("Cost"), hcell("Notes")],
           [Paragraph("Management fee", CELLB), Paragraph("<b>%s / month</b>" % d["price"], CELL),
            Paragraph("Everything on the \"What's included\" page.", CELL)],
           [Paragraph("Setup", CELLB), Paragraph("<b>$0</b>", CELL),
            Paragraph("Tracking, forms, follow-up and first ads are included.", CELL)],
           [Paragraph("Ad spend (paid to Meta)", CELLB), Paragraph(d["ad_budget"], CELL),
            Paragraph("My recommendation for %s. Charged by Meta to your card; you can change it any time." % where,
                      CELL)]]
    st.append(grid(inv, [150, 130, W - 2 * M - 280]))
    st.append(Spacer(1, 16))
    g = [Paragraph("THE GUARANTEE", S("gk", fontName="Helvetica-Bold", fontSize=9, textColor=GOLD)), Spacer(1, 4),
         Paragraph("Qualified leads in the first 30 days, or you don't pay my fee.",
                   S("gt", fontName="Helvetica-Bold", fontSize=15, leading=20, textColor=colors.white)),
         Spacer(1, 6),
         Paragraph("Before launch we agree what a qualified lead is and the 30-day target: %s. If I don't hit it, "
                   "I refund the first month's management fee in full." % target, S("gb", textColor=LIGHT)),
         Spacer(1, 4),
         Paragraph("Ad spend goes to Meta and isn't covered. The guarantee applies when the agreed ad budget runs for "
                   "the full 30 days, the ads I need approved are approved within 2 business days, and new leads are "
                   "followed up within 24 hours.", S("gs", fontSize=9, leading=12.5, textColor=LIGHT))]
    st.append(box(g, bg=NAVY, pad=18))
    st.append(Paragraph("Payment", H2))
    st += bullets(["The first month's fee is invoiced when you approve this proposal; work starts when it's paid.",
                   "After that, %s is invoiced on the same date each month." % d["price"],
                   "Pay by card or bank transfer (Wise, PayPal or Stripe). Prices are in US dollars.",
                   "No long contract: month to month after the first 30 days. Cancel any time with 14 days' notice."])

    # ---- 7. results (your own numbers and case studies, from More -> Brand & setup; skipped when empty)
    stats = [tuple(x.strip() for x in ln.split("|", 1)) for ln in (B.get("proof_stats") or "").splitlines() if "|" in ln][:4]
    cases = [tuple(x.strip() for x in ln.split("|", 3)) for ln in (B.get("case_studies") or "").splitlines() if ln.count("|") >= 3]
    if stats or cases:
        st += [PageBreak()] + section("6 · Results", "What I've delivered for other clients")
    if stats:
        tc = [[Paragraph(n, S("rn", fontName="Helvetica-Bold", fontSize=22, leading=26, textColor=GOLD)),
               Paragraph(l, S("rl", fontSize=9, leading=12, textColor=colors.white))] for n, l in stats]
        rt = Table([tc], colWidths=[(W - 2 * M) / len(stats)] * len(stats))
        rt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), NAVY), ("LINEBEFORE", (1, 0), (-1, -1), 0.5, DARK2),
                                ("LEFTPADDING", (0, 0), (-1, -1), 12), ("TOPPADDING", (0, 0), (-1, -1), 14),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 14), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        st += [rt, Spacer(1, 16)]
    if cases:
        st.append(grid([[hcell("Client"), hcell("What I did"), hcell("Result")]] +
                       [[[Paragraph(a, CELLB), Paragraph(b, SMALL)], Paragraph(c, CELL), Paragraph("<b>%s</b>" % r, CELL)]
                        for a, b, c, r in cases], [130, W - 2 * M - 260, 130]))
        st.append(Spacer(1, 10))
    if (stats or cases) and ME["site"]:
        st.append(Paragraph("Full case studies: %s" % ME["site"], SMALL))

    # ---- 8. needs, terms, next steps
    st += [PageBreak()] + section("7 · Next steps", "What I need, terms, and how to start")
    st.append(Paragraph("What I need from you", H2))
    st += bullets(["Partner access to your Facebook Page, Instagram account and ad account (I'll send a 2-minute "
                   "guide). If you don't have an ad account yet, I'll set one up in your name.",
                   "A payment card added to the ad account for ad spend.",
                   "Your best project photos and any video footage.",
                   "Your booking link or the calendar your team uses, and who should receive new leads.",
                   "Quick feedback on lead quality each week, so I can optimise toward the leads you want."])
    st.append(Paragraph("Terms", H2))
    st += bullets(["You own the ad account, the Page, the leads and all creatives made for you.",
                   "I never spend more than the ad budget you approve.",
                   "Your data and leads stay private and are used only for your campaigns.",
                   "Either side can end the work with 14 days' notice after the first 30 days.",
                   "This proposal is valid until %s." % "%d %s" % (valid.day, valid.strftime("%B %Y"))])
    st.append(Paragraph("How to start", H2))
    st += bullets(["Reply \"approved\" to my email (or sign below and send it back).",
                   "I send the first invoice and the access guide the same day.",
                   "We book the 30-minute kickoff call and launch within 7 days."], mark="→")
    st.append(Spacer(1, 18))
    sig = Table([[Paragraph("<b>Accepted for %s</b>" % co, CELL), Paragraph("<b>%s</b>" % ME["name"], CELL)],
                 [Paragraph("Name: ______________________________", CELL),
                  Paragraph(ME["title"], CELL)],
                 [Paragraph("Signature: __________________________", CELL),
                  Paragraph(ME["email"], CELL)],
                 [Paragraph("Date: _______________________________", CELL),
                  Paragraph("Date: %s" % "%d %s" % (today.day, today.strftime("%B %Y")), CELL)]],
                colWidths=[(W - 2 * M) / 2] * 2)
    sig.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, LINE), ("LINEBEFORE", (1, 0), (1, -1), 0.6, LINE),
                             ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                             ("LEFTPADDING", (0, 0), (-1, -1), 12)]))
    st.append(KeepTogether([sig, Spacer(1, 14),
                            box([Paragraph('Questions? Book a call: <link href="%s" color="#B08D57">%s</link>'
                                           % (CAL, CAL.replace("https://", "")), CELL)])]))
    doc.build(st)
    return out


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-") or "client"


def build_for(lead_id, out=None):
    c = db()
    lead = c.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not lead:
        raise ValueError("No lead with id %s" % lead_id)
    row = c.execute("SELECT * FROM proposals WHERE lead_id=?", (lead_id,)).fetchone()
    c.close()
    lead = dict(lead)
    d = details(lead, row)
    os.makedirs(OUT_DIR, exist_ok=True)
    out = out or os.path.join(OUT_DIR, "%s-Proposal.pdf" % safe_name(d["company"]))
    build(lead, row, out)
    return out, d


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)
    path, _ = build_for(int(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else None)
    print(path)
