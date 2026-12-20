#!/usr/bin/env bash
#
# DRB node host updater (node-26#15). Runs as root from systemd:
#   drb-update.timer  -> every ~15 min: HTTPS check-in with C2; update if asked,
#                        or if the configured channel has a newer release
#                        (node-26#49: REF=latest follows the highest vX.Y.Z
#                        tag, REF=v1 follows the promoted major tag)
#                        The portal can pick the channel per node: C2's
#                        check-in answer may say channel=stable|nightly and
#                        auto_update=true|false (see "Channels" below)
#   drb-update.path   -> fires when the edge-node container drops
#                        <install>/configs/update-requested (MQTT node_update)
# Both start drb-update.service, which runs this script. install-updater.sh
# writes the units and /etc/drb/updater.conf; install.sh calls it.
#
# SECURITY MODEL — this is a remote-update path onto devices in the field:
#   * What gets installed comes ONLY from /etc/drb/updater.conf (root-owned,
#     written by install.sh): the repo URL, the ref, the image registry. C2's
#     answer is a timestamp meaning "update now" plus, optionally, one of two
#     fixed channel words; neither is ever used as a ref, URL, path or
#     command — "nightly" maps to REF=latest and "stable" to the highest
#     promoted vN tag, both on the configured repo. The MQTT sentinel's
#     content is never read.
#   * git origin must equal the configured REPO_URL (https only), or nothing
#     runs. Images come from a fixed list of sources hardcoded in do_update()
#     (ghcr.io first, Gitea as fallback); the one that had them is written to
#     .env. /etc/drb/updater.conf REGISTRY is no longer consulted for pulls.
#   * Node credentials go to curl via a 0600 header file, never argv.
#   * C2 must be https.
#   * Release tags must be SSH-signed by a key in the root-owned allowed-
#     signers file (/etc/drb/release-signers, written by install-updater.sh;
#     node-26#17, server-26#318). Once that file exists, only a signed tag is
#     ever checked out — never a branch, never an unsigned or forged tag — so a
#     compromised git host cannot ship code. Until it exists (a node that has
#     not yet taken the update that installs it), the updater runs unsigned
#     and says so on every run.
# What this does NOT yet defend against: a compromised registry. Images are
# pulled by src- tag, not by digest from a signed manifest.
#   * Images are pinned to the checked-out source (node-26#19): each one is
#     pulled as src-<git tree hash of its build directory>, never :latest.
#
#   * Safe updates (remote-ops WP-3): after `compose up` a bounded HEALTH GATE
#     checks the containers and that C2 sees this node check in. If it fails
#     the node returns to the release it was JUST running (the one narrow
#     exception to forward-only, see do_rollback); the previous images are
#     kept until the new release is proven. The checkout's script is run
#     through /usr/local/sbin/drb-update-stub (scripts/drb-update-stub.sh),
#     which falls back to a known-good copy if this file fails its self-test.
#
# The whole body is inside main(), called on the last line: bash parses the
# function completely before running it, so `git checkout` replacing this
# very file mid-run cannot change what is executing.
set -euo pipefail

# ── Release versions (node-26#49) ─────────────────────────────────────────
# Versions are MAJOR.MINOR.PATCH and every comparison is per field, as
# integers: 1.10.0 > 1.9.3. Never string or float order ("1.10" < "1.9" as a
# float, "1.10.0" < "1.9.3" as a string).
_env_set() {  # _env_set FILE KEY VALUE — replace or append KEY=VALUE, keep the file's inode/mode
  local tmp; tmp="$(mktemp)" || return 1
  awk -v k="$2" -v v="$3" 'index($0, k "=") == 1 { if (!d) print k "=" v; d = 1; next } { print }
    END { if (!d) print k "=" v }' "$1" > "$tmp" && cat "$tmp" > "$1"
  local rc=$?; rm -f "$tmp"; return $rc
}

semver_sort() { sort -t. -k1,1n -k2,2n -k3,3n; }

semver_gt() {  # semver_gt A B -> true when A is newer than B
  local a b i
  IFS=. read -r -a a <<< "$1"; IFS=. read -r -a b <<< "$2"
  for i in 0 1 2; do
    (( 10#${a[i]:-0} > 10#${b[i]:-0} )) && return 0
    (( 10#${a[i]:-0} < 10#${b[i]:-0} )) && return 1
  done
  return 1
}

version_at() {  # highest X.Y.Z release tagged on a commit, or nothing
  git tag --points-at "$1" 2>/dev/null | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' \
    | sed 's/^v//' | semver_sort | tail -1 || true
}

# ── Release signatures (node-26#17) ─────────────────────────────────────────
SIGNERS="${DRB_UPDATER_SIGNERS:-/etc/drb/release-signers}"
# Written alongside SIGNERS and never removed: once a node has enforced
# signatures, a missing or emptied signers file fails CLOSED, not open.
SIGNING_REQUIRED="${DRB_UPDATER_SIGNING_REQUIRED:-/etc/drb/signing-required}"
# SSH tag signatures need git >= 2.34 and OpenSSH >= 8.2 (`ssh-keygen -Y`).
# A node below that cannot verify anything, and enforcing there would strand
# it for good — the release that fixes it could never install. Those nodes
# run unsigned and say so loudly; it is a local fact a git host cannot fake.
# Same check as install-updater.sh, which only installs the key when it passes.
can_verify_ssh_sigs() {
  local g o
  g="$(git --version 2>/dev/null | sed -n 's/^git version \([0-9]*\)\.\([0-9]*\).*/\1 \2/p')"
  o="$(ssh -V 2>&1 | sed -n 's/^OpenSSH_\([0-9]*\)\.\([0-9]*\).*/\1 \2/p')"
  [ -n "$g" ] && [ -n "$o" ] || return 1
  set -- $g $o
  { [ "$1" -gt 2 ] || { [ "$1" -eq 2 ] && [ "$2" -ge 34 ]; }; } \
    && { [ "$3" -gt 8 ] || { [ "$3" -eq 8 ] && [ "$4" -ge 2 ]; }; }
}
signing_enforced() { can_verify_ssh_sigs && { [ -s "$SIGNERS" ] || [ -e "$SIGNING_REQUIRED" ]; }; }

tag_is_signed() {  # tag_is_signed NAME -> true only for a tag signed by a pinned key
  [ -s "$SIGNERS" ] || return 1
  git -c gpg.format=ssh -c gpg.ssh.allowedSignersFile="$SIGNERS" \
    verify-tag "refs/tags/$1" >/dev/null 2>&1 || return 1
  # The signature covers the tag object, not the ref name: a git host could
  # serve an old signed release under a newer name. The signed `tag` header
  # must match the name it is served under.
  [ "$(git cat-file tag "refs/tags/$1" 2>/dev/null | sed -n 's/^tag //p' | head -1)" = "$1" ]
}

pick_top() {  # stdin: version-sorted tag names, oldest first -> newest usable one
  local t
  while IFS= read -r t; do
    if ! signing_enforced || tag_is_signed "$t"; then echo "$t"; return 0; fi
    printf 'drb-update: skipping unsigned or untrusted tag %s\n' "$t" >&2
  done < <(tac)
  return 1
}

resolve_target() {  # REF -> a ref name git can resolve, or fail
  local ref="$1" top
  if [ "$ref" = stable ]; then   # the highest promoted major tag (v1, v2, ...)
    top="$(git tag -l 'v*' | grep -E '^v[0-9]+$' | sed 's/^v//' | sort -n | sed 's/^/v/' | pick_top)" || return 1
    echo "refs/tags/$top"
  elif [ "$ref" = latest ]; then
    top="$(git tag -l 'v*' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sed 's/^v//' | semver_sort | sed 's/^/v/' | pick_top)" \
      || return 1
    echo "refs/tags/$top"
  elif signing_enforced; then   # a named ref: must be a tag, and signed
    git show-ref --verify -q "refs/tags/$ref" && tag_is_signed "$ref" || return 1
    echo "refs/tags/$ref"
  elif git show-ref --verify -q "refs/remotes/origin/$ref"; then
    echo "refs/remotes/origin/$ref"
  elif git show-ref --verify -q "refs/tags/$ref"; then
    echo "refs/tags/$ref"
  else
    return 1
  fi
}

# ── Health gate and rollback (remote-ops WP-3) ────────────────────────────
# Test-only overrides, like the other DRB_UPDATER_* paths: not tunables.
HEALTH_WAIT="${DRB_UPDATER_HEALTH_WAIT:-300}"   # seconds the new release gets to prove itself
HEALTH_STEP="${DRB_UPDATER_HEALTH_STEP:-10}"

containers_ok() {  # every compose container runs and is not unhealthy/starting/restarting
  local ids id st h n=0
  ids="$(docker compose ps -a -q 2>/dev/null)" || return 1
  for id in $ids; do
    read -r st h <<< "$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id" 2>/dev/null)"
    case "$st/$h" in running/none|running/healthy) n=$((n + 1)) ;; *) return 1 ;; esac
  done
  [ "$n" -gt 0 ]
}

c2_fresh() {  # c2_fresh MAX_AGE_S [EXPECTED_VERSION] -> fresh | stale | unknown
  # C2 computes the age of this node's last MQTT check-in itself (no trust in the
  # node's clock). unknown = C2 unreachable or too old to say: never a rollback reason.
  local body age rv
  body="$(checkin "" "" 2>/dev/null)" || { echo unknown; return; }
  age="$(printf '%s' "$body" | jq -r '.last_checkin_age_s // empty' 2>/dev/null || true)"
  [[ "$age" =~ ^[0-9]+(\.[0-9]+)?$ ]] || { echo unknown; return; }
  rv="$(printf '%s' "$body" | jq -r '.running_version // empty' 2>/dev/null || true)"
  if awk -v a="$age" -v m="$1" 'BEGIN{exit !(a < m)}' \
     && { [ -z "${2:-}" ] || [ "${2:-}" = untagged ] || [ -z "$rv" ] || [ "$rv" = "$2" ]; }; then
    echo fresh
  else
    echo stale
  fi
}

health_gate() {  # stdout: ok | bad | unproven. Bounded by HEALTH_WAIT.
  local t0="$SECONDS" c2=unknown stable=0 ver
  ver="$(envget DRB_VERSION)"
  while :; do
    stable=0
    if containers_ok && { sleep "$HEALTH_STEP"; containers_ok; }; then
      stable=1
      c2="$(c2_fresh $(( SECONDS - GATE_T0 + 5 )) "$ver")"
      [ "$c2" = fresh ] && { echo ok; return 0; }
    fi
    [ $(( SECONDS - t0 )) -ge "$HEALTH_WAIT" ] && break
    sleep "$HEALTH_STEP"
  done
  # Containers fine but C2 cannot say (outage): keep the release, on probation.
  # Containers fine and C2 says the node is NOT checking in: a real failure.
  if [ "$stable" = 1 ] && [ "$c2" != stale ]; then echo unproven; else echo bad; fi
}

prune_superseded() {  # drop images the running release no longer uses (never before it is proven)
  local keep ref
  keep="$(grep -E '^DRB_TAG_[A-Z_]+=src-[0-9a-f]{40}$' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2 || true)"
  if [ -n "$keep" ]; then   # unpinned (pre-#19) release: keep everything
    docker images --format '{{.Repository}}:{{.Tag}}' | grep -E ':src-[0-9a-f]{40}$' \
      | while IFS= read -r ref; do
          grep -qxF "${ref##*:}" <<< "$keep" || docker image rm "$ref" >/dev/null 2>&1 || true
        done || true
  fi
  docker image prune -f >/dev/null 2>&1 || true
  # node-26#41: BuildKit cache and untagged-but-unused images.
  docker builder prune -af --filter until=72h >/dev/null 2>&1 || true
  docker image prune -af --filter until=168h >/dev/null 2>&1 || true
}

prove_release() {  # this release is healthy: it becomes last-known-good, rollback images can go
  git rev-parse HEAD > "$STATE_DIR/last_good"
  rm -f "$STATE_DIR/probation" "$STATE_DIR/prev_pins" "$STATE_DIR/prev_source" "$STATE_DIR/failed_release"
  prune_superseded
}

do_rollback() {  # do_rollback -> back to $old, the release this node was running before THIS update
  # THE ONE EXCEPTION to "forward only" (owner/CISO to ratify): the target is
  # never taken from C2 or from origin. It is the commit HEAD pointed at when
  # this very run began (prev_sha, written locally by root before any change),
  # and it must still be provable: either the updater itself recorded it as
  # last-known-good, or it carries a tag signed by a pinned key. So an attacker
  # who can replay an old signed release cannot use this path; they can only
  # make a node return to what it was running minutes earlier.
  local tgt="$old" tg ok=0 line
  [ -n "$tgt" ] && [ "$tgt" != "$new" ] && [ "$(cat "$STATE_DIR/prev_sha" 2>/dev/null)" = "$tgt" ] \
    || { err "no previous release to return to"; return 1; }
  git cat-file -e "$tgt^{commit}" 2>/dev/null || { err "rollback impossible: previous release ${tgt:0:12} is gone from the checkout"; return 1; }
  if signing_enforced; then
    [ "$(cat "$STATE_DIR/last_good" 2>/dev/null)" = "$tgt" ] && ok=1
    if [ "$ok" = 0 ]; then
      for tg in $(git tag --points-at "$tgt" 2>/dev/null | grep -E '^v[0-9]+'); do
        tag_is_signed "$tg" && { ok=1; break; }
      done
    fi
    [ "$ok" = 1 ] || { err "rollback refused: previous release ${tgt:0:12} is neither proven nor signed"; return 1; }
  fi
  local tfile="$INSTALL_DIR/.drb-update-compose.yml" helper="" opin=0 s_reg s_org s_repo
  read -r s_reg s_org s_repo < "$STATE_DIR/prev_source" 2>/dev/null || true
  if git cat-file -e "$tgt:scripts/image-tags.sh" 2>/dev/null; then
    helper="$(git show "$tgt:scripts/image-tags.sh")" && [ -n "$helper" ] && eval "$helper" \
      && declare -F drb_image_tags drb_images_present drb_pin_image_tags >/dev/null && opin=1
  fi
  if [ "$BUILD" != 1 ] && [ "$opin" = 1 ]; then   # the previous images must still be here
    git show "$tgt:docker-compose.yml" > "$tfile" || { rm -f "$tfile"; err "rollback: could not read the old compose file"; return 1; }
    if ! ( [ -z "$s_reg" ] || export IMAGE_REGISTRY="$s_reg" DOCKER_ORG="$s_org" DOCKER_REPO="$s_repo"
           while IFS= read -r line; do export "$line"; done < <(drb_image_tags "$INSTALL_DIR" "$tgt")
           drb_images_present -f "$tfile" --project-directory "$INSTALL_DIR" ); then
      rm -f "$tfile"; err "rollback impossible: the previous release's images are no longer on this node"; return 1
    fi
    rm -f "$tfile"
  fi
  if [ -n "${s_reg:-}" ]; then
    _env_set "$INSTALL_DIR/.env" IMAGE_REGISTRY "$s_reg" && _env_set "$INSTALL_DIR/.env" DOCKER_ORG "$s_org" \
      && _env_set "$INSTALL_DIR/.env" DOCKER_REPO "$s_repo" || true
  fi
  git -c advice.detachedHead=false checkout --force --detach "$tgt" || { err "rollback: git checkout failed"; return 1; }
  [ "$opin" = 1 ] && { drb_pin_image_tags "$INSTALL_DIR/.env" "$INSTALL_DIR" "$tgt" || true; }
  local ver; ver="$(version_at "$tgt")"
  sed -i '/^DRB_VERSION=/d' "$INSTALL_DIR/.env"; printf 'DRB_VERSION=%s\n' "${ver:-untagged}" >> "$INSTALL_DIR/.env"
  bash scripts/install-updater.sh --refresh || log "unit refresh failed after rollback (continuing)"
  if [ "$BUILD" = 1 ]; then docker compose build || log "rollback: docker compose build failed (trying up anyway)"; fi
  docker compose up -d --no-build --force-recreate --remove-orphans || { err "rollback: docker compose up failed"; return 1; }
  printf '%s' "$new" > "$STATE_DIR/failed_release"
  rm -f "$STATE_DIR/probation" "$STATE_DIR/prev_pins" "$STATE_DIR/prev_source"
  log "ROLLED BACK ${new:0:12} -> ${tgt:0:12}"
}

selftest() {  # the stub runs this before trusting the checkout's copy of the script
  local c
  for c in git jq curl flock docker awk sed mktemp; do command -v "$c" >/dev/null 2>&1 || { echo "missing $c" >&2; return 1; }; done
  declare -F main do_update health_gate do_rollback resolve_target tag_is_signed >/dev/null || return 1
  echo DRB_UPDATER_SELFTEST_OK
}

main() {
  local CONF="${DRB_UPDATER_CONF:-/etc/drb/updater.conf}"
  local STATE_DIR="${DRB_UPDATER_STATE:-/var/lib/drb-update}"
  local LOCK="${DRB_UPDATER_LOCK:-/run/drb-update.lock}"

  log()  { printf 'drb-update: %s\n' "$*"; }
  err()  {
    printf 'drb-update: ERROR: %s\n' "$*" >&2
    # The last failure's reason, sent to C2 so the portal can say WHY.
    [ -d "${STATE_DIR:-}" ] && printf '%s' "$*" | head -c 300 > "$STATE_DIR/last_error" 2>/dev/null || true
  }
  conf() { grep -E "^$1=" "$CONF" 2>/dev/null | head -1 | cut -d= -f2- || true; }

  [ -r "$CONF" ] || { err "$CONF missing — re-run install.sh"; return 1; }
  local INSTALL_DIR REPO_URL REF REGISTRY BUILD
  INSTALL_DIR="$(conf INSTALL_DIR)"; REPO_URL="$(conf REPO_URL)"; REF="$(conf REF)"
  REGISTRY="$(conf REGISTRY)"; BUILD="$(conf BUILD)"

  [[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] && [ -d "$INSTALL_DIR/.git" ] \
    || { err "bad INSTALL_DIR '$INSTALL_DIR' in $CONF"; return 1; }
  [[ "$REPO_URL" =~ ^https://[A-Za-z0-9._/:-]+$ ]] || { err "REPO_URL must be https: '$REPO_URL'"; return 1; }
  [[ "$REF" =~ ^[A-Za-z0-9._][A-Za-z0-9._/-]*$ ]] || { err "bad REF '$REF'"; return 1; }
  [[ "$REGISTRY" =~ ^[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || { err "bad REGISTRY '$REGISTRY'"; return 1; }

  if ! can_verify_ssh_sigs; then
    log "WARNING: git/OpenSSH too old to verify release signatures (need git>=2.34, OpenSSH>=8.2) — NOT checked (node-26#17)"
  elif ! signing_enforced; then
    log "WARNING: $SIGNERS missing — release signatures NOT checked (node-26#17)"
  fi

  mkdir -p "$STATE_DIR"; chmod 700 "$STATE_DIR"
  exec 9>"$LOCK"
  flock -n 9 || { log "another update is already running"; return 0; }

  cd "$INSTALL_DIR"
  # This runs as root, but a pre-install.sh checkout (e.g. /home/pi/node-26)
  # is owned by the login user, and git >= 2.35.2 then refuses every command
  # with "dubious ownership" — which surfaced as origin '' != REPO_URL. Trust
  # exactly the configured INSTALL_DIR, for this process only (env config is
  # command-line scope, which safe.directory honours; no global config change).
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$INSTALL_DIR"
  envget() { grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"' || true; }
  local NODE_ID C2_URL
  NODE_ID="$(envget NODE_ID)"; C2_URL="$(envget C2_URL)"; C2_URL="${C2_URL%/}"
  [[ "$NODE_ID" =~ ^[A-Za-z0-9_-]+$ ]] || { err "no valid NODE_ID in $INSTALL_DIR/.env"; return 1; }

  # Reclaim space BEFORE anything can fail on a full disk. The prunes at the
  # end of do_update only run after a successful update, so a node that fills
  # up can never update its way out (Toughny, 12/2026: 0 GB free, no calls,
  # no remote access). Only unused images/cache/stopped containers/old logs.
  #
  # Two tiers. "normal" (< 3 GB): caches and images nothing uses. "aggressive"
  # (< 1 GB, or the portal's Clean up button): also empties container logs,
  # old journal/rotated logs and orphaned recordings. NEVER touched, either
  # tier: volumes, the upload spool (audio still owed to C2), configs, any
  # image a container uses, any compose service container (even stopped:
  # removing it would let its image go and strand the service until a pull),
  # and the images pinned in .env for the installed release (rollback path).
  # df "Available" excludes ext4's root-reserved blocks, so this is the view
  # the edge-node reports as 0.0 GB while root may still have ~5% to work in.
  free_kb_now() { df -Pk "$INSTALL_DIR" 2>/dev/null | awk 'NR==2{print $4}'; }
  reclaim_disk() {  # reclaim_disk normal|aggressive -> stdout: KB freed
    local before after keep img root
    before="$(free_kb_now)"
    keep="$(grep -E '^DRB_TAG_[A-Z_]+=src-[0-9a-f]{40}$' .env 2>/dev/null | cut -d= -f2 || true)"
    # Until a new release is proven, the previous one's images are its rollback path.
    [ "$1" = aggressive ] || keep="$keep"$'\n'"$(grep -E '^src-[0-9a-f]{40}$' "$STATE_DIR/prev_pins" 2>/dev/null || true)"
    docker container prune -f --filter 'label!=com.docker.compose.project' >/dev/null 2>&1 || true
    docker builder prune -af >/dev/null 2>&1 || true
    docker image prune -f >/dev/null 2>&1 || true   # dangling: superseded tags, partial pulls
    # Unused tagged images (older src- releases, dev :latest builds), except
    # the installed pins. No -f: `image rm` refuses an image any container uses.
    docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | while IFS= read -r img; do
      case "$img" in *'<none>'*|'') continue ;; esac
      [ -n "$keep" ] && grep -qxF "${img##*:}" <<< "$keep" && continue
      docker image rm "$img" >/dev/null 2>&1 || true
    done || true
    journalctl --vacuum-size=100M >/dev/null 2>&1 || true
    apt-get clean >/dev/null 2>&1 || true
    if [ "$1" = aggressive ]; then
      journalctl --vacuum-size=50M >/dev/null 2>&1 || true
      # Container stdout logs: secondary-sdr's dump1090 alone writes ~350 MB/day,
      # and nodes released before compose logging limits never rotate them.
      # dockerd appends (O_APPEND), so truncating a live log is safe.
      root="$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || true)"
      if [[ "$root" =~ ^/[A-Za-z0-9._/-]+$ ]] && [ -d "$root/containers" ]; then
        find "$root/containers" -mindepth 2 -maxdepth 2 -type f -name '*-json.log' -size +10M \
          -exec truncate -s 0 {} + 2>/dev/null || true
        find "$root/containers" -mindepth 2 -maxdepth 2 -type f -name '*-json.log.*' -delete 2>/dev/null || true
      fi
      find /var/log -xdev -type f \( -name '*.gz' -o -name '*.[0-9]' -o -name '*.old' \) -delete 2>/dev/null || true
      # Top-level recordings older than a day are leftovers: a saved call is
      # uploaded and unlinked, or MOVED into recordings/spool (not touched here).
      [ -d "$INSTALL_DIR/recordings" ] && [ ! -L "$INSTALL_DIR/recordings" ] \
        && find "$INSTALL_DIR/recordings" -maxdepth 1 -type f \
             \( -name '*.mp3' -o -name '*.flac' -o -name '*.wav' \) -mmin +1440 -delete 2>/dev/null || true
    fi
    after="$(free_kb_now)"
    if [[ "$before" =~ ^[0-9]+$ ]] && [[ "$after" =~ ^[0-9]+$ ]] && [ "$after" -gt "$before" ]; then
      echo $(( after - before ))
    else
      echo 0
    fi
  }

  local free_kb freed
  free_kb="$(free_kb_now)"
  if [[ "$free_kb" =~ ^[0-9]+$ ]] && [ "$free_kb" -lt 3145728 ]; then
    local tier=normal
    [ "$free_kb" -lt 1048576 ] && tier=aggressive
    log "low disk (${free_kb} KB free) — $tier reclaim before updating"
    freed="$(reclaim_disk "$tier")"
    log "reclaimed ${freed} KB ($(free_kb_now) KB free now)"
  fi

  # Portal "Clean up" (C2 clean_requested_at) or a local clean-requested
  # sentinel: an aggressive reclaim even when the disk is fine. Reported back
  # in the check-in as clean_* fields. Content of the sentinel is ignored.
  local clean_reason="" clean_applied="" clean_freed="" clean_result=""
  local CLEAN_SENTINEL="$INSTALL_DIR/configs/clean-requested"
  if [ -e "$CLEAN_SENTINEL" ] || [ -L "$CLEAN_SENTINEL" ]; then
    rm -f "$CLEAN_SENTINEL"
    clean_reason="local sentinel"
  fi

  local reason=""
  local SENTINEL="$INSTALL_DIR/configs/update-requested"
  if [ -e "$SENTINEL" ] || [ -L "$SENTINEL" ]; then
    rm -f "$SENTINEL"          # content deliberately ignored
    reason="mqtt node_update"
  fi

  # ── HTTPS check-in ──────────────────────────────────────────────────────
  local tmpd; tmpd="$(mktemp -d)"; chmod 700 "$tmpd"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmpd'" RETURN

  local sha; sha="$(git rev-parse HEAD 2>/dev/null || echo '')"
  local requested=""

  checkin() {  # checkin APPLIED_AT RESULT -> stdout: response body
    [[ "$C2_URL" == https://* ]] || return 1
    local key="" pickup=""
    key="$(jq -r '.api_key // empty' configs/credentials.json 2>/dev/null || true)"
    pickup="$(cat configs/pickup_secret 2>/dev/null || true)"
    : > "$tmpd/h"; chmod 600 "$tmpd/h"
    if [[ "$key" =~ ^[A-Za-z0-9]+$ ]]; then
      printf 'Authorization: Bearer %s\n' "$key" >> "$tmpd/h"
    fi
    if [[ "$pickup" =~ ^[A-Za-z0-9]+$ ]]; then
      printf 'X-Pickup-Secret: %s\n' "$pickup" >> "$tmpd/h"
    fi
    [ -s "$tmpd/h" ] || return 1
    local body
    # Host facts for the signing rollout (node-26#17): lets the portal find
    # nodes whose git is too old to verify release signatures.
    local osc gitv sig uerr=""
    case "$2" in failed|rolled_back|deferred) uerr="$(cat "$STATE_DIR/last_error" 2>/dev/null || true)" ;; esac
    osc="$(. /etc/os-release 2>/dev/null; printf '%s' "${VERSION_CODENAME:-}")"
    gitv="$(git --version 2>/dev/null | sed -n 's/^git version \([0-9][0-9A-Za-z._-]*\).*/\1/p')"
    if ! can_verify_ssh_sigs; then sig=unsigned_old_git
    elif signing_enforced; then sig=enforced
    else sig=unsigned_no_key; fi
    body="$(jq -nc --arg sha "$sha" --arg a "$1" --arg r "$2" \
      --arg osc "$osc" --arg gitv "$gitv" --arg sig "$sig" --arg uerr "$uerr" \
      --arg reg "$(envget IMAGE_REGISTRY)" --arg dfree "$(free_kb_now)" \
      --arg lg "$(cat "$STATE_DIR/last_good" 2>/dev/null || true)" \
      --arg prob "$([ -e "$STATE_DIR/probation" ] && echo 1 || true)" \
      --arg ca "$clean_applied" --arg cf "$clean_freed" --arg cr "$clean_result" \
      '{sha:$sha, signing:$sig} + (if $osc != "" then {os_codename:$osc} else {} end)
                  + (if ($dfree | test("^[0-9]+$")) then {disk_free_kb:($dfree | tonumber)} else {} end)
                  + (if $cr != "" then {clean_result:$cr, clean_freed_kb:(($cf | tonumber?) // 0)}
                       + (if $ca != "" then {clean_applied_request_at:$ca} else {} end) else {} end)
                  + (if ($lg | test("^[0-9a-f]{40}$")) then {last_good_sha:$lg, probation:($prob == "1")} else {} end)
                  + (if $reg != "" then {registry:$reg} else {} end)
                  + (if $uerr != "" then {error:$uerr} else {} end)
                  + (if $gitv != "" then {git_version:$gitv} else {} end)
                  + (if $a != "" then {applied_request_at:$a} else {} end)
                  + (if $r != "" then {result:$r} else {} end)')"
    curl -fsS --proto '=https' --max-time 20 -X POST \
      "$C2_URL/nodes/$NODE_ID/update-check" \
      -H "Content-Type: application/json" -H "@$tmpd/h" --data "$body"
  }

  local resp=""
  if [[ "$C2_URL" != https://* ]]; then
    log "C2_URL is not https — skipping the HTTPS check-in"
  elif resp="$(checkin "" "" 2>"$tmpd/err")"; then
    requested="$(printf '%s' "$resp" | jq -r '.update_requested_at // empty' 2>/dev/null || true)"
    if [ -n "$requested" ] && ! [[ "$requested" =~ ^[0-9T:.+Z-]{10,40}$ ]]; then
      log "ignoring malformed update_requested_at from C2"
      requested=""
    fi
  else
    log "HTTPS check-in failed: $(tr -d '\n' < "$tmpd/err" | head -c 200)"
  fi

  # A release left on probation by an earlier run (C2 could not confirm it then):
  # settle it now that we may be able to. Healthy and seen by C2 -> proven;
  # containers down or C2 says the node is not checking in -> roll back.
  if [ -s "$STATE_DIR/probation" ] && [ "$(cat "$STATE_DIR/probation")" = "$(git rev-parse HEAD 2>/dev/null)" ]; then
    local pv; pv="$(c2_fresh 600 "$(envget DRB_VERSION)")"
    if [ "$pv" = fresh ] && containers_ok; then
      log "release on probation is now proven healthy"; prove_release
    elif [ "$pv" = stale ] || ! containers_ok; then
      local old new; old="$(cat "$STATE_DIR/prev_sha" 2>/dev/null || true)"; new="$(git rev-parse HEAD)"
      err "release ${new:0:12} on probation is not healthy"
      if do_rollback; then
        sha="$(git rev-parse HEAD)"; checkin "" rolled_back >/dev/null 2>&1 || true
        return 0
      fi
    fi
  elif [ -e "$STATE_DIR/probation" ]; then
    rm -f "$STATE_DIR/probation"   # HEAD moved on by hand: nothing to settle
  fi

  # ── Channels ───────────────────────────────────────────────────────────
  # The portal's per-node choice, remembered so an offline C2 doesn't flip a
  # node back to its install-time REF. Anything but the exact words is ignored.
  local channel="" auto_update=""
  if [ -n "${resp:-}" ]; then
    channel="$(printf '%s' "$resp" | jq -r '.channel // empty' 2>/dev/null || true)"
    auto_update="$(printf '%s' "$resp" | jq -r 'if .auto_update == false then "false" elif .auto_update == true then "true" else empty end' 2>/dev/null || true)"
    [[ "$channel" =~ ^(stable|nightly)$ ]] && printf '%s' "$channel" > "$STATE_DIR/channel"
    [[ "$auto_update" =~ ^(true|false)$ ]] && printf '%s' "$auto_update" > "$STATE_DIR/auto_update"
  fi
  # A legacy/garbled channel file (node-002 once showed `v1`: that is a REF, a
  # promoted major tag in updater.conf, never a portal channel word). Drop it so
  # the node follows its installed REF instead of silently ignoring a bad file.
  if [ -e "$STATE_DIR/channel" ] && ! grep -qxE 'stable|nightly' "$STATE_DIR/channel" 2>/dev/null; then
    log "ignoring invalid channel state '$(head -c 20 "$STATE_DIR/channel" | tr -dc 'A-Za-z0-9._-')' (expected stable|nightly) — using REF $REF"
    rm -f "$STATE_DIR/channel"
  fi
  # Metered-link guard (set per node in the portal). Remembered across an offline C2.
  local allow_metered=""
  if [ -n "${resp:-}" ]; then
    if [ "$(printf '%s' "$resp" | jq -r '.metered // false' 2>/dev/null || true)" = true ]; then
      printf true > "$STATE_DIR/metered"
    else
      rm -f "$STATE_DIR/metered"
    fi
    allow_metered="$(printf '%s' "$resp" | jq -r '.allow_metered // false' 2>/dev/null || true)"
  fi
  channel="$(cat "$STATE_DIR/channel" 2>/dev/null || true)"
  auto_update="$(cat "$STATE_DIR/auto_update" 2>/dev/null || true)"
  case "$channel" in
    nightly) REF=latest ;;
    stable)  REF=stable ;;
  esac

  local creq="" clast=""
  if [ -n "${resp:-}" ]; then
    creq="$(printf '%s' "$resp" | jq -r '.clean_requested_at // empty' 2>/dev/null || true)"
    [[ "$creq" =~ ^[0-9T:.+Z-]{10,40}$ ]] || creq=""
  fi
  clast="$(cat "$STATE_DIR/last_clean_request" 2>/dev/null || true)"
  if [ -n "$creq" ] && [ "$creq" != "$clast" ]; then
    clean_applied="$creq"; clean_reason="${clean_reason:-C2 request $creq}"
  fi
  if [ -n "$clean_reason" ]; then
    log "clean-up requested ($clean_reason) — aggressive reclaim"
    clean_freed="$(reclaim_disk aggressive)"; clean_result=ok
    log "clean-up freed ${clean_freed} KB ($(free_kb_now) KB free now)"
    [ -n "$clean_applied" ] && printf '%s' "$clean_applied" > "$STATE_DIR/last_clean_request"
  fi

  local last=""; last="$(cat "$STATE_DIR/last_request" 2>/dev/null || true)"
  local new_request=""
  if [ -n "$requested" ] && [ "$requested" != "$last" ]; then
    new_request="$requested"
    reason="${reason:-C2 request $requested}"
  fi
  # A newer release on this node's channel is a reason on its own (node-26#49).
  # Only ever forward, and only between tagged releases: an untagged target
  # (a branch REF, or v1 before its first promotion) still needs a request.
  if [ -z "$reason" ] && [ "$auto_update" = false ]; then
    log "auto-update is off for this node — updating only when asked"
  elif [ -z "$reason" ]; then
    local origin_url target tv iv
    origin_url="$(git remote get-url origin 2>/dev/null || true)"
    if [ "$origin_url" = "$REPO_URL" ] \
       && git -c protocol.allow=never -c protocol.https.allow=always fetch -q --force --tags --prune origin \
       && target="$(resolve_target "$REF")"; then
      tv="$(version_at "$(git rev-parse "$target^{commit}")")"
      iv="$(version_at HEAD)"
      if [ -n "$tv" ] && [ "$(git rev-parse "$target^{commit}")" = "$(cat "$STATE_DIR/failed_release" 2>/dev/null || true)" ]; then
        log "release $tv failed its health gate on this node and was rolled back — waiting for a newer release or a new request"
      elif [ -n "$tv" ] && { [ -z "$iv" ] || semver_gt "$tv" "$iv"; }; then
        reason="release $tv on $REF (installed ${iv:-untagged})"
      fi
    fi
  fi
  if [ -z "$reason" ]; then
    log "no update requested"
    if [ -n "$clean_result" ]; then
      checkin "" "" >/dev/null 2>&1 || log "could not report the clean-up to C2"
    fi
    return 0
  fi

  # ── Update ─────────────────────────────────────────────────────────────
  log "updating ($reason) — repo $REPO_URL @ $REF"
  local result=ok rc=0
  rm -f "$STATE_DIR/last_error"
  do_update || rc=$?
  case "$rc" in
    0) log "update complete: $(git rev-parse --short HEAD)" ;;
    3) result=rolled_back; log "update ROLLED BACK to $(git rev-parse --short HEAD) after failing its health gate" ;;
    4) result=deferred;    log "update DEFERRED: metered link" ;;
    *) result=failed;      log "update FAILED — will retry on the next timer run" ;;
  esac
  # A rollback or a deferral is not "applied": the request stays retryable by a new request/next run.
  if [ -n "$new_request" ] && [ "$result" = ok ]; then
    printf '%s' "$new_request" > "$STATE_DIR/last_request"
  fi
  # Report every update, not just requested ones: an auto-update to a new
  # release (node-26#49) must move the portal's "Last Update" too.
  sha="$(git rev-parse HEAD 2>/dev/null || echo '')"
  checkin "$new_request" "$result" >/dev/null 2>&1 || log "could not report the result to C2"
  [ "$result" = ok ] || [ "$result" = deferred ]
}

do_update() {
  local origin; origin="$(git remote get-url origin)"
  [ "$origin" = "$REPO_URL" ] || { err "git origin '$origin' != configured '$REPO_URL' — refusing"; return 1; }

  # --force: a moved release tag (v1) must replace the local copy.
  git -c protocol.allow=never -c protocol.https.allow=always fetch --force --tags --prune origin \
    || { err "git fetch from $REPO_URL failed"; return 1; }

  local target
  target="$(resolve_target "$REF")" \
    || { err "no usable ref '$REF' on origin (missing, or not signed by a key in $SIGNERS)"; return 1; }
  if signing_enforced; then
    [[ "$target" == refs/tags/* ]] && tag_is_signed "${target#refs/tags/}" \
      || { err "target $target is not a signed release tag — refusing"; return 1; }
  fi
  local old new
  old="$(git rev-parse HEAD)"; new="$(git rev-parse "$target^{commit}")"
  # Forward only: a replayed old signed release must not roll a node back to
  # code with a known hole. A real rollback is a new signed release.
  if signing_enforced && [ "$old" != "$new" ] && ! git merge-base --is-ancestor "$old" "$new" 2>/dev/null; then
    err "target ${new:0:12} is not ahead of installed ${old:0:12} — refusing a rollback"; return 1
  fi

  # Last-known-good: before the first change, note what is running now (cheaply,
  # no waiting) so a rollback can prove its target, and remember how to run it.
  [ -s "$STATE_DIR/last_good" ] || { containers_ok && printf '%s' "$old" > "$STATE_DIR/last_good" || true; }
  if [ "$old" != "$new" ]; then
    printf '%s' "$old" > "$STATE_DIR/prev_sha"
    grep -E '^DRB_TAG_[A-Z_]+=src-[0-9a-f]{40}$' .env 2>/dev/null | cut -d= -f2 > "$STATE_DIR/prev_pins" || true
    printf '%s %s %s' "$(envget IMAGE_REGISTRY)" "$(envget DOCKER_ORG)" "$(envget DOCKER_REPO)" > "$STATE_DIR/prev_source"
  fi

  # Image sources, tried in order (node-26#53, server-26#318). Hardcoded here,
  # never taken from C2 or the target commit. Every image is pinned to the
  # git tree hash of its own source, so both sources serve the same build.
  # ghcr.io is primary: the home-uplink Gitea registry is a fallback only.
  local -a SOURCES=("ghcr.io logn133 drb-node" "git.vpn.cusano.net logan node-26")
  local env_src
  env_src="$(envget IMAGE_REGISTRY) $(envget DOCKER_ORG) $(envget DOCKER_REPO)"
  if [ "$env_src" != "  " ] && ! printf '%s\n' "${SOURCES[@]}" | grep -qxF "$env_src"; then
    # A custom install's own registry: tried, but last, after the official two.
    [[ "$env_src" =~ ^[A-Za-z0-9.:-]+\ [A-Za-z0-9._-]+\ [A-Za-z0-9._/-]+$ ]] && SOURCES+=("$env_src")
  fi

  # Image pins for the TARGET commit (node-26#19): each image is tagged with
  # the git tree hash of its own source directory, so the images always match
  # the code being checked out. The helper is read from the target commit so
  # its service list matches the target's compose file.
  # Read into a variable, not `source <(...)`: a failed `git show` must leave
  # pin=0 rather than "succeed" with no functions defined.
  local pin=0 helper
  if git cat-file -e "$new:scripts/image-tags.sh" 2>/dev/null; then
    helper="$(git show "$new:scripts/image-tags.sh")" && [ -n "$helper" ] && eval "$helper" \
      && declare -F drb_image_tags drb_images_present drb_pin_image_tags >/dev/null && pin=1
  fi
  [ "$pin" = 1 ] || log "target ${new:0:12} predates image pinning — using its compose file's default tags"

  if [ "$BUILD" != 1 ]; then
    # Pull BEFORE checkout. The app code is bind-mounted from the checkout
    # (install.sh D3) and edge-node runs uvicorn --reload, so checking out first
    # would run the new code on the old images for as long as the pull takes —
    # or for good, if the pinned images don't exist. Pulling against the
    # target's own compose file means a failed pull changes nothing. It is
    # written next to the real one so its relative paths (.env, env_file,
    # build contexts) resolve exactly the same way.
    local tfile="$INSTALL_DIR/.drb-update-compose.yml" pulled="" src tried=""
    git show "$new:docker-compose.yml" > "$tfile" || { rm -f "$tfile"; err "could not read docker-compose.yml at ${new:0:12}"; return 1; }
    local -a tc=(-f "$tfile" --project-directory "$INSTALL_DIR")
    # Metered link (portal setting): never start a multi-GB pull unasked. Free if
    # every pinned image is already local; an admin's per-node "allow metered"
    # update overrides it. Nothing is changed, and the request stays pending.
    if [ "$(cat "$STATE_DIR/metered" 2>/dev/null || true)" = true ] && [ "$allow_metered" != true ]; then
      if ! ( export IMAGE_REGISTRY="$(envget IMAGE_REGISTRY)" DOCKER_ORG="$(envget DOCKER_ORG)" DOCKER_REPO="$(envget DOCKER_REPO)"
             [ "$pin" = 1 ] && while IFS= read -r l; do export "$l"; done < <(drb_image_tags "$INSTALL_DIR" "$new")
             [ "$pin" = 1 ] && drb_images_present "${tc[@]}" ); then
        rm -f "$tfile"
        err "deferred: this node is on a metered link and the new images are not downloaded yet"
        return 4
      fi
    fi
    for src in "${SOURCES[@]}"; do
      local s_reg s_org s_repo
      read -r s_reg s_org s_repo <<< "$src"
      if (
        export IMAGE_REGISTRY="$s_reg" DOCKER_ORG="$s_org" DOCKER_REPO="$s_repo"
        if [ "$pin" = 1 ]; then
          while IFS= read -r l; do export "$l"; done < <(drb_image_tags "$INSTALL_DIR" "$new")
        fi
        docker compose "${tc[@]}" pull --quiet || exit 1
        if [ "$pin" = 1 ]; then drb_images_present "${tc[@]}" || exit 1; fi
      ); then pulled="$src"; break; fi
      log "images for ${new:0:12} not available from $s_reg/$s_org/$s_repo — trying the next source"
      tried="$tried $s_reg"
    done
    rm -f "$tfile"
    # A failed pull can leave layers behind on a near-full disk; the old
    # containers were never touched, so drop only what nothing uses.
    [ -n "$pulled" ] || docker image prune -f >/dev/null 2>&1 || true
    [ -n "$pulled" ] || { err "images for ${new:0:12} not available from any source (tried:$tried) — nothing changed"; return 1; }
    read -r s_reg s_org s_repo <<< "$pulled"
    # Run what was pulled: the .env names the source that actually had it.
    _env_set "$INSTALL_DIR/.env" IMAGE_REGISTRY "$s_reg" && _env_set "$INSTALL_DIR/.env" DOCKER_ORG "$s_org" \
      && _env_set "$INSTALL_DIR/.env" DOCKER_REPO "$s_repo" || { err "could not write image source to .env"; return 1; }
    [ "$s_reg" = "${SOURCES[0]%% *}" ] || log "WARNING: running images from fallback source $s_reg"
  fi

  if [ "$old" != "$new" ]; then
    git -c advice.detachedHead=false checkout --force --detach "$new" || { err "git checkout ${new:0:12} failed"; return 1; }
    log "checked out $REF: ${old:0:12} -> ${new:0:12}"
    # Units/conf may have changed with the new scripts.
    bash scripts/install-updater.sh --refresh || log "unit refresh failed (continuing with the old units)"
  fi

  if [ "$pin" = 1 ]; then
    drb_pin_image_tags "$INSTALL_DIR/.env" "$INSTALL_DIR" "$new" || { err "could not write image pins to .env"; return 1; }
  fi

  # The release this node now runs, for its checkin (node-26#49).
  local ver; ver="$(version_at "$new")"
  sed -i '/^DRB_VERSION=/d' "$INSTALL_DIR/.env"
  printf 'DRB_VERSION=%s\n' "${ver:-untagged}" >> "$INSTALL_DIR/.env"

  if [ "$BUILD" = 1 ]; then
    docker compose build || { err "docker compose build failed"; return 1; }   # tags the local builds with the same pins
  fi
  # --force-recreate: app code is bind-mounted from the checkout (install.sh
  # D3), so a code-only change also needs every container restarted.
  GATE_T0="$SECONDS"
  local up_ok=1 gate=bad
  docker compose up -d --no-build --force-recreate --remove-orphans || { err "docker compose up failed"; up_ok=0; }
  [ "$up_ok" = 1 ] && gate="$(health_gate)"
  case "$gate" in
    ok)       log "health gate passed — ${new:0:12} is last-known-good"; prove_release ;;
    unproven) log "health gate: containers healthy but C2 could not confirm — ${new:0:12} stays on probation, previous images kept"
              printf '%s' "$new" > "$STATE_DIR/probation" ;;
    *)        err "health gate failed for ${new:0:12} (containers not healthy, or C2 does not see this node check in)"
              if [ "$old" != "$new" ] && do_rollback; then return 3; fi
              return 1 ;;
  esac
  return 0
}

if [ "${1:-}" = --self-test ]; then selftest; else main "$@"; fi
