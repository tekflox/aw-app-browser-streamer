# Browser Streamer image: Xvfb + kiosk Chromium + ffmpeg, driven by one
# supervisor daemon (supervisor.py). Package set, non-root user and flags follow
# the patterns of aw-app-browser's image, deliberately NOT built FROM it (that
# would import its proxy requirement, fingerprint daemon and noVNC, and pin
# this app to another app's :latest tag).
#
# Published by .github/workflows/build.yml as ghcr.io/tekflox/aw-app-browser-streamer.
FROM debian:bookworm-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends --fix-missing \
    chromium \
    xvfb \
    ffmpeg \
    pulseaudio \
    pulseaudio-utils \
    python3 \
    curl \
    procps \
    fontconfig \
    fonts-liberation \
    fonts-noto-color-emoji \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -r -g 1200 seluser && \
    useradd -r -u 1200 -g seluser -m -d /home/seluser -s /bin/bash seluser

# Xvfb's socket dir must be world-writable (1777) up front: on the workspace's
# nested rootless engine a dir the supervisor creates itself at runtime is not
# writable by the X server ("failed to bind listener", Xvfb never comes up).
RUN mkdir -p -m 1777 /tmp/.X11-unix

COPY supervisor.py /opt/streamer/supervisor.py

ENV DISPLAY=:99 \
    STREAMER_PORT=8080

USER seluser
WORKDIR /home/seluser
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

ENTRYPOINT ["python3", "-u", "/opt/streamer/supervisor.py"]
