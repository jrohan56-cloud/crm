#!/bin/sh
# crm         -> the CRM (app on $CRM_PORT, public forms + webhooks on 8766)
# prospector  -> the 24/7 lead finder (optional, needs your map/search API keys in Settings)
set -e
# Railway, Render and similar give one port in $PORT: serve forms and webhooks on it too.
if [ -n "$PORT" ]; then
  export CRM_PORT="$PORT" CRM_SINGLE_PORT=1
fi
case "$1" in
  crm)        exec python3 /app/crm.py ;;
  prospector) exec python3 /app/prospector.py ;;
  *)          exec "$@" ;;
esac
