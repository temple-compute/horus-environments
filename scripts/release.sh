#!/usr/bin/env bash
# Tag origin/main as the next vYYYY.M.D[.N] (UTC) and publish a GitHub release.
# Usage: scripts/release.sh [--dry-run]
set -euo pipefail

dry_run=false
case "${1:-}" in
  "") ;;
  --dry-run) dry_run=true ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

git fetch --quiet --tags origin main

# RELEASE_DATE (YYYY.M.D) overrides today's UTC date, for tests.
today="${RELEASE_DATE:-$(date -u +%Y.%-m.%-d)}"
# The day's first release is vYYYY.M.D, later ones vYYYY.M.D.1, .2, ...
last=$(git tag -l "v${today}.*" | sed -n "s/^v${today//./\\.}\.\([0-9]\+\)$/\1/p" \
  | sort -n | tail -n 1)
if [[ -z "$last" && -z "$(git tag -l "v${today}")" ]]; then
  tag="v${today}"
else
  tag="v${today}.$(( 10#${last:-0} + 1 ))"
fi

if $dry_run; then
  echo "$tag"
  exit 0
fi

git tag -s -a "$tag" -m "$tag" origin/main
git push origin "$tag"
gh release create "$tag" --verify-tag --generate-notes --title "${tag#v}"
