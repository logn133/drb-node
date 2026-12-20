#!/usr/bin/env bash
#
# DRB node host agent (remote-ops WP-1). Runs as root from systemd:
#   drb-hostd.path -> fires when the edge-node container drops a request file
#                     <install>/configs/hostd/requests/<id>.req
#   drb-hostd.service runs this script, which handles every pending request.
# Same pattern as drb-update.sh; installed/refreshed by install-updater.sh.
#
# SECURITY MODEL
#   The request file is written by the (unprivileged, possibly compromised)
#   edge-node container and is treated as hostile data:
#   * Only a FIXED allowlist of verbs exists (reboot, diagnostics, usb-reset,
#     restart-service, clean). Nothing from a request is ever passed to a shell,
#     eval'd, used as a path, or expanded: every value is matched against a
#     strict regex/enum and then used only as a quoted argument of a fixed
#     command. No verb takes a command, file path, URL or flag.
#   * Request file: regular file (not a symlink), <= 512 bytes, only lines
#     `verb=...` and `arg=...` with values matching [A-Za-z0-9._:-]{0,64}.
#     File name must be <id>.req with id [A-Za-z0-9]{8,32}. Anything else is
#     rejected, logged (sanitised) and deleted. Content is never echoed raw.
#   * Requests older than 10 min are expired (an offline node must not act on
#     a stale reboot when it reconnects); an id that already has a result is a
#     replay and is dropped.
#   * Rate limits: per-verb minimum interval + 20 requests/hour overall.
#     Reboot has a boot-loop guard: refused within 15 min of boot and after 2
#     agent-initiated reboots in 6 h.
#   * Disruptive verbs are refused while the updater holds its lock.
#   * Output goes ONLY to root-owned /var/lib/drb-hostd/out (bind-mounted
#     read-only into edge-node), so the container cannot swap a symlink under a
#     root write. Every output is size-capped; old results are pruned.
#   * Every request is appended to /var/lib/drb-hostd/actions.log (root-only;
#     rotated at 1 MiB; chattr +a when the filesystem supports it).
#   * usb-reset only touches USB devices whose vendor:product is in the SDR
#     list below, never hubs/disks. Diagnostics never read credentials.
# FAIL SAFE: any error -> a "failed" result and exit 0. The agent never
# restarts itself, never edits updater/config files, never blocks boot.
#
# Request/response interface: see Client/docs/HOSTD.md.
set -uo pipefail

# Known SDR dongles: RTL-SDR (0bda:2832, 0bda:2838), Airspy (1d50:60a1), HackRF (1d50:6089).
SDR_IDS=" 0bda:2832 0bda:2838 1d50:60a1 1d50:6089 "
SERVICES=" icecast op25 secondary-sdr edge-node "
MAX_REQ_BYTES=512
MAX_AGE=600
MAX_PER_RUN=10
MAX_PER_HOUR=20
DIAG_SECTION_BYTES=24576
DIAG_TOTAL_BYTES=262144
KEEP_OUT=40

main() {
  local CONF="${DRB_HOSTD_CONF:-/etc/drb/updater.conf}"
  local STATE="${DRB_HOSTD_STATE:-/var/lib/drb-hostd}"
  local OUT="$STATE/out"
  local SYSFS="${DRB_HOSTD_SYSFS:-/sys/bus/usb/devices}"
  local UPTIME_FILE="${DRB_HOSTD_UPTIME:-/proc/uptime}"
  local UPD_LOCK="${DRB_HOSTD_UPDATER_LOCK:-/run/drb-update.lock}"
  local LOCK="${DRB_HOSTD_LOCK:-/run/drb-hostd.lock}"
  local INSTALL_DIR
  INSTALL_DIR="$(grep -E '^INSTALL_DIR=' "$CONF" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  [[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "drb-hostd: bad INSTALL_DIR in $CONF" >&2; return 0; }
  local REQ_DIR="$INSTALL_DIR/configs/hostd/requests"

  umask 022
  mkdir -p "$STATE" "$OUT" 2>/dev/null; chmod 755 "$STATE" "$OUT" 2>/dev/null
  exec 8>"$LOCK" && flock -n 8 || return 0
  [ -d "$REQ_DIR" ] && [ ! -L "$REQ_DIR" ] || return 0

  local ALOG="$STATE/actions.log"
  [ -f "$ALOG" ] || { : > "$ALOG"; chattr +a "$ALOG" 2>/dev/null || true; }

  clean_str() { printf '%s' "$1" | tr -c 'A-Za-z0-9._:-' '_' | head -c 40; }
  alog() {  # alog ID VERB ARG STATUS
    if [ -f "$ALOG" ] && [ "$(stat -c %s "$ALOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
      chattr -a "$ALOG" 2>/dev/null || true
      mv -f "$ALOG" "$ALOG.1" 2>/dev/null; : > "$ALOG"; chattr +a "$ALOG" 2>/dev/null || true
    fi
    printf '%s id=%s verb=%s arg=%s status=%s\n' "$(date -u +%FT%TZ)" "$(clean_str "$1")" \
      "$(clean_str "$2")" "$(clean_str "$3")" "$(clean_str "$4")" >> "$ALOG" 2>/dev/null || true
    tail -n 100 "$ALOG" 2>/dev/null > "$OUT/actions.tail.tmp" && mv -f "$OUT/actions.tail.tmp" "$OUT/actions.tail"
  }
  result() {  # result ID VERB STATUS MESSAGE [ARTIFACT]
    local tmp="$OUT/.$1.tmp"
    jq -nc --arg id "$1" --arg verb "$2" --arg st "$3" --arg msg "$4" --arg art "${5:-}" \
      --arg ts "$(date -u +%FT%TZ)" \
      '{id:$id,verb:$verb,status:$st,message:$msg,finished_at:$ts} + (if $art != "" then {artifact:$art} else {} end)' \
      > "$tmp" 2>/dev/null && mv -f "$tmp" "$OUT/$1.json"
    chmod 644 "$OUT/$1.json" 2>/dev/null || true
  }
  now() { date +%s; }

  # -- rate limits -------------------------------------------------------
  min_interval() {
    case "$1" in reboot) echo 600 ;; diagnostics) echo 60 ;; usb-reset) echo 30 ;;
      restart-service) echo 30 ;; clean) echo 300 ;; *) echo 60 ;; esac
  }
  rate_ok() {  # rate_ok VERB -> 0 when allowed (and records the attempt)
    local v="$1" t last cnt
    t="$(now)"
    last="$(cat "$STATE/last-$v" 2>/dev/null || echo 0)"; [[ "$last" =~ ^[0-9]+$ ]] || last=0
    [ $(( t - last )) -ge "$(min_interval "$v")" ] || return 1
    # hourly window: one epoch per line, keep the last hour
    { cat "$STATE/window" 2>/dev/null || true; } | awk -v n="$t" 'n-$1 < 3600' > "$STATE/window.tmp"
    cnt="$(wc -l < "$STATE/window.tmp" | tr -d ' ')"
    [ "${cnt:-0}" -lt "$MAX_PER_HOUR" ] || { mv -f "$STATE/window.tmp" "$STATE/window"; return 1; }
    echo "$t" >> "$STATE/window.tmp"; mv -f "$STATE/window.tmp" "$STATE/window"
    echo "$t" > "$STATE/last-$v"
    return 0
  }
  updater_busy() { [ -e "$UPD_LOCK" ] && ! flock -n "$UPD_LOCK" true 2>/dev/null; }

  # -- verbs -------------------------------------------------------------
  cap() { head -c "$DIAG_SECTION_BYTES"; }
  sect() {  # sect NAME cmd... : bounded, timed section into the bundle
    local name="$1"; shift
    { printf '\n=== %s ===\n' "$name"; timeout 20 "$@" 2>&1 | cap; } >> "$BUNDLE" 2>/dev/null || true
  }

  do_diagnostics() {  # $1 id
    BUNDLE="$OUT/diag-$1.txt"
    : > "$BUNDLE"
    printf 'drb-hostd diagnostics %s node=%s\n' "$(date -u +%FT%TZ)" "$(hostname 2>/dev/null)" >> "$BUNDLE"
    sect uptime uptime
    sect date date -u
    sect timedatectl timedatectl
    sect df df -h
    sect df-inodes df -i
    sect "du top consumers" bash -c 'du -xk --max-depth=2 /var/lib/docker /var/log "$0" 2>/dev/null | sort -rn | head -25' "$INSTALL_DIR"
    sect "docker ps" docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'
    sect "docker restart counts" bash -c "docker ps -aq | xargs -r docker inspect -f '{{.Name}} restarts={{.RestartCount}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}}'"
    sect "docker logs (compose, tail)" docker compose -f "$INSTALL_DIR/docker-compose.yml" --project-directory "$INSTALL_DIR" logs --no-color --tail 60
    sect "journal (tail)" journalctl -n 150 --no-pager -o short-iso
    sect "journal warnings (tail)" journalctl -p warning -n 80 --no-pager -o short-iso
    sect "dmesg (tail)" bash -c 'dmesg -T 2>/dev/null | tail -100'
    sect lsusb lsusb
    sect "throttling" bash -c 'command -v vcgencmd >/dev/null && vcgencmd get_throttled || echo "n/a (not a Pi)"'
    sect "temperature" bash -c 'command -v vcgencmd >/dev/null && vcgencmd measure_temp || cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null || echo n/a'
    sect memory free -m
    sect "updater state" bash -c 'ls -l /var/lib/drb-update 2>/dev/null; cat /var/lib/drb-update/last_error 2>/dev/null'
    sect "systemd units" systemctl list-units 'drb-*' --no-pager --no-legend
    # Total cap (belt and braces over the per-section cap).
    if [ "$(stat -c %s "$BUNDLE" 2>/dev/null || echo 0)" -gt "$DIAG_TOTAL_BYTES" ]; then
      head -c "$DIAG_TOTAL_BYTES" "$BUNDLE" > "$BUNDLE.tmp" && mv -f "$BUNDLE.tmp" "$BUNDLE"
    fi
    chmod 644 "$BUNDLE" 2>/dev/null || true
    result "$1" diagnostics ok "bundle written" "diag-$1.txt"
  }

  do_reboot() {  # $1 id
    local up reb t
    t="$(now)"
    up="$(cut -d. -f1 "$UPTIME_FILE" 2>/dev/null || echo 0)"; [[ "$up" =~ ^[0-9]+$ ]] || up=0
    if [ "$up" -lt 900 ]; then result "$1" reboot rejected "boot-loop guard: up only ${up}s (<900s)"; return; fi
    { cat "$STATE/reboots" 2>/dev/null || true; } | awk -v n="$t" 'n-$1 < 21600' > "$STATE/reboots.tmp"
    reb="$(wc -l < "$STATE/reboots.tmp" | tr -d ' ')"
    if [ "${reb:-0}" -ge 2 ]; then
      mv -f "$STATE/reboots.tmp" "$STATE/reboots"
      result "$1" reboot rejected "boot-loop guard: 2 reboots in the last 6h"; return
    fi
    echo "$t" >> "$STATE/reboots.tmp"; mv -f "$STATE/reboots.tmp" "$STATE/reboots"
    sync
    result "$1" reboot ok "reboot issued; node will be offline briefly"
    systemctl reboot >/dev/null 2>&1 || result "$1" reboot failed "systemctl reboot failed"
  }

  do_usb_reset() {  # $1 id, $2 arg
    local arg="$2" want_serial="" want_vp="" d vp ser matches=() n
    if [[ "$arg" =~ ^serial:([A-Za-z0-9_-]{1,32})$ ]]; then want_serial="${BASH_REMATCH[1]}"
    elif [[ "$arg" =~ ^([0-9a-f]{4}:[0-9a-f]{4})$ ]]; then want_vp="${BASH_REMATCH[1]}"
    else result "$1" usb-reset rejected "arg must be serial:<serial> or <vid>:<pid>"; return; fi
    [ -z "$want_vp" ] || case "$SDR_IDS" in *" $want_vp "*) ;; *)
      result "$1" usb-reset rejected "vendor:product not in the SDR allowlist"; return ;; esac
    for d in "$SYSFS"/[0-9]*-[0-9]*; do
      [ -d "$d" ] && [ ! -L "$d" ] || continue
      case "$(basename "$d")" in *:*) continue ;; esac   # interfaces, not devices
      vp="$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)"
      case "$SDR_IDS" in *" $vp "*) ;; *) continue ;; esac
      ser="$(cat "$d/serial" 2>/dev/null)"
      if [ -n "$want_serial" ]; then [ "$ser" = "$want_serial" ] || continue
      else [ "$vp" = "$want_vp" ] || continue; fi
      matches+=("$d")
    done
    n="${#matches[@]}"
    if [ "$n" -eq 0 ]; then result "$1" usb-reset failed "no matching SDR on the USB bus"; return; fi
    if [ "$n" -gt 1 ]; then result "$1" usb-reset rejected "$n devices match; use serial:<serial>"; return; fi
    d="${matches[0]}"
    [ -w "$d/authorized" ] || { result "$1" usb-reset failed "device has no writable authorized attribute"; return; }
    echo 0 > "$d/authorized" 2>/dev/null; sleep "${DRB_HOSTD_USB_DELAY:-2}"; echo 1 > "$d/authorized" 2>/dev/null
    result "$1" usb-reset ok "re-enumerated $(basename "$d"); restart op25 if audio does not return"
  }

  do_restart() {  # $1 id, $2 service
    case "$SERVICES" in *" $2 "*) ;; *) result "$1" restart-service rejected "service not in allowlist"; return ;; esac
    if timeout 180 docker compose -f "$INSTALL_DIR/docker-compose.yml" --project-directory "$INSTALL_DIR" \
         restart "$2" >/dev/null 2>&1; then
      result "$1" restart-service ok "restarted $2"
    else
      result "$1" restart-service failed "docker compose restart $2 failed"
    fi
  }

  do_clean() {  # $1 id, $2 tier
    case "$2" in
      aggressive)  # hand over to the updater's aggressive tier (sentinel is a bare flag)
        if : > "$INSTALL_DIR/configs/clean-requested" 2>/dev/null; then
          result "$1" clean ok "aggressive clean delegated to the updater; outcome is in its next check-in (clean_*)"
        else result "$1" clean failed "could not queue the updater clean"; fi ;;
      normal)      # same safe subset as the updater's normal tier
        docker builder prune -af >/dev/null 2>&1 || true
        docker image prune -f >/dev/null 2>&1 || true
        journalctl --vacuum-size=100M >/dev/null 2>&1 || true
        apt-get clean >/dev/null 2>&1 || true
        result "$1" clean ok "normal clean done (build cache, dangling images, journal, apt cache)" ;;
      *) result "$1" clean rejected "tier must be normal or aggressive" ;;
    esac
  }

  # -- main loop ---------------------------------------------------------
  local f id verb arg line k v size n=0 bad age mt
  for f in "$REQ_DIR"/*; do
    [ -e "$f" ] || [ -L "$f" ] || continue
    n=$((n + 1))
    id="$(basename "$f")"; id="${id%.req}"
    if [ "$n" -gt "$MAX_PER_RUN" ]; then rm -f -- "$f"; alog "$id" - - dropped_flood; continue; fi
    if [[ "$(basename "$f")" != *.req ]] || ! [[ "$id" =~ ^[A-Za-z0-9]{8,32}$ ]]; then
      rm -f -- "$f"; alog "$id" - - rejected_name; continue
    fi
    if [ -L "$f" ] || [ ! -f "$f" ]; then rm -f -- "$f"; result "$id" - rejected "not a regular file"; alog "$id" - - rejected_type; continue; fi
    if [ -e "$OUT/$id.json" ]; then rm -f -- "$f"; alog "$id" - - replay_dropped; continue; fi
    size="$(stat -c %s "$f" 2>/dev/null || echo 99999)"
    mt="$(stat -c %Y "$f" 2>/dev/null || echo 0)"; age=$(( $(now) - mt ))
    verb="" arg="" bad=""
    if [ "$size" -gt "$MAX_REQ_BYTES" ]; then bad="request too large"
    else
      while IFS= read -r line || [ -n "$line" ]; do
        [ -n "$line" ] || continue
        k="${line%%=*}"; v="${line#*=}"
        if [[ "$line" != *=* ]] || ! [[ "$v" =~ ^[A-Za-z0-9._:-]{0,64}$ ]]; then bad="malformed line"; break; fi
        case "$k" in
          verb) [ -z "$verb" ] && verb="$v" || { bad="duplicate verb"; break; } ;;
          arg)  [ -z "$arg" ] && arg="$v" || { bad="duplicate arg"; break; } ;;
          *) bad="unknown key"; break ;;
        esac
      done < <(head -c "$MAX_REQ_BYTES" "$f" 2>/dev/null)
    fi
    rm -f -- "$f"
    if [ -n "$bad" ]; then result "$id" - rejected "$bad"; alog "$id" - - "rejected_$bad"; continue; fi
    if [ "$age" -gt "$MAX_AGE" ]; then result "$id" "$verb" expired "request older than ${MAX_AGE}s"; alog "$id" "$verb" "$arg" expired; continue; fi
    case "$verb" in
      reboot|diagnostics) [ -z "$arg" ] || { result "$id" "$verb" rejected "verb takes no arg"; alog "$id" "$verb" "$arg" rejected_arg; continue; } ;;
      usb-reset|restart-service|clean) [ -n "$arg" ] || { result "$id" "$verb" rejected "arg required"; alog "$id" "$verb" - rejected_arg; continue; } ;;
      *) result "$id" "$(clean_str "$verb")" rejected "verb not in allowlist"; alog "$id" "$verb" "$arg" rejected_verb; continue ;;
    esac
    if ! rate_ok "$verb"; then result "$id" "$verb" rate_limited "too many requests; retry later"; alog "$id" "$verb" "$arg" rate_limited; continue; fi
    if [ "$verb" != diagnostics ] && updater_busy; then
      result "$id" "$verb" rejected "updater is running; retry in a few minutes"; alog "$id" "$verb" "$arg" updater_busy; continue
    fi
    alog "$id" "$verb" "$arg" started
    case "$verb" in
      diagnostics)     do_diagnostics "$id" ;;
      reboot)          do_reboot "$id" ;;
      usb-reset)       do_usb_reset "$id" "$arg" ;;
      restart-service) do_restart "$id" "$arg" ;;
      clean)           do_clean "$id" "$arg" ;;
    esac
    alog "$id" "$verb" "$arg" done
  done

  # Prune old results/bundles (newest KEEP_OUT of each kind kept).
  ls -1t "$OUT"/*.json 2>/dev/null | tail -n +$((KEEP_OUT + 1)) | while IFS= read -r p; do rm -f -- "$p"; done
  ls -1t "$OUT"/diag-*.txt 2>/dev/null | tail -n +11 | while IFS= read -r p; do rm -f -- "$p"; done
  return 0
}

main "$@"
exit 0
