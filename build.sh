#!/usr/bin/env bash
# Build weekly-recap for amd64 and arm64 and push it to the Zot registry.
# The cluster is mixed-arch; arm64 is built under qemu-user-static.
set -euo pipefail

REGISTRY="registry.visibilityspots.net"
PLATFORMS="linux/amd64,linux/arm64"

if [[ $# -ne 1 ]]; then
  echo "usage: $0 <version>   e.g. $0 v0.1.0" >&2
  exit 1
fi
VERSION="$1"
IMAGE="${REGISTRY}/visibilityspots/weekly-recap:${VERSION}"

podman manifest rm "${IMAGE}" 2>/dev/null || true
# A smoketest pull leaves a plain image under the same name; --manifest then fails with
# "image is not a manifest list" (exit 125) when the same tag is built again.
podman untag "${IMAGE}" 2>/dev/null || true
podman build --platform "${PLATFORMS}" --build-arg VERSION="${VERSION}" --manifest "${IMAGE}" .
podman manifest push --all "${IMAGE}" "docker://${IMAGE}"
podman manifest inspect "${IMAGE}" |
  python3 -c 'import sys,json; print("architectures:", [m["platform"]["architecture"] for m in json.load(sys.stdin).get("manifests",[])])'
