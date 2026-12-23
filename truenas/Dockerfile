# Mobile Link backup server for TrueNAS SCALE / any Docker host.
#
# Build from the repository root:
#   docker build -t homebound:1.1.0 -f truenas/Dockerfile .
#
# Debian trixie: ffmpeg 7.1 (needed for -display_rotation) with VA-API (Intel/AMD) and NVENC (NVIDIA).
FROM debian:trixie-slim

ARG DEBIAN_FRONTEND=noninteractive
RUN sed -i 's/^Components: main$/Components: main contrib non-free non-free-firmware/' \
        /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
        python3 python3-pip ca-certificates ffmpeg \
        mesa-va-drivers i965-va-driver vainfo \
 && if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
        apt-get install -y --no-install-recommends intel-media-va-driver-non-free; fi \
 && pip3 install --no-cache-dir --break-system-packages segno==1.6.6 \
 && apt-get purge -y python3-pip && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

COPY linux/homebound /opt/homebound/homebound

ENV PYTHONPATH=/opt/homebound \
    PYTHONUNBUFFERED=1 \
    HOMEBOUND_HOME=/config

# 47800/tcp phone API (HTTPS), 47801/udp LAN discovery, 47802/tcp browser admin page (HTTPS)
EXPOSE 47800/tcp 47801/udp 47802/tcp
VOLUME ["/config"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 47800), 3).close()" || exit 1

ENTRYPOINT ["python3", "-m", "homebound"]
CMD ["serve", "--web"]
