# Host agent (drb-hostd) — interface and security model

Root unit `drb-hostd.path` + `drb-hostd.service` run `scripts/drb-hostd.sh` whenever a request file
appears. Installed and refreshed by `scripts/install-updater.sh` (so every update, including
`--refresh` from drb-update.sh, delivers it with no site visit). Needs systemd; non-fatal if absent.

## Interface (for WP-2 command framework / WP-6 telemetry)
Use `app/internal/hostd_client.py`: `available()`, `submit(verb, arg="") -> id`, `result(id)`, `read_artifact(result)`.
- Request: `<install>/configs/hostd/requests/<id>.req` (container: `/configs/hostd/requests/`). `id` is
  `[A-Za-z0-9]{8,32}`. Content: `verb=<verb>` and optional `arg=<arg>` lines, values `[A-Za-z0-9._:-]{0,64}`, max 512 bytes.
  Write `.<id>.tmp` then rename (dotfiles are ignored).
- Response: `/hostd/<id>.json` (host `/var/lib/drb-hostd/out/`, read-only mount):
  `{id, verb, status, message, finished_at, artifact?}`; status is `ok|failed|rejected|rate_limited|expired`.
  Bundles: `/hostd/diag-<id>.txt` (<=256 KiB). `/hostd/actions.tail` = last 100 action-log lines.
  Results appear within about a second (path unit); poll. Nothing at `/hostd` = agent not installed yet
  (old node): report "host agent unavailable", do not retry forever.
- Verbs: `reboot`; `diagnostics`; `usb-reset` arg `serial:<serial>` or `<vid>:<pid>` (SDR dongles only);
  `restart-service` arg icecast|op25|secondary-sdr|edge-node; `clean` arg `normal` (build cache, dangling
  images, journal, apt cache) or `aggressive` (delegates to the updater's tier via its `clean-requested`
  sentinel; outcome reported in the updater check-in `clean_*` fields).
  A `reboot` result of `ok` is written just before the reboot; `restart-service edge-node` kills the requester,
  so WP-2 must treat a missing result after restart as "check again after reconnect".

## Security model
May ask: only the five verbs above with enum/regex-validated args. May NOT: pass commands, paths, URLs, flags,
service names outside the list, or read anything back except the capped outputs. Defences: regex validation
(never shell-expanded), regular-file/no-symlink check, 512 B cap, 10-min expiry, replay drop, per-verb interval
(reboot 10 min, diagnostics 60 s, usb 30 s, restart 30 s, clean 5 min) + 20/hour overall, max 10 requests per run,
boot-loop guard (no reboot within 15 min of boot or after 2 agent reboots in 6 h), disruptive verbs refused while
the updater runs, root-owned read-only output dir (no symlink swap under a root write), append-only
`/var/lib/drb-hostd/actions.log` (rotated at 1 MiB). Diagnostics read no credential files. Residual risk: a
compromised container can still trigger allowed verbs within the rate limits (DoS, bounded); the agent file itself
comes from the signed-tag checkout, same trust as drb-update.sh.
