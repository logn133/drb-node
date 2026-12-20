# Node health telemetry (checkin `health` block, WP-6)

Published every 30 s inside `nodes/{id}/checkin` as `health{}`; C2 stores it whole on the node doc as `health` plus `health_updated` (ISO). Null = unknown/not applicable; the key is omitted only where noted.

| Field | Unit | Meaning |
|---|---|---|
| last_audio_age_s | s | since the recorder last heard non-silent audio (null = never since start) |
| last_call_age_s | s | since the control channel last reported a call (null = none) |
| recorder_capturing | bool | PulseAudio capture alive |
| decode.control_channel_locked | bool/null | TSBK seen in last 15 s; null on analog/conventional |
| decode.last_tsbk_age_s, console_age_s | s | decoder / OP25 console staleness |
| decode.nacs_heard, encrypted_channels, frames_decoded | list, n, n | conventional NACs (#33: compare to expected), encrypted count, frame counter if OP25 gives one |
| sdr_serials_now | list | serials enumerated right now (null = unreachable) |
| op25_health | obj | healthy, problems[], multi_rx, liquidsoap, liquidsoap_restarts (since op25 container start), gave_up, uptime_s (a drop = container restarted) |
| self_heal_events | n | transitions + liquidsoap restarts seen since edge-node start |
| process_uptime_s / host_uptime_s / boot_time_epoch | s / s / epoch | boot_time change = host rebooted |
| cpu_temp_c | C | hottest thermal zone; null when none |
| throttled_flags | list | Pi only (undervoltage_now/occurred, throttled_*, freq_capped_*, soft_temp_limit_*); key omitted on x86 |
| clock_offset_s | s | only if WP-5 provides it |

Not available from inside containers: boot count and last reboot reason (need the WP-1 host agent).
Self-heal actions (liquidsoap restart, give-up, op25 chain unhealthy/recovered) also arrive as WARNING/ERROR entries tagged `[self-heal]` on the `nodes/{id}/logs` uplink.
