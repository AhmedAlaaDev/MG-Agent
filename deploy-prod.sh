#!/usr/bin/env bash
set -euo pipefail

EXPECTED_SHA="${1:-${BUILD_SOURCEVERSION:-}}"
if [[ ! "$EXPECTED_SHA" =~ ^[0-9a-fA-F]{40}$ ]]; then
  echo "usage: $0 <40-character Azure commit SHA>" >&2
  exit 64
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.production.yml"
ENV_FILE="/home/deploy/apps/mgopbl-extractor/.env.production"
COMPOSE_PROJECT_NAME="mgopbl-extractor-prod"
IMAGE_NAME="mgopbl-extractor"
CONTAINER_NAME="mgopbl-extractor-prod"
HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-240}"
if [[ ! "$HEALTH_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
  echo "HEALTH_TIMEOUT_SECONDS must be a positive integer" >&2
  exit 64
fi

wait_for_extractor_health() {
  local deadline=$(( $(date +%s) + HEALTH_TIMEOUT_SECONDS ))
  while (( $(date +%s) < deadline )); do
    local status
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER_NAME" 2>/dev/null || true)"
    if [[ "$status" == "healthy" ]] && extractor_configuration_is_ready; then
      return 0
    fi
    sleep 2
  done
  return 1
}

extractor_configuration_is_ready() {
  docker exec "$CONTAINER_NAME" python -c \
    'import json, urllib.request; health=json.load(urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=5)); raise SystemExit(0 if health.get("gemini_configured") and health.get("dataverse_configured") else 1)'
}

run_extractor_compose() {
  docker compose \
    --project-name "$COMPOSE_PROJECT_NAME" \
    --project-directory "$SCRIPT_DIR" \
    --file "$COMPOSE_FILE" \
    "$@"
}

restore_previous_extractor() {
  if [[ -n "$PREVIOUS_IMAGE" ]]; then
    if [[ "$PREVIOUS_IMAGE" != "$IMAGE_NAME:"* ]]; then
      echo "cannot restore unexpected previous image reference" >&2
      return 1
    fi
    IMAGE_TAG="${PREVIOUS_IMAGE#"$IMAGE_NAME:"}"
    export IMAGE_TAG
    if run_extractor_compose up --detach --no-deps extractor && wait_for_extractor_health; then
      echo "previous extractor image restored and healthy" >&2
      return 0
    fi
    echo "previous extractor image was restored but is not healthy" >&2
    return 1
  fi

  run_extractor_compose stop extractor
}

if [[ ! -f "$ENV_FILE" ]]; then
  echo "missing server-owned extractor environment file: $ENV_FILE" >&2
  exit 1
fi

for required_variable in GEMINI_API_KEY TENANT_ID CLIENT_ID CLIENT_SECRET BASE_URL AZURE_APP_API_URL; do
  if ! grep -Eq "^${required_variable}=.+$" "$ENV_FILE"; then
    echo "required setting ${required_variable} is missing from $ENV_FILE" >&2
    exit 1
  fi
done

if [[ "$(git -C "$SCRIPT_DIR" rev-parse HEAD)" != "$EXPECTED_SHA" ]]; then
  echo "checked out source does not match requested Azure commit $EXPECTED_SHA" >&2
  exit 1
fi

IMAGE_TAG="$EXPECTED_SHA"
PREVIOUS_IMAGE=""
if docker inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
  PREVIOUS_IMAGE="$(docker inspect --format '{{.Config.Image}}' "$CONTAINER_NAME")"
fi

# Validation and deployment run on the same named agent and Docker daemon.
BUILT_REVISION="$(docker image inspect \
  --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' \
  "$IMAGE_NAME:$IMAGE_TAG" 2>/dev/null || true)"
if [[ "$BUILT_REVISION" != "$EXPECTED_SHA" ]]; then
  docker build \
    --label "org.opencontainers.image.revision=$EXPECTED_SHA" \
    --tag "$IMAGE_NAME:$IMAGE_TAG" \
    "$SCRIPT_DIR"
fi

export IMAGE_TAG
if ! run_extractor_compose up --detach --no-deps extractor; then
  echo "extractor container could not be started" >&2
  restore_previous_extractor
  exit 1
fi

if wait_for_extractor_health; then
  echo "extractor deployment is healthy at commit $EXPECTED_SHA"
  exit 0
fi

echo "new extractor container did not become healthy" >&2
if ! restore_previous_extractor; then
  echo "extractor rollback did not restore a healthy service" >&2
fi
exit 1
