#!/usr/bin/env bash
set -euo pipefail

version=v0.39.0
sha256=5fb31a097304fbf6dd4038649a0decf32c2b9510e4047acd7d68b9d700c46194
binary=$(mktemp)
trap 'rm -f "$binary"' EXIT
curl --disable --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
  --retry 1 --retry-delay 2 --connect-timeout 10 --max-time 45 --retry-max-time 60 \
  --output "$binary" "https://github.com/docker/buildx/releases/download/$version/buildx-$version.linux-amd64"
echo "$sha256  $binary" | sha256sum --check
install -Dm755 "$binary" "${DOCKER_CONFIG:-$HOME/.docker}/cli-plugins/docker-buildx"
actual=$(docker buildx version)
echo "$actual"
[[ $actual == "github.com/docker/buildx $version "* ]]
