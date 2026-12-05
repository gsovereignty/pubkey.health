#!/bin/sh
# Bring the site's data up to date, by hand, and publish it.
#
#     ./update.sh                 # catch up, write site/, publish to https://pubkey.health
#     ./update.sh --no-publish    # catch up and write site/ only
#
# tracker.py --once opens six lines to public Electrum servers, shares every
# output believed unspent out between them (each on two), proves and records each spend made
# since the last run, writes site/ and stops: some ten minutes, most of
# it subscribing at a batch a second. Nothing runs between updates; the
# home page's own watching covers what happens in the meantime. If the
# tracker does not catch up, nothing is published. The run is also logged
# to data/logs/update.log.
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
PYTHON="${PYTHON:-$(command -v python3)}"
publish=1
case "${1:-}" in
  --no-publish) publish=0 ;;
  "") ;;
  *) echo "usage: $0 [--no-publish]" >&2; exit 2 ;;
esac
if pgrep -f "tracker.py" >/dev/null 2>&1; then
  echo "a tracker is running already: wait for it, or stop it, first" >&2
  exit 1
fi
mkdir -p data/logs
status="$(mktemp)"
trap 'rm -f "$status"' EXIT
echo "catching up: some ten minutes" | tee -a data/logs/update.log
{ "$PYTHON" -u tracker.py --once 2>&1; echo $? > "$status"; } | tee -a data/logs/update.log
if [ "$(cat "$status")" != 0 ]; then
  echo "the tracker did not catch up (see data/logs/update.log): nothing published" >&2
  exit 1
fi
if [ "$publish" = 1 ]; then
  ./publish.sh
else
  echo "site/ is up to date; publish it with ./publish.sh"
fi
