FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ bot/
COPY skills/ skills/

RUN useradd -u 1000 -m -s /usr/sbin/nologin appuser && \
    mkdir -p /data && \
    chown -R 1000:1000 /app /data

VOLUME /data

USER 1000:1000

CMD ["python", "-m", "bot.main"]
