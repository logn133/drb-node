#!/bin/bash
#
# DRB updater stub (remote-ops WP-3). Installed once, by install-updater.sh, as
# /usr/local/sbin/drb-update-stub; drb-update.service runs THIS, not the
# checkout's script. Keep it tiny and stable: it is the thing that lets a node
# recover from a broken drb-update.sh without anybody on site.
#
#   1. The checkout's scripts/drb-update.sh must parse (bash -n) and pass its own
#      --self-test (required tools present, key functions defined). If so, run it.
#   2. After a run that exits 0, keep a copy as the known-good updater.
#   3. If the checkout's copy fails step 1 (a bad release shipped a broken
#      updater), run the known-good copy instead. It does the normal update
#      flow, so the next release that fixes the script simply installs.
# It reads only /etc/drb/updater.conf (root-owned) and never anything from C2.
set -u
CONF="${DRB_UPDATER_CONF:-/etc/drb/updater.conf}"
STATE="${DRB_UPDATER_STATE:-/var/lib/drb-update}"
GOOD="$STATE/drb-update.good.sh"
DIR="$(grep -E '^INSTALL_DIR=' "$CONF" 2>/dev/null | head -1 | cut -d= -f2-)"
[[ "$DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || DIR=""
S="$DIR/scripts/drb-update.sh"
mkdir -p "$STATE" 2>/dev/null && chmod 700 "$STATE" 2>/dev/null

if [ -n "$DIR" ] && [ -f "$S" ] && bash -n "$S" 2>/dev/null \
   && [ "$(bash "$S" --self-test 2>/dev/null)" = DRB_UPDATER_SELFTEST_OK ]; then
  bash "$S" "$@"; rc=$?
  if [ "$rc" -eq 0 ] && cp "$S" "$GOOD.tmp" 2>/dev/null; then
    chmod 755 "$GOOD.tmp" && mv -f "$GOOD.tmp" "$GOOD"
  fi
  exit "$rc"
fi

echo "drb-update-stub: the checkout's updater failed its self-test" >&2
if [ -f "$GOOD" ] && bash -n "$GOOD" 2>/dev/null; then
  echo "drb-update-stub: running the known-good copy" >&2
  exec bash "$GOOD" "$@"
fi
echo "drb-update-stub: no known-good copy yet — nothing to run" >&2
exit 1
