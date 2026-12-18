FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .
COPY templates/ templates/
COPY static/ static/

ENV DB_PATH=/data/echopost.db
VOLUME ["/data"]

EXPOSE 3010

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:3010/healthz', timeout=4)"

# --proxy-headers: trust X-Forwarded-Proto from the reverse proxy / tunnel (secure cookies)
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "3010", "--proxy-headers", "--forwarded-allow-ips", "*"]
