#!/usr/bin/env bash
# One-command install on a fresh Ubuntu 22.04/24.04 VPS (DigitalOcean, Hetzner, Vultr, Lightsail... 1 GB RAM is enough).
#
#   Upload this folder, then:   sudo bash install-vps.sh crm.yourdomain.com
#
# Point an A record for that domain at the server's IP first. You get:
#   https://crm.yourdomain.com          -> your CRM (setup code, then your PIN)
#   https://crm.yourdomain.com/f/<link> -> your public forms and landing pages
set -euo pipefail
DOMAIN="${1:-}"
if [ -z "$DOMAIN" ]; then echo "Usage: sudo bash install-vps.sh crm.yourdomain.com"; exit 1; fi
if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo."; exit 1; fi
cd "$(dirname "$0")"

echo "==> Installing Docker and Caddy"
apt-get update -qq
apt-get install -y -qq ca-certificates curl debian-keyring debian-archive-keyring apt-transport-https gnupg >/dev/null
if ! command -v docker >/dev/null; then curl -fsSL https://get.docker.com | sh >/dev/null; fi
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq && apt-get install -y -qq caddy >/dev/null
fi

echo "==> Starting the CRM"
cat > .env <<ENV
CRM_PUBLIC_URL=https://$DOMAIN
CRM_APP_URL=https://$DOMAIN
TZ=$(cat /etc/timezone 2>/dev/null || echo UTC)
ENV
# only Caddy (on this machine) talks to the containers
sed -i 's/- "8765:8765"/- "127.0.0.1:8765:8765"/; s/- "8766:8766"/- "127.0.0.1:8766:8766"/' docker-compose.yml
docker compose up -d --build

echo "==> HTTPS for $DOMAIN"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    encode gzip
    @public path /f/* /m/* /wa-hook
    reverse_proxy @public 127.0.0.1:8766
    reverse_proxy 127.0.0.1:8765
}
CADDY
systemctl reload caddy || systemctl restart caddy

if command -v ufw >/dev/null; then ufw allow 22/tcp >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; ufw --force enable >/dev/null; fi

sleep 5
CODE=$(docker compose exec -T crm cat /data/setup_code.txt 2>/dev/null || true)
echo
echo "Done. Open https://$DOMAIN"
echo "Your one-time setup code: ${CODE:-run: docker compose logs crm | grep 'setup code'}"
echo "Turn on the 24/7 lead finder later with:  docker compose --profile finder up -d"
