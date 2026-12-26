# Your own outreach CRM

> **Starts empty.** This repo holds only the program: no leads, messages, keys or passwords.

**Download it to a computer**

1. Click the green **Code** button → **Download ZIP**, then unzip it.
2. Windows: install Python from [python.org](https://www.python.org/downloads/) (tick **Add python.exe to PATH**), then double-click `start.bat`. Mac: open Terminal, type `bash ` (with a space), drag `start.command` into the window and press Enter.
3. The CRM opens in your browser. Fill in the short setup.

**Important:** do not connect the same email, WhatsApp or Meta keys to two running copies. Both would send, and people would get every message twice.

A complete sales CRM you run yourself and put your own name on. You own the data and there's no monthly fee per seat.

**What's inside**

- **Leads and pipeline.** Import, find, tag and move leads through New → Contacted → Replied → Meeting → Proposal → Won.
- **One inbox** for email, WhatsApp, Instagram and Facebook.
- **WhatsApp chat** through the official Cloud API, with files, reactions, quick replies and a booking form inside WhatsApp.
- **Workflows.** "When a form is filled in / a lead replies / a call is booked, do these steps."
- **Forms & pages.** Public landing pages whose answers land in the CRM as leads.
- **Post scheduler** for Instagram and Facebook, with a calendar.
- **Automations on/off.** Every automatic send can be switched on or off from one screen.
- **Email autopilot and warm-up**, with daily limits and spam guards.
- **Booking.** Calendly links, reminders and no-show follow-up.
- **Lead finder**, which runs 24/7 (optional and needs your own map/search API keys).
- **Results dashboard**: what brings replies, calls and clients.
- **Proposals as PDF**, filled in from the lead.

Plain Python, one file database (SQLite), no build step.

## Start in 2 minutes

| Where | How |
|---|---|
| Your computer (Docker) | `docker compose up -d`, then open http://localhost:8765 |
| Your computer (no Docker) | Mac: double-click `start.command` · Windows: `start.bat` · Linux: `./start.sh` |
| A $5–6/month server | `sudo bash install-vps.sh crm.yourdomain.com` |
| Railway / Render | see [INSTALL.md](INSTALL.md) |

The first time you open it, a **4-step setup** asks for your business name, colours and logo, the email you send from, and (optionally) your WhatsApp/Meta keys. You can change all of it later under **More → Brand & setup**.

Full guide: **[INSTALL.md](INSTALL.md)**.

## Your brand, in one place

Everything that makes it yours is a setting, not code:

| Setting | Used for |
|---|---|
| App name, short name | Header, browser tab, phone home-screen app |
| Main and second colour, logo | Buttons, highlights, the app icon in the header |
| Your name | Signs every message ("…Talk soon, Sam") |
| Business name, email, website | Proposals |
| Booking link | Every message that offers a call |
| One sentence of proof | The answer when someone asks "any results?" |
| Proposal numbers and case studies | The Results page of PDF proposals (left out if empty) |
| WhatsApp number | "Message me on WhatsApp" links |

Message texts use placeholders such as `[[OWNER]]`, `[[BOOK]]` and `[[PROOF]]`, which are filled in from these settings right before anything is shown or sent.

## Safety

- The CRM is protected by a PIN. On a server, the first visit also needs a one-time setup code that is printed in the server log.
- Only form pages (`/f/...`), post pictures (`/m/...`) and the signed Meta webhook are public.
- Nothing can send until you connect an email or WhatsApp account. Every automation can be switched on or off in **More → Automations on/off**.
- Your keys and passwords are stored only in your own database file (`data/crm_data.db`). Back that file up.
