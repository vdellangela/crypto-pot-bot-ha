FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    POT_BOT_DB=/data/pot.db \
    POT_BOT_INGRESS=1 \
    POT_BOT_PORT=8000

# Application code only. The local database/data directory is NEVER copied
# into the image (.dockerignore); pot.db lives in the add-on /data volume.
COPY app.py bot_engine.py market.py news.py ./
COPY static ./static
COPY run.sh /run.sh
RUN chmod +x /run.sh && mkdir -p /data

EXPOSE 8000
CMD ["/run.sh"]
