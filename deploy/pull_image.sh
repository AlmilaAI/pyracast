#!/usr/bin/env bash
set -euo pipefail
[[ $# == 1 ]] || { echo 'Usage: pull_image.sh IMAGE' >&2; exit 2; }
image=$1

# A registry times out or answers 50x for a moment now and then; one such answer must not stop a check or a release.
docker image inspect "$image" >/dev/null 2>&1 && exit
for delay in 4 8 16 32; do
  docker pull --quiet "$image" && exit
  sleep "$delay"
done
exec docker pull --quiet "$image"
