#!/usr/bin/env bash
# Runs in web/. Installs only the headless browser the tests start. The hosted runner already has the
# libraries it needs; Playwright's install-deps would only add fonts, from a package mirror that stalls.
set -euo pipefail

node=$(command -v node)

# A stalled download is stopped and repeated. The time limit of the step ends the last attempt.
for limit in 90 90 0; do
  status=0
  timeout --kill-after=10 "$limit" "$node" node_modules/.bin/playwright install --only-shell chromium || status=$?
  # timeout ends with 124, or with 137 when it had to kill the command.
  if [[ $limit -eq 0 || ($status -ne 124 && $status -ne 137) ]]; then
    exit "$status"
  fi
  echo "::warning::The browser download was stopped after $limit seconds"
done
