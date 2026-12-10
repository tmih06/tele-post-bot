# tele-post-bot runner. Multi-arch (arm64 + amd64): TARGETARCH is provided
# by buildx for both. The image only makes outbound calls; it opens no ports.
FROM python:3.13-slim-bookworm

ARG DENO_VERSION=2.9.9
# TARGETARCH is a buildx builtin: amd64 or arm64.
ARG TARGETARCH

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      ffmpeg \
      gnupg \
      unzip \
 && rm -rf /var/lib/apt/lists/*

# Cloudflare WARP client (proxy mode on loopback; no NET_ADMIN needed).
# Used for YouTube downloads and as the retry path when a site bot-blocks
# the runner's direct IP. Registration persists in a volume (see
# entrypoint.sh); WARP_ENABLED=0 disables it entirely.
RUN curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg \
      | gpg --dearmor -o /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ bookworm main" \
      > /etc/apt/sources.list.d/cloudflare-client.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends cloudflare-warp dbus procps \
 && rm -rf /var/lib/apt/lists/*

# Deno runs the JavaScript challenges yt-dlp-ejs solves (notably YouTube).
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
      amd64) deno_arch="x86_64-unknown-linux-gnu" ;; \
      arm64) deno_arch="aarch64-unknown-linux-gnu" ;; \
      *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://dl.deno.land/release/v${DENO_VERSION}/deno-${deno_arch}.zip" -o /tmp/deno.zip; \
    unzip -q /tmp/deno.zip -d /tmp/deno-bin; \
    install -m 0755 /tmp/deno-bin/deno /usr/local/bin/deno; \
    rm -rf /tmp/deno.zip /tmp/deno-bin; \
    deno --version

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
 && yt-dlp --version \
 && python -c "import boto3, yt_dlp; print('boto3', boto3.__version__); print('yt_dlp', yt_dlp.version.__version__)"

COPY runner ./runner
COPY tests ./tests
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh

RUN useradd --uid 10001 --create-home runner \
 && mkdir -p /state /work \
 && chown -R runner:runner /app /state /work

# The entrypoint starts as root only to bring up dbus/warp-svc (and to
# register WARP once); it then drops to the unprivileged runner user via
# runuser before exec'ing the Python runner. Override entrypoints used for
# tests/probes also start as root - keep that in mind when running them.
USER root

VOLUME ["/state", "/work"]

HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=30s \
  CMD python -c "import os,sys; sys.exit(0 if os.path.exists('/tmp/runner-alive') else 1)"

ENTRYPOINT ["/app/entrypoint.sh"]
