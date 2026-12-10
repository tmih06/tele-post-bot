#!/bin/sh
# Container entrypoint: optionally bring up Cloudflare WARP in proxy mode
# (loopback socks5 on 127.0.0.1:40000), then drop privileges and run the
# runner. WARP failures are non-fatal: the runner still starts and direct
# downloads (Instagram/Facebook/TikTok-via-TikWM) keep working; only
# YouTube and the WARP retry path need the proxy.
#
# Registration persists in /var/lib/cloudflare-warp (a compose volume), so
# the bot registers once, not on every start. Set WARP_ENABLED=0 to skip
# WARP entirely.
set -u

WARP_PORT="${WARP_PROXY_PORT:-40000}"

if [ "${WARP_ENABLED:-1}" != "0" ]; then
  mkdir -p /run/dbus /var/lib/cloudflare-warp
  if ! pgrep -x dbus-daemon >/dev/null 2>&1; then
    dbus-daemon --system --fork 2>/dev/null || echo "warn: dbus-daemon failed to start" >&2
  fi

  warp-svc >/tmp/warp-svc.log 2>&1 &
  echo "starting cloudflare-warp (proxy mode, loopback port ${WARP_PORT})"

  # Wait until the CLI can talk to warp-svc.
  tries=0
  until warp-cli --accept-tos status >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 30 ]; then
      echo "warn: warp-cli not ready after 60s; continuing without WARP" >&2
      break
    fi
    sleep 2
  done

  if [ "$tries" -lt 30 ]; then
    # Register once; the volume keeps the registration across restarts.
    if ! warp-cli --accept-tos registration show >/dev/null 2>&1; then
      warp-cli --accept-tos registration new >/dev/null 2>&1 \
        || echo "warn: warp registration failed (continuing)" >&2
    fi
    warp-cli --accept-tos mode proxy >/dev/null 2>&1 || true
    warp-cli --accept-tos proxy port "$WARP_PORT" >/dev/null 2>&1 || true
    warp-cli --accept-tos connect >/dev/null 2>&1 || true

    tries=0
    until warp-cli --accept-tos status 2>/dev/null | grep -qi connected; do
      tries=$((tries + 1))
      if [ "$tries" -ge 30 ]; then
        echo "warn: WARP did not connect after 60s; continuing (YouTube may fail)" >&2
        break
      fi
      sleep 2
    done
    if [ "$tries" -lt 30 ]; then
      echo "cloudflare-warp connected (proxy 127.0.0.1:${WARP_PORT})"
    fi
  fi
fi

# The services above need root; the runner itself does not.
exec runuser -u runner -- python -m runner.main
