#!/bin/sh
# Deploy the nas-chrome stack on the NAS. This is the documented
# start path -- use it instead of pressing Up in Dockge.
#
# What it does:
#   1. Discovers the host's Tailscale IPv4 address (100.64.0.0/10):
#      the `tailscale` CLI if present, else discover_tailnet_ip.py.
#   2. Writes TAILNET_IP=<address> into ./.env, preserving any other
#      lines already there (VNC_PASSWORD, etc.).
#   3. Runs `docker compose up -d`.
#
# FAIL CLOSED: if no tailnet address is found, this script prints a
# loud error and does NOT start the stack. CDP is unauthenticated;
# it is never published on a wildcard address by this script. (If
# .env has no TAILNET_IP yet, compose's own default binds the
# published ports to 127.0.0.1 -- unexposed, and loopback can never
# wedge Docker's endpoint programming.)
#
# Re-run this script whenever the host's tailnet address changes,
# and after any Container Manager / Docker daemon restart that
# coincided with Tailscale being down (see README, SECURITY, for
# the residual restart-time race and its recovery -- this script
# is the recovery).
#
# Test knobs (used by the local test harness; leave unset in
# production):
#   DEPLOY_TAILNET_IP   inject a discovery result ("none" forces
#                       the fail-closed path)
#   DOCKER_COMPOSE      compose command to run (default:
#                       "docker compose")
set -eu
cd "$(dirname "$0")"

COMPOSE=${DOCKER_COMPOSE:-"docker compose"}

# --- validate an address is inside 100.64.0.0/10 -------------------
valid_tailnet_ip() {
  # $1 = candidate address. Pure sh + awk range check.
  awk -v ip="$1" 'BEGIN {
    n = split(ip, o, ".");
    if (n != 4) exit 1;
    for (i = 1; i <= 4; i++) if (o[i] !~ /^[0-9]+$/ || o[i] > 255) exit 1;
    exit !(o[1] == 100 && o[2] >= 64 && o[2] <= 127);
  }'
}

# --- 1. discover ----------------------------------------------------
IP=""
if [ "${DEPLOY_TAILNET_IP+x}" = "x" ]; then
  if [ "$DEPLOY_TAILNET_IP" != "none" ]; then
    IP=$DEPLOY_TAILNET_IP
  fi
elif command -v tailscale >/dev/null 2>&1; then
  CAND=$(tailscale ip -4 2>/dev/null | head -n 1 || true)
  if [ -n "$CAND" ] && valid_tailnet_ip "$CAND"; then
    IP=$CAND
    echo "deploy: tailscale CLI reports $IP"
  else
    echo "deploy: tailscale CLI gave no usable 100.x address; trying python discovery"
  fi
fi
if [ -z "$IP" ] && [ "${DEPLOY_TAILNET_IP+x}" != "x" ]; then
  if IP=$(python3 ./discover_tailnet_ip.py); then
    echo "deploy: discovered tailnet IP $IP"
  else
    IP=""
  fi
fi

if [ -z "$IP" ]; then
  echo "deploy: ERROR: no Tailscale IPv4 address (100.64.0.0/10) found on this host." >&2
  echo "deploy: refusing to start the stack -- CDP would have no safe address to bind." >&2
  echo "deploy: bring Tailscale up, then re-run ./deploy.sh." >&2
  exit 1
fi
if ! valid_tailnet_ip "$IP"; then
  echo "deploy: ERROR: discovered address '$IP' is not in 100.64.0.0/10; refusing to use it." >&2
  exit 1
fi

# --- 2. write .env, preserving other lines --------------------------
ENV_FILE=.env
TMP_FILE=.env.tmp.$$
if [ -f "$ENV_FILE" ]; then
  grep -v '^TAILNET_IP=' "$ENV_FILE" > "$TMP_FILE" || true
else
  : > "$TMP_FILE"
fi
echo "TAILNET_IP=$IP" >> "$TMP_FILE"
mv "$TMP_FILE" "$ENV_FILE"
echo "deploy: wrote TAILNET_IP=$IP to $ENV_FILE"

# --- 3. up ----------------------------------------------------------
# Intentionally unquoted: $COMPOSE is a command plus subcommand.
# shellcheck disable=SC2086
$COMPOSE up -d
echo "deploy: stack started with CDP/control published on $IP only."
