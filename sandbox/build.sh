#!/usr/bin/env bash
# Build the sandbox Docker image used by the Autonomous PR orchestrator.
#
# Usage:
#   ./build.sh               # builds claude-code-fix:latest
#   IMAGE_TAG=dev ./build.sh # builds claude-code-fix:dev
#   NO_CACHE=1 ./build.sh    # docker build --no-cache
set -euo pipefail

IMAGE_NAME="${IMAGE_NAME:-claude-code-fix}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v docker >/dev/null 2>&1; then
    echo "[build] ERROR: docker is not installed or not on PATH" >&2
    exit 1
fi

cd "${SCRIPT_DIR}"

# Stage shared modules into the build context so Dockerfile COPY can reach
# them. Cleanup runs even if the build fails.
SHARED_SRC="${SCRIPT_DIR}/../orchestrator/demo_fixer.py"
SHARED_DST="${SCRIPT_DIR}/demo_fixer.py"
if [[ ! -f "${SHARED_SRC}" ]]; then
    echo "[build] ERROR: shared module missing: ${SHARED_SRC}" >&2
    exit 1
fi
cp "${SHARED_SRC}" "${SHARED_DST}"
trap 'rm -f "${SHARED_DST}"' EXIT

build_args=(build -t "${IMAGE_NAME}:${IMAGE_TAG}")
if [[ "${NO_CACHE:-0}" == "1" ]]; then
    build_args+=(--no-cache)
fi
build_args+=(.)

echo "[build] Building ${IMAGE_NAME}:${IMAGE_TAG} from ${SCRIPT_DIR}"
docker "${build_args[@]}"

echo "[build] Done."
docker images --format 'table {{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.Size}}' \
    | grep -E "^(REPOSITORY|${IMAGE_NAME})\b" || true
