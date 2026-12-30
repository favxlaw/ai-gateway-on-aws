#!/usr/bin/env bash
set -euo pipefail

# Build locally for the amd64 k3s node. Publishing is a separate step.
: "${GITHUB_USER:?Set GITHUB_USER to the lowercase GHCR owner used in k8s/50-worker.yaml}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image="ghcr.io/${GITHUB_USER}/ai-gateway-worker:v1"

docker build --platform linux/amd64 --tag "$image" "$root/apps/worker"
