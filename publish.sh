#!/bin/sh
# Publish site/ as it stands to GitHub Pages, at https://pubkey.health.
#
# The site is packed into site.tar.gz and put on the release tagged "site"
# (replacing what was there), then .github/workflows/pages.yml is started to
# deploy it. Nothing of site/ goes into the repository's history, and no
# branch is used. Needs gh, logged in with rights to the repository.
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="${REPO:-gsovereignty/pubkey.health}"
TAG=site
if [ ! -f "$DIR/site/index.html" ]; then
  echo "site/ is missing: run python3 build_site.py first" >&2
  exit 1
fi
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tar czf "$work/site.tar.gz" -C "$DIR/site" .
if ! gh release view "$TAG" --repo "$REPO" >/dev/null 2>&1; then
  gh release create "$TAG" --repo "$REPO" --latest=false --title "The site, as last published" \
    --notes "site.tar.gz is the built site that GitHub Pages serves at https://pubkey.health; publish.sh replaces it."
fi
gh release upload "$TAG" "$work/site.tar.gz" --repo "$REPO" --clobber
gh workflow run pages.yml --repo "$REPO" --ref main
echo "published $(du -h "$work/site.tar.gz" | cut -f1) to $REPO; the deploy is running: gh run list --repo $REPO --workflow pages.yml"
