FROM python:3.12-slim
WORKDIR /app
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin tracker \
    && mkdir /data \
    && chown tracker:tracker /data \
    && chmod 0700 /data
COPY server.py index.html app.js style.css /app/
RUN chmod 0644 /app/server.py /app/index.html /app/app.js /app/style.css
USER tracker
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 8777
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import http.client; conn = http.client.HTTPConnection('127.0.0.1', 8777, timeout=3); conn.request('GET', '/health', headers={'Host': '127.0.0.1:8777'}); resp = conn.getresponse(); raise SystemExit(0 if resp.status == 200 else 1)"]
CMD ["python", "server.py", "--host", "0.0.0.0", "--db", "/data/cases.sqlite3"]
