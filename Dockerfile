FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY registry.py registry_workbook.py web_app.py index.html ./
RUN mkdir -p /data && chown 65532:65532 /data
USER 65532:65532
EXPOSE 8765/tcp
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/health',timeout=2).close()"
ENTRYPOINT ["python", "/app/web_app.py"]
