# White-label CRM: one small container. Your data lives in the /data volume.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    CRM_DB=/data/crm_data.db \
    CRM_NO_BROWSER=1 \
    CRM_BIND=0.0.0.0 \
    CRM_HOOK_BIND=0.0.0.0 \
    CRM_REMOTE=1 \
    TZ=UTC
RUN pip install --no-cache-dir reportlab==4.2.5 cryptography==43.0.3 tzdata
WORKDIR /app
COPY app/ /app/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh && mkdir -p /data && useradd -m crm && chown -R crm /data
USER crm
VOLUME ["/data"]
EXPOSE 8765 8766
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["crm"]
