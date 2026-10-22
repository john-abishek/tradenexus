# TradeNexus live service for any Docker host (Fly.io, Railway, Render, a VPS).
# See docs/CLOUD.md. Secrets come from the host's environment settings, never
# from this image.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TRADENEXUS_HOST=0.0.0.0 \
    PORT=8765 \
    TRADENEXUS_STATE_PATH=/data/state.json

WORKDIR /app
COPY pyproject.toml README.md ./
COPY tradenexus ./tradenexus
RUN pip install -e .
COPY dashboard/public ./dashboard/public
COPY custom_strategies ./custom_strategies

# Run as an unprivileged user; /data holds the bot's memory (mount a volume there).
RUN useradd --create-home --uid 10001 bot && mkdir -p /data && chown bot /data
USER bot
VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8765'), timeout=4)"

CMD ["python", "-m", "tradenexus", "serve", "--no-browser"]
