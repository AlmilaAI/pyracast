#!/usr/bin/env bash
set -euo pipefail

# Owner-only one-time setup: seeds and protects the `content` branch, and publishes
# the initial `content-1` + `content-live` release assets so `pyracast-content.timer`
# fills `/var/lib/pyracast/content` before the site begins reading from disk.

repo="${1:-AlmilaAI/pyracast}"
root="$(git rev-parse --show-toplevel)"

if ! command -v gh >/dev/null 2>&1; then
  echo 'gh CLI is required.' >&2
  exit 2
fi
if [[ ! -d "$root/content" || ! -f "$root/.github/workflows/content.yml" ]]; then
  echo 'Run this script from a checkout containing content/ and .github/workflows/content.yml.' >&2
  exit 2
fi

stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT

if git ls-remote --exit-code --heads origin content >/dev/null 2>&1; then
  echo "Branch 'content' already exists on origin; skipping branch creation."
  commit_sha=$(git ls-remote --heads origin content | awk '{print $1}')
else
  git worktree add --detach "$stage/tree" >/dev/null
  commit_sha=$(
    cd "$stage/tree"
    git checkout --orphan content >/dev/null 2>&1
    git rm -rf --quiet .
    mkdir -p .github/workflows
    cp "$root/.github/workflows/content.yml" .github/workflows/content.yml
    cp -R "$root/content" content
    rm -f content/bundle.json
    printf 'content/bundle.json\n' >.gitignore
    git add .gitignore .github/workflows/content.yml content
    git commit -m "Seed content branch" >/dev/null
    git push origin content >/dev/null
    git rev-parse HEAD
  )
  git worktree remove --force "$stage/tree"
fi

gh api --method PUT "repos/$repo/branches/content/protection" \
  --header "Accept: application/vnd.github+json" \
  --input - <<'JSON'
{
  "required_status_checks": {
    "strict": true,
    "contexts": ["Content check"]
  },
  "enforce_admins": true,
  "required_pull_request_reviews": {
    "required_approving_review_count": 0,
    "dismiss_stale_reviews": true
  },
  "restrictions": null,
  "required_linear_history": true,
  "allow_force_pushes": false,
  "allow_deletions": false
}
JSON

if ! gh release view content-live --repo "$repo" >/dev/null 2>&1; then
  pkg="$stage/pkg"
  mkdir -p "$pkg"
  node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON "$root/web/src/lib/content/cli.mjs" "$root/content" --out "$pkg/bundle.json"
  if [[ -d "$root/content/media" ]]; then cp -R "$root/content/media" "$pkg/media"; fi
  if [[ -f "$root/content/indexnow-key.txt" ]]; then cp "$root/content/indexnow-key.txt" "$pkg/indexnow-key.txt"; fi
  tarball="$stage/content-1.tar.gz"
  tar --sort=name --owner=0 --group=0 --numeric-owner -czf "$tarball" -C "$pkg" .
  sha256=$(sha256sum "$tarball" | awk '{print $1}')
  size=$(stat --format='%s' "$tarball")
  manifest="$stage/manifest.json"
  python3 - "$pkg/bundle.json" "$manifest" "$commit_sha" "$sha256" "$size" <<'PY'
import datetime, json, sys
bundle = json.load(open(sys.argv[1], encoding="utf-8"))
payload = {
    "sequence": 1,
    "schemaVersion": int(bundle["schemaVersion"]),
    "commit": sys.argv[3],
    "sha256": sys.argv[4],
    "size": int(sys.argv[5]),
    "publishedAt": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
  gh release create content-1 "$tarball" --repo "$repo" --target "$commit_sha" \
    --title "Content 1" --notes "Initial content package from $commit_sha" --prerelease
  gh release create content-live "$manifest" --repo "$repo" --target "$commit_sha" \
    --title "Content live pointer" --notes "Pointer manifest for the latest verified content package." --prerelease
fi

echo "Protected branch 'content' on $repo and verified initial content-live release."
