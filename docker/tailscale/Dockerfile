FROM debian:trixie-slim

ARG TARGETARCH
ARG VERSION
ARG BUILD_DATE
ARG SOURCE_URL

LABEL org.opencontainers.image.title="tailscale" \
      org.opencontainers.image.description="Tailscale client ${VERSION} on Debian" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.url="https://tailscale.com"

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates \
      coreutils \
      iproute2 \
      iptables \
      procps \
 && rm -rf /var/lib/apt/lists/*

COPY rootfs/${TARGETARCH}/ /
