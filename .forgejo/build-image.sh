#!/bin/sh
set -eu

mode=${1:-build}
export BUILDKITD_FLAGS=--oci-worker-no-process-sandbox
set -- build --frontend dockerfile.v0 --local context=. --local dockerfile=.

if [ "$mode" = publish ]; then
    : "${REGISTRY_USERNAME:?Set the REGISTRY_USERNAME secret}"
    : "${REGISTRY_TOKEN:?Set the REGISTRY_TOKEN secret}"
    : "${TAGS:?No image tags generated}"

    DOCKER_CONFIG=$(mktemp -d)
    export DOCKER_CONFIG
    trap 'rm -rf "$DOCKER_CONFIG"' EXIT
    auth=$(printf '%s:%s' "$REGISTRY_USERNAME" "$REGISTRY_TOKEN" | base64 | tr -d '\n')
    printf '{"auths":{"%s":{"auth":"%s"}}}\n' "$REGISTRY" "$auth" > "$DOCKER_CONFIG/config.json"
    unset REGISTRY_USERNAME REGISTRY_TOKEN auth

    while IFS= read -r label; do
        [ -z "$label" ] || set -- "$@" --opt "label:$label"
    done <<EOF
$LABELS
EOF

    # BuildKit's exporter parses CSV, so quote the entire multi-tag field.
    names=$(printf '%s' "$TAGS" | tr '\n' ',')
    set -- "$@" --output "type=image,\"name=$names\",push=true" --export-cache type=inline
fi

buildctl-daemonless.sh "$@" --import-cache "type=registry,ref=$REGISTRY/$GITHUB_REPOSITORY:latest"
