FROM caddy:2.11.9-alpine AS caddy
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 XDG_DATA_HOME=/data/tls-data XDG_CONFIG_HOME=/data/tls-config
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY --from=caddy /usr/bin/caddy /usr/bin/caddy
COPY registry.py registry_workbook.py phones.py polite_http.py company_sites.py tender_pilot.py tender_evidence.py tender_rss.py web_app.py index.html start.py Caddyfile ./
COPY snapshot/minkult-registry.json.gz snapshot/tender-pilot.json snapshot/tender-contract-search.json snapshot/tender-feed.json ./snapshot/
RUN mkdir -p /data && chown 65532:65532 /data
USER 65532:65532
EXPOSE 80/tcp 443/tcp 8765/tcp
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/health',timeout=2).close()"
ENTRYPOINT ["python", "/app/start.py"]
