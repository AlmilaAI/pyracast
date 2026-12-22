#!/usr/bin/env bash
# Runs in web/. A download that takes 20 seconds on most runners sometimes takes one of them up to
# 14 minutes, so a slow attempt is stopped and repeated. The last attempt has no limit.
set -euo pipefail

node=$(command -v node)

playwright() {
  local run_with=$1 limit status
  shift
  for limit in 90 90 0; do
    status=0
    "$run_with" timeout --kill-after=10 "$limit" "$node" node_modules/.bin/playwright "$@" || status=$?
    # timeout ends with 124, or with 137 when it had to kill the command.
    if [[ $limit -eq 0 || ($status -ne 124 && $status -ne 137) ]]; then
      return "$status"
    fi
    echo "::warning::playwright $* was stopped after $limit seconds"
    if [[ $1 == install-deps ]]; then
      # Fails while packages are only partly unpacked, which must not prevent the next attempt.
      sudo env DEBIAN_FRONTEND=noninteractive dpkg --configure -a || true
    fi
  done
}

# root runs the first one, because only root can stop the package manager.
playwright sudo install-deps chromium
playwright env install chromium
