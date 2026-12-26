#!/usr/bin/env bash
# Installs the text and link checkers of the content gate at the versions it names.
set -euo pipefail

target="${RUNNER_TEMP:?}/content-tools"
mkdir -p "$target"

install_tool() {
  local name=$1 url=$2 sha256=$3 member=$4 archive="$target/$1.tar.gz"
  curl --fail --silent --show-error --location --retry 4 --retry-all-errors \
    --connect-timeout 10 --max-time 60 --output "$archive" "$url"
  sha256sum --check --quiet <<<"$sha256  $archive"
  tar --extract --gzip --file "$archive" --directory "$target" \
    --strip-components="$(tr -cd / <<<"$member" | wc -c)" "$member"
  rm "$archive"
  "$target/$name" --version
}

install_tool vale \
  https://github.com/errata-ai/vale/releases/download/v3.33.1/vale_3.33.1_Linux_64-bit.tar.gz \
  72ea3b5b3fd73a06c036e30327feba0d0f90b76bb0921164be389f3feeea6bf1 \
  vale
install_tool lychee \
  https://github.com/lycheeverse/lychee/releases/download/lychee-v0.24.2/lychee-x86_64-unknown-linux-gnu.tar.gz \
  1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a \
  lychee-x86_64-unknown-linux-gnu/lychee

echo "$target" >>"$GITHUB_PATH"
