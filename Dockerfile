FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update \
    && apt-get install -y --no-install-recommends fluxbox novnc websockify x11vnc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY entrypoint.sh /usr/local/bin/entrypoint.sh

RUN useradd --create-home --uid 10001 iptv \
    && mkdir -p /data /tmp/.X11-unix \
    && chmod 1777 /tmp/.X11-unix \
    && chmod +x /usr/local/bin/entrypoint.sh \
    && chown -R iptv:iptv /data /app
USER iptv

ENV DATA_DIR=/data \
    CHROMIUM_CDP_URL=http://127.0.0.1:9222 \
    DISPLAY=:99 \
    PYTHONUNBUFFERED=1

EXPOSE 8080 6080

CMD ["/usr/local/bin/entrypoint.sh"]
