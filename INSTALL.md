# Install guide

Pick one of the options below. All of them end the same way: open the address and the setup wizard takes you through the rest.

---

## Option A: your own computer, with Docker (easiest)

1. Install **Docker Desktop** (free): https://www.docker.com/products/docker-desktop
2. Unzip this folder and open a terminal in it.
3. Run:
   ```bash
   docker compose up -d
   ```
4. Open **http://localhost:8765**.
5. Docker counts as "another device", so the first page asks for a **setup code**. To get it, run:
   ```bash
   docker compose logs crm | grep "setup code"
   ```
   Enter the code, choose a PIN, and the setup wizard opens.

To stop it, run `docker compose down`. Your data stays in the `crm-data` Docker volume.

**Note:** the CRM only runs while your computer is on. If you want it running 24/7 (autopilots, WhatsApp replies, form leads), use a server (Option C).

## Option B: your own computer, without Docker

You need Python 3.9 or newer (macOS asks to install it the first time; Windows: https://python.org).

- **Mac:** double-click `start.command`. The first time, right-click it and choose Open.
- **Windows:** double-click `start.bat`. The first start also downloads four small add-ons (time zones, PDFs, notifications, pictures), so be online.
- **Linux:** run `./start.sh`.

Open **http://localhost:8765**. No PIN is needed on the same computer. Your data is saved in the `data/` folder.

Optional extras on Mac and Linux: `pip install pillow` (post pictures), `pip install reportlab` (PDF proposals) and `pip install cryptography` (phone notifications).

## Option C: a cheap server (VPS), always on, with HTTPS (recommended)

This costs about $5–6 a month (Hetzner, DigitalOcean, Vultr or Lightsail). Choose Ubuntu 24.04 with 1 GB RAM.

1. Buy a domain or use one you have. Add an **A record**, such as `crm.yourdomain.com`, pointing to the server's IP address.
2. Copy this folder to the server:
   ```bash
   scp -r WhiteLabelCRM root@SERVER_IP:/opt/crm
   ```
3. Log in and run the installer:
   ```bash
   ssh root@SERVER_IP
   cd /opt/crm && sudo bash install-vps.sh crm.yourdomain.com
   ```
   The installer sets up Docker, the CRM, free HTTPS (Caddy and Let's Encrypt) and a firewall. At the end it prints your **setup code**.
4. Open **https://crm.yourdomain.com**, enter the setup code, choose a PIN, and finish the wizard.

Your public form pages are then at `https://crm.yourdomain.com/f/<link>`, and the Meta webhook is at `https://crm.yourdomain.com/wa-hook`.

To update later, copy in the new files and run `docker compose up -d --build`.
To back up, run `docker compose cp crm:/data/crm_data.db ./backup.db`.

## Option D: Railway or Render (no server to manage)

Both read the `Dockerfile`, and the app switches to single-port mode by itself, so forms and webhooks share the one address.

### Railway

1. Put this folder in a **private** GitHub repo.
2. On https://railway.com, choose **New Project → Deploy from GitHub repo** and pick the repo.
3. **Add a Volume** mounted at `/data`. Without one, your data is wiped on every deploy.
4. Under **Settings → Networking**, choose **Generate Domain**.
5. Under **Variables**, add `CRM_PUBLIC_URL` and `CRM_APP_URL`, both set to the generated `https://…up.railway.app` address.
6. Under **Deploy Logs**, find the line `setup code …`, then open the address.

### Render

1. Put this folder in a **private** GitHub repo.
2. On https://render.com, choose **New → Blueprint** and pick the repo. It reads `render.yaml`, which sets up a web service plus a 1 GB disk at `/data`. The disk needs a paid instance (Starter).
3. Once it's live, set `CRM_PUBLIC_URL` and `CRM_APP_URL` to your `https://….onrender.com` address and redeploy.
4. Find the `setup code` in **Logs**, then open the address.

On free plans the app goes to sleep, and sleeping apps miss WhatsApp messages and scheduled sends. Use a paid instance.

---

## After setup: connect your channels

| Channel | Where in the CRM | What you need |
|---|---|---|
| Email | More → Settings | An email address with an **app password** (Gmail: Google Account → Security → 2-Step Verification → App passwords) |
| Booking | More → Brand & setup | Your Calendly (or other) booking link. For automatic booking detection, add a Calendly token in Settings |
| WhatsApp | More → WhatsApp connection | A Meta app with WhatsApp, a System-user token, phone number ID, WhatsApp Business Account ID and app secret. The webhook URL is `<your address>/wa-hook` |
| Instagram / Facebook | More → Instagram and Facebook | A Page token and an Instagram token from the same Meta app |
| Lead finder | More → Settings (API keys) | Free tiers of TomTom, HERE or Google Places. Turn the finder on with `docker compose --profile finder up -d` |

Everything that sends by itself can be switched on or off in **More → Automations on/off**.

## Settings you can pass as environment variables

| Variable | Default | What it does |
|---|---|---|
| `CRM_DB` | `app/crm_data.db` (`/data/crm_data.db` in Docker) | Where your data lives. Attachments, proposals and post pictures go in the same folder |
| `CRM_PORT` | `8765` | Port of the CRM |
| `CRM_HOOK_PORT` | `8766` | Port for public forms, post pictures and the Meta webhook |
| `CRM_PUBLIC_URL` | `http://localhost:8766` | The public address of the forms and webhook, used in links you share |
| `CRM_APP_URL` | `http://localhost:8765` | The address of the CRM, used in alert emails |
| `CRM_REMOTE` | `1` in Docker | Let devices other than this computer in (always with the PIN) |
| `CRM_SETUP_CODE` | random | Choose your own first-visit setup code |
| `CRM_SINGLE_PORT` | set when `PORT` exists | Serve forms and webhook on the app's port (Railway, Render) |
| `TZ` | `UTC` | Your time zone, for example `America/New_York` |

## Troubleshooting

- **"Wrong setup code".** Run `docker compose logs crm | grep "setup code"`, or open `setup_code.txt` in the data folder.
- **Forgot the PIN.** Stop the CRM and run `sqlite3 data/crm_data.db "DELETE FROM settings WHERE key IN ('access_pin_hash','session_secret')"`. Start it again, and you'll get a new setup code.
- **Emails don't send.** Use an *app password*, not your normal password. Use port 465 for SSL or 587 for STARTTLS.
- **Gmail daily limit.** About 500 a day for normal accounts. Keep the CRM's daily limit well below that, and use Email warm-up for new addresses.
