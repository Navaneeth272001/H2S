#!/usr/bin/env bash
# h2s-edge updater — pull-based signed deployment for the edge Pi.
#
# Every run:
#   1. resolve the remote digest of the tracked tag on Harbor
#   2. skip if the pinned local digest already matches
#   3. verify the cosign signature of the new digest with the release public key
#   4. pull, pin the digest in the compose env, restart, healthcheck
#   5. roll back to the previous digest if the healthcheck fails
#
# The signature covers the image digest: a mutable tag cannot be abused to
# serve unsigned content, because verification happens on the resolved digest.
set -euo pipefail
export HOME="${HOME:-/root}"

REGISTRY="registry.h2splug.com/h2s"
IMAGE="h2s-collector"
TRACKED_TAG="${H2S_TRACKED_TAG:-main-latest}"
STATE_DIR="/etc/h2s-edge"
COMPOSE_FILE="${STATE_DIR}/docker-compose.pi.yml"
PIN_FILE="${STATE_DIR}/pinned-digest"
ENV_FILE="${STATE_DIR}/image.env"
PREV_PIN_FILE="${STATE_DIR}/pinned-digest.prev"
PUBKEY="${STATE_DIR}/cosign.pub"
LOG_TAG="h2s-updater"

log() { logger -t "$LOG_TAG" -s "$*"; }

# Registry credentials live in /etc/h2s-edge/registry-auth (600, root):
#   H2S_REGISTRY_USER=... / H2S_REGISTRY_PASSWORD=...
if [ -f "${STATE_DIR}/registry-auth" ]; then
  # shellcheck disable=SC1091
  . "${STATE_DIR}/registry-auth"
  # Refresh the login every run: manifest inspect, cosign and pull all read
  # root's docker config, and Harbor sessions expire.
  echo "${H2S_REGISTRY_PASSWORD}" | docker login registry.h2splug.com     -u "${H2S_REGISTRY_USER}" --password-stdin >/dev/null 2>&1     || log "WARNING: registry login failed — pulls may break"
fi

remote_digest() {
  # Resolve the digest without pulling: crane would be nicer, docker manifest
  # inspect is already there. Falls back to empty on any error.
  docker manifest inspect "${REGISTRY}/${IMAGE}:${TRACKED_TAG}" 2>/dev/null \
    | python3 -c "import sys,json;print(json.load(sys.stdin).get('config',{}).get('digest') or '')" 2>/dev/null \
    || true
}

main() {
  if [ ! -f "$PUBKEY" ]; then
    log "ERROR: release public key missing at $PUBKEY — provisioning incomplete, refusing to update"
    exit 1
  fi

  want="$(remote_digest)"
  if [ -z "$want" ]; then
    # manifest inspect gives the config digest only for single-arch; for a
    # multi-arch index we must read the index digest itself — use the tag's
    # RepoDigest after a metadata-only pull instead.
    want="$(docker buildx imagetools inspect "${REGISTRY}/${IMAGE}:${TRACKED_TAG}" 2>/dev/null | sed -n 's/^Digest:[[:space:]]*//p' | head -1 || true)"
  fi
  if [ -z "$want" ]; then
    log "registry unreachable or tag missing — keeping current version"
    exit 0
  fi

  have=""
  [ -f "$PIN_FILE" ] && have="$(cat "$PIN_FILE")"
  if [ "$have" = "$want" ]; then
    exit 0
  fi

  log "new digest available: $want (current: ${have:-none}) — verifying signature"

  if ! cosign verify --key "$PUBKEY" --insecure-ignore-tlog "${REGISTRY}/${IMAGE}@${want}" >/dev/null 2>&1; then
    log "ERROR: signature verification FAILED for ${want} — refusing to install"
    exit 1
  fi
  log "signature valid — pulling"

  if ! docker pull "${REGISTRY}/${IMAGE}@${want}" >/dev/null 2>&1; then
    log "ERROR: pull failed — keeping current version"
    exit 1
  fi

  cp -f "$PIN_FILE" "$PREV_PIN_FILE" 2>/dev/null || true
  echo "$want" > "$PIN_FILE"

  # Persist the pinned reference where compose can reload it after any
  # reboot or manual restart: the running container is always digest-bound.
  echo "H2S_COLLECTOR_IMAGE=${REGISTRY}/${IMAGE}@${want}" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  if ! docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d collector >/dev/null 2>&1; then
    rollback "compose up failed"
  fi

  # Healthcheck: container healthy within 3 minutes, else rollback.
  for _ in $(seq 1 18); do
    status="$(docker inspect -f '{{.State.Health.Status}}' h2s-collector 2>/dev/null || echo missing)"
    [ "$status" = "healthy" ] && { log "updated to ${want} — healthy"; exit 0; }
    [ "$status" = "unhealthy" ] && rollback "container unhealthy"
    sleep 10
  done
  rollback "healthcheck timeout"
}

rollback() {
  log "ROLLBACK ($1) — restoring previous digest"
  if [ -f "$PREV_PIN_FILE" ]; then
    prev="$(cat "$PREV_PIN_FILE")"
    echo "$prev" > "$PIN_FILE"
    echo "H2S_COLLECTOR_IMAGE=${REGISTRY}/${IMAGE}@${prev}" > "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d collector >/dev/null 2>&1 || true
    log "rollback applied: $prev"
  else
    log "no previous digest — manual intervention required"
  fi
  exit 1
}

main "$@"
