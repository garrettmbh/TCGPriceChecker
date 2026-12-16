# version: 2026-12-16 | 67207c36
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# gunicorn instead of `python app.py` — no debug mode, no auto-reload, and it
# can handle more than one request at a time. Match this port to whatever
# you set under the service's Networking tab in Northflank.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "--timeout", "60", "app:app"]
