"""
node-26#15 — Client/scripts/drb-update.sh, the host-level updater.

Runs the real script with stub git/docker/curl on PATH, so what is checked is
the script's decision logic and its security guards: it only updates when
asked (MQTT sentinel or a new C2 request), never takes anything but "update
now" from C2, refuses a mismatched git origin or registry, and keeps node
credentials off curl's argv.
"""
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "drb-update.sh"

pytestmark = pytest.mark.skipif(
    not (SCRIPT.exists() and shutil.which("bash") and shutil.which("jq") and shutil.which("flock")),
    reason="needs the repo's scripts/ (absent inside the image) plus bash, jq and flock",
)

REPO = "https://git.example.net/logan/node-26.git"
OLD, NEW, TREE = "a" * 40, "b" * 40, "c" * 40
REPO_ROOT = SCRIPT.parents[1]

STUB_GIT = r'''#!/usr/bin/env bash
echo "git $*" >> "$STUB/calls"
while [ "$1" = -c ] || [ "$1" = -C ]; do shift 2; done
case "$1" in
  --version) echo "git version ${STUB_GIT_VERSION:-2.39.5}" ;;
  rev-parse)
    if [ "$2" = HEAD ]; then cat "$STUB/head"
    elif [ "$2" = --verify ]; then echo "$STUB_TREE"   # tree hash of <commit>:<dir>
    else echo "$STUB_NEW"; fi ;;
  remote) echo "$STUB_ORIGIN" ;;
  fetch) exit 0 ;;
  show-ref) [ "$4" = "refs/tags/v1" ] ;;
  cat-file)
    if [ "$2" = tag ]; then   # signed `tag` header; STUB_TAG_HEADER forges a relabel
      echo "object $STUB_NEW"; echo "tag ${STUB_TAG_HEADER:-${3#refs/tags/}}"
    else [ -z "${STUB_NO_PIN:-}" ]; fi ;;   # target has scripts/image-tags.sh
  merge-base) [ -z "${STUB_NOT_AHEAD:-}" ] ;;
  show) case "$2" in
          *:scripts/image-tags.sh) cat "$STUB_REPO/scripts/image-tags.sh" ;;
          *:docker-compose.yml) cat "$STUB_REPO/docker-compose.yml" ;;
        esac ;;
  checkout) echo "${@: -1}" > "$STUB/head" ;;
  verify-tag) grep -qxF "${2#refs/tags/}" "$STUB/signed" 2>/dev/null ;;
  tag)
    if [ "$2" = --points-at ]; then
      if [ "$3" = HEAD ] || [ "$3" = "$STUB_OLD" ]; then cat "$STUB/tags_head" 2>/dev/null; else cat "$STUB/tags_new" 2>/dev/null; fi
    else cat "$STUB/tags_all" 2>/dev/null; fi
    exit 0 ;;
  *) exit 0 ;;
esac
'''
STUB_DOCKER = r'''#!/usr/bin/env bash
echo "docker $*" >> "$STUB/calls"
case "$*" in *" pull"*)
  echo "pull-from $IMAGE_REGISTRY/$DOCKER_ORG/$DOCKER_REPO" >> "$STUB/calls"
  case " ${STUB_PULL_FAIL:-} " in *" $IMAGE_REGISTRY "*) exit 1 ;; esac ;;
esac
case "$*" in
  *"config --images"*) echo "reg.example/edge-node:$STUB_PULLED_TAG" ;;
  "image inspect"*) [ -z "${STUB_MISSING_IMAGE:-}" ] || exit 1
                    [ -z "${STUB_MISSING_AFTER_UP:-}" ] || [ ! -e "$STUB/upped" ] || exit 1 ;;
  "info"*) echo "${STUB_DOCKER_ROOT:-}" ;;
  *"ps -a -q"*) printf '%s\n' ${STUB_PS:-c1 c2} ;;
  "inspect"*) echo "${STUB_INSPECT:-running healthy}" ;;
  *" up "*) touch "$STUB/upped"; [ -z "${STUB_UP_FAIL:-}" ] || exit 1
            [ -z "${STUB_UP_FAIL_ONCE:-}" ] || [ -e "$STUB/up_done" ] || { touch "$STUB/up_done"; echo "up-failed-once" >> "$STUB/calls"; exit 1; } ;;
  "images"*) printf '%s\n' ${STUB_IMAGES:-} ;;
esac
exit 0
'''
STUB_CURL = r'''#!/usr/bin/env bash
echo "curl $*" >> "$STUB/calls"
for a in "$@"; do case "$a" in @*) cat "${a#@}" >> "$STUB/headers" ;; esac; done
cat "$STUB/response"
'''


def _exe(path: Path, body: str):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def env(tmp_path):
    stub = tmp_path / "stub"
    bindir = stub / "bin"
    bindir.mkdir(parents=True)
    _exe(bindir / "git", STUB_GIT)
    _exe(bindir / "docker", STUB_DOCKER)
    _exe(bindir / "curl", STUB_CURL)
    (stub / "head").write_text(OLD + "\n")
    (stub / "calls").write_text("")
    (stub / "response").write_text(json.dumps({"update_requested_at": None}))

    inst = tmp_path / "node"
    (inst / ".git").mkdir(parents=True)
    (inst / "configs").mkdir()
    (inst / ".env").write_text(
        "NODE_ID=node-7\nC2_URL=https://api.example.net\nIMAGE_REGISTRY=git.example.net\n"
    )
    (inst / "configs" / "credentials.json").write_text(json.dumps({"api_key": "k" * 64}))
    (inst / "configs" / "pickup_secret").write_text("p" * 48)

    conf = tmp_path / "updater.conf"
    conf.write_text(f"INSTALL_DIR={inst}\nREPO_URL={REPO}\nREF=v1\nREGISTRY=git.example.net\nBUILD=0\n")

    e = dict(os.environ)
    e.update({
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "STUB": str(stub), "STUB_NEW": NEW, "STUB_OLD": OLD, "STUB_ORIGIN": REPO,
        "STUB_TREE": TREE, "STUB_REPO": str(REPO_ROOT), "STUB_PULLED_TAG": f"src-{TREE}",
        "DRB_UPDATER_HEALTH_WAIT": "0", "DRB_UPDATER_HEALTH_STEP": "0",
        "DRB_UPDATER_CONF": str(conf),
        "DRB_UPDATER_STATE": str(tmp_path / "state"),
        "DRB_UPDATER_LOCK": str(tmp_path / "lock"),
        "DRB_UPDATER_SIGNERS": str(tmp_path / "release-signers"),
        "DRB_UPDATER_SIGNING_REQUIRED": str(tmp_path / "signing-required"),
    })
    return {"env": e, "stub": stub, "inst": inst, "conf": conf, "state": tmp_path / "state",
            "signers": tmp_path / "release-signers", "required": tmp_path / "signing-required"}


def _run(env):
    return subprocess.run(["bash", str(SCRIPT)], env=env["env"], capture_output=True, text=True, timeout=30)


def _calls(env):
    return (env["stub"] / "calls").read_text()


def _pulled(calls: str) -> bool:
    return any(line.startswith("docker compose ") and " pull" in line for line in calls.splitlines())


def test_no_request_means_checkin_only(env):
    r = _run(env)
    assert r.returncode == 0, r.stderr
    calls = _calls(env)
    assert "update-check" in calls
    assert "docker" not in calls
    assert "checkout" not in calls


def test_c2_request_updates_once_and_reports(env):
    (env["stub"] / "response").write_text(json.dumps(
        {"update_requested_at": "2026-10-04T12:00:00+00:00", "last_checkin_age_s": 1.0}))
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    calls = _calls(env)
    assert _pulled(calls)
    assert "docker compose up -d --no-build --force-recreate --remove-orphans" in calls
    assert (env["stub"] / "head").read_text().strip() == NEW
    assert '"applied_request_at":"2026-10-04T12:00:00+00:00"' in calls
    assert '"result":"ok"' in calls
    # Same request again: nothing to do.
    (env["stub"] / "calls").write_text("")
    assert _run(env).returncode == 0
    assert "docker" not in _calls(env)


def test_mqtt_sentinel_triggers_update_and_is_consumed(env):
    sentinel = env["inst"] / "configs" / "update-requested"
    sentinel.write_text('{"ref": "evil", "cmd": "rm -rf /"}')
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert not sentinel.exists()
    calls = _calls(env)
    assert _pulled(calls)
    assert "evil" not in calls and "rm -rf" not in calls


def test_update_prunes_build_cache_and_stale_images_after_up(env):
    # node-26#41: the build cache was never pruned and filled node-002's disk.
    # Pruning now waits for the health gate to prove the release (WP-3).
    (env["stub"] / "response").write_text(json.dumps(
        {"update_requested_at": "2026-10-04T12:00:00+00:00", "last_checkin_age_s": 1.0}))
    assert _run(env).returncode == 0
    lines = _calls(env).splitlines()
    up = next(i for i, ln in enumerate(lines) if ln.startswith("docker compose up -d"))
    builder = next(i for i, ln in enumerate(lines) if ln.startswith("docker builder prune -af --filter until="))
    images = next(i for i, ln in enumerate(lines) if ln.startswith("docker image prune -af --filter until="))
    assert up < builder and up < images  # only after the new containers are running


def test_c2_response_is_never_used_as_a_ref_or_command(env):
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": "$(touch /tmp/pwned); main"}))
    r = _run(env)
    assert r.returncode == 0
    assert "docker" not in _calls(env)  # malformed request is ignored, not executed


def test_refuses_when_git_origin_differs(env):
    env["env"]["STUB_ORIGIN"] = "https://attacker.example/node-26.git"
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode != 0
    assert "refusing" in r.stderr
    assert "docker" not in _calls(env)


def _pull_sources(calls: str) -> list:
    return [line.split(" ", 1)[1] for line in calls.splitlines() if line.startswith("pull-from ")]


def test_pulls_from_ghcr_first_and_moves_env_to_it(env):
    # node-26#53: a node installed against the Gitea registry migrates itself.
    (env["inst"] / ".env").write_text("NODE_ID=node-7\nC2_URL=https://api.example.net\n"
                                      "IMAGE_REGISTRY=git.vpn.cusano.net\nDOCKER_ORG=logan\nDOCKER_REPO=node-26\n")
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert _pull_sources(_calls(env)) == ["ghcr.io/logn133/drb-node"]
    e = (env["inst"] / ".env").read_text()
    assert "IMAGE_REGISTRY=ghcr.io\n" in e and "DOCKER_ORG=logn133\n" in e and "DOCKER_REPO=drb-node\n" in e


def test_falls_back_to_gitea_when_ghcr_lacks_images(env):
    env["env"]["STUB_PULL_FAIL"] = "ghcr.io"
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert _pull_sources(_calls(env)) == ["ghcr.io/logn133/drb-node", "git.vpn.cusano.net/logan/node-26"]
    assert "IMAGE_REGISTRY=git.vpn.cusano.net\n" in (env["inst"] / ".env").read_text()
    assert (env["stub"] / "head").read_text().strip() == NEW


def test_no_source_has_images_changes_nothing_and_reports_why(env):
    env["env"]["STUB_PULL_FAIL"] = "ghcr.io git.vpn.cusano.net"
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode != 0
    assert (env["stub"] / "head").read_text().strip() != NEW
    report = [line for line in _calls(env).splitlines() if '"result":"failed"' in line]
    assert report and "not available from any source" in report[-1]


def test_custom_env_registry_is_tried_last_never_first(env):
    (env["inst"] / ".env").write_text("NODE_ID=node-7\nC2_URL=https://api.example.net\n"
                                      "IMAGE_REGISTRY=evil.example\nDOCKER_ORG=x\nDOCKER_REPO=y\n")
    (env["inst"] / "configs" / "update-requested").write_text("")
    _run(env)
    assert _pull_sources(_calls(env))[0] == "ghcr.io/logn133/drb-node"


def test_non_https_repo_in_conf_is_rejected(env):
    env["conf"].write_text(env["conf"].read_text().replace("https://", "http://"))
    r = _run(env)
    assert r.returncode != 0
    assert "git" not in _calls(env)


def test_credentials_go_in_a_header_file_never_argv(env):
    _run(env)
    calls = _calls(env)
    assert "k" * 64 not in calls and "p" * 48 not in calls
    headers = (env["stub"] / "headers").read_text()
    assert f"Authorization: Bearer {'k' * 64}" in headers
    assert f"X-Pickup-Secret: {'p' * 48}" in headers


def test_plain_http_c2_skips_checkin(env):
    (env["inst"] / ".env").write_text("NODE_ID=node-7\nC2_URL=http://api.example.net\nIMAGE_REGISTRY=git.example.net\n")
    r = _run(env)
    assert r.returncode == 0
    assert "curl" not in _calls(env)


# ── node-26#19: images pinned to the target's source tree ─────────────────

def test_pins_images_and_pulls_before_checkout(env):
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    lines = _calls(env).splitlines()
    pull = next(i for i, ln in enumerate(lines) if ln.startswith("docker compose ") and " pull" in ln)
    checkout = next(i for i, ln in enumerate(lines) if ln.startswith("git") and " checkout " in ln)
    assert pull < checkout, "images must be pulled before the new code is checked out"
    dotenv = (env["inst"] / ".env").read_text()
    for var in ("DRB_TAG_EDGE_NODE", "DRB_TAG_OP25", "DRB_TAG_ICECAST", "DRB_TAG_SECONDARY_SDR"):
        assert f"{var}=src-{TREE}\n" in dotenv
    assert dotenv.startswith("NODE_ID=node-7\n")  # existing lines kept
    assert not (env["inst"] / ".drb-update-compose.yml").exists()


def test_missing_pinned_image_changes_nothing(env):
    env["env"]["STUB_MISSING_IMAGE"] = "1"
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode != 0
    assert (env["stub"] / "head").read_text().strip() == OLD
    calls = _calls(env)
    assert " checkout " not in calls
    assert "up -d" not in calls
    assert "DRB_TAG_" not in (env["inst"] / ".env").read_text()


def test_target_without_pinning_still_updates(env):
    env["env"]["STUB_NO_PIN"] = "1"
    (env["inst"] / "configs" / "update-requested").write_text("")
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW
    assert _pulled(_calls(env))
    assert "DRB_TAG_" not in (env["inst"] / ".env").read_text()


# ---------------------------------------------------------------------------
# Releases (node-26#49): a newer version on the node's channel is a reason to
# update by itself, and versions compare per field as integers.
# ---------------------------------------------------------------------------

def _channel(env, ref, all_tags, target_tags, head_tags):
    env["conf"].write_text(env["conf"].read_text().replace("REF=v1", f"REF={ref}"))
    (env["stub"] / "tags_all").write_text("\n".join(all_tags) + "\n")
    (env["stub"] / "tags_new").write_text("\n".join(target_tags) + "\n")
    (env["stub"] / "tags_head").write_text("\n".join(head_tags) + "\n")


def test_latest_channel_installs_a_newer_release_unasked(env):
    # 1.1.10 is newer than 1.1.9: compared as integers, not strings or floats.
    _channel(env, "latest", ["v1", "v1.1.9", "v1.1.10", "v1.1.2"], ["v1.1.10"], ["v1.1.9"])
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "release 1.1.10 on latest (installed 1.1.9)" in r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW
    assert "DRB_VERSION=1.1.10" in (env["inst"] / ".env").read_text()


def test_never_downgrades(env):
    _channel(env, "latest", ["v1.1.9", "v1.2.0"], ["v1.1.9"], ["v1.2.0"])
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "docker" not in _calls(env)


def test_same_release_is_not_reinstalled(env):
    _channel(env, "v1", ["v1", "v1.1.3"], ["v1", "v1.1.3"], ["v1", "v1.1.3"])
    assert _run(env).returncode == 0
    assert "docker" not in _calls(env)


def test_promoted_major_tag_installs_on_stable_nodes(env):
    _channel(env, "v1", ["v1", "v1.1.0", "v1.1.4"], ["v1", "v1.1.4"], ["v1.1.0"])
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "release 1.1.4 on v1" in r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW


def test_untagged_target_still_needs_a_request(env):
    """v1 before its first promotion points at a commit with no release tag."""
    _channel(env, "v1", ["v1"], ["v1"], [])
    assert _run(env).returncode == 0
    assert "docker" not in _calls(env)


def _portal(env, **answer):
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": None, **answer}))


def test_portal_nightly_channel_overrides_the_installed_ref(env):
    _channel(env, "v1", ["v1", "v1.1.0", "v1.1.7"], ["v1.1.7"], ["v1.1.0"])
    _portal(env, channel="nightly", auto_update=True)
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "release 1.1.7 on latest (installed 1.1.0)" in r.stdout
    assert (env["state"] / "channel").read_text() == "nightly"


def test_portal_stable_follows_the_highest_major_tag(env):
    _channel(env, "latest", ["v1", "v2", "v1.1.0", "v2.0.0", "v2.0.3"], ["v2", "v2.0.0"], ["v1.1.0"])
    _portal(env, channel="stable")
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "release 2.0.0 on stable (installed 1.1.0)" in r.stdout
    assert "refs/tags/v2" in _calls(env)


def test_auto_update_off_skips_new_releases_but_honours_a_request(env):
    _channel(env, "latest", ["v1.1.0", "v1.1.5"], ["v1.1.5"], ["v1.1.0"])
    _portal(env, auto_update=False)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "auto-update is off" in r.stdout
    assert "docker" not in _calls(env)

    _portal(env, update_requested_at="2026-11-13T12:00:00+00:00")
    r = _run(env)   # C2 unreachable or silent on auto_update: the stored "off" still holds
    assert r.returncode == 0, r.stderr + r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW


def test_unknown_channel_word_is_ignored(env):
    _channel(env, "v1", ["v1", "v1.1.0"], ["v1", "v1.1.0"], ["v1", "v1.1.0"])
    _portal(env, channel="refs/heads/evil")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert not (env["state"] / "channel").exists()
    assert "evil" not in _calls(env)


def test_next_version_counts_patches_as_integers(tmp_path):
    script = REPO_ROOT / "scripts" / "next-version.sh"
    g = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(tmp_path)]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "VERSION").write_text("1.1\n")
    subprocess.run(g + ["commit", "-q", "--allow-empty", "-m", "a"], check=True)

    def nxt():
        return subprocess.run(["bash", str(script)], cwd=tmp_path, capture_output=True, text=True,
                              check=True).stdout.strip()

    assert nxt() == "v1.1.0"
    for t in ("v1.1.0", "v1.1.9", "v1.0.30"):
        subprocess.run(g + ["tag", t], check=True)
    assert nxt() == "", "a commit that already has a release gets no second one"
    subprocess.run(g + ["commit", "-q", "--allow-empty", "-m", "b"], check=True)
    assert nxt() == "v1.1.10"
    (tmp_path / "VERSION").write_text("1.2\n")
    assert nxt() == "v1.2.0"


# ---------------------------------------------------------------------------
# Release signatures (node-26#17, server-26#318)
# ---------------------------------------------------------------------------

def _enforce(env, signed):
    env["signers"].write_text('drb-release namespaces="git" ssh-ed25519 AAAA\n')
    (env["stub"] / "signed").write_text("".join(t + "\n" for t in signed))


def test_without_a_signers_file_it_warns_and_still_updates(env):
    _channel(env, "v1", ["v1", "v1.1.0", "v1.1.4"], ["v1", "v1.1.4"], ["v1.1.0"])
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "release signatures NOT checked" in r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW


def test_signed_release_tag_installs(env):
    _channel(env, "v1", ["v1", "v1.1.0", "v1.1.4"], ["v1", "v1.1.4"], ["v1.1.0"])
    _enforce(env, ["v1"])
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "NOT checked" not in r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW


def test_unsigned_release_tag_is_never_checked_out(env):
    """A compromised git host can move v1, but it cannot sign it."""
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": "2026-11-22T00:00:00Z"}))
    _channel(env, "v1", ["v1", "v1.1.0", "v1.1.4"], ["v1", "v1.1.4"], ["v1.1.0"])
    _enforce(env, [])
    r = _run(env)
    assert r.returncode != 0
    assert "not signed" in r.stderr
    assert (env["stub"] / "head").read_text().strip() == OLD
    assert not _pulled(_calls(env))


def test_branch_ref_is_refused_once_signing_is_on(env):
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": "2026-11-22T00:00:00Z"}))
    env["conf"].write_text(env["conf"].read_text().replace("REF=v1", "REF=main"))
    _enforce(env, ["main"])   # even a name in the signed list: a branch is not a tag
    r = _run(env)
    assert r.returncode != 0
    assert (env["stub"] / "head").read_text().strip() == OLD


def test_latest_skips_an_unsigned_newer_tag_for_the_newest_signed_one(env):
    # An attacker-pushed v9.9.9 must neither install nor block real releases.
    _channel(env, "latest", ["v1.1.9", "v1.1.10", "v9.9.9"], ["v1.1.10"], ["v1.1.9"])
    _enforce(env, ["v1.1.9", "v1.1.10"])
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "skipping unsigned or untrusted tag v9.9.9" in r.stderr
    assert "release 1.1.10 on latest" in r.stdout


def _requested(env):
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": "2026-11-22T00:00:00Z"}))


def test_old_signed_tag_relabelled_as_newer_is_refused(env):
    """The signature covers the tag object, not the ref name it is served under."""
    _channel(env, "latest", ["v1.1.9", "v9.9.9"], ["v9.9.9"], ["v1.1.9"])
    _enforce(env, ["v1.1.9", "v9.9.9"])
    env["env"]["STUB_TAG_HEADER"] = "v1.0.0"
    r = _run(env)
    assert "release 9.9.9" not in r.stdout
    assert (env["stub"] / "head").read_text().strip() == OLD


def test_signed_rollback_is_refused(env):
    _requested(env)
    _channel(env, "v1", ["v1"], ["v1"], [])
    _enforce(env, ["v1"])
    env["env"]["STUB_NOT_AHEAD"] = "1"
    r = _run(env)
    assert r.returncode != 0
    assert "refusing a rollback" in r.stderr
    assert not _pulled(_calls(env))


def test_old_git_never_enforces_so_the_node_is_not_stranded(env):
    """git < 2.34 cannot verify SSH signatures: enforcing would block every update forever."""
    _requested(env)
    _channel(env, "v1", ["v1"], ["v1"], [])
    _enforce(env, [])          # nothing verifies, as on a real old git
    env["required"].write_text("")
    env["env"]["STUB_GIT_VERSION"] = "2.30.2"
    r = _run(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "too old to verify release signatures" in r.stdout
    assert (env["stub"] / "head").read_text().strip() == NEW


def test_deleted_signers_file_fails_closed_once_required(env):
    _requested(env)
    _channel(env, "v1", ["v1"], ["v1"], [])
    (env["stub"] / "signed").write_text("v1\n")
    env["required"].write_text("")   # marker present, signers file gone
    r = _run(env)
    assert r.returncode != 0
    assert (env["stub"] / "head").read_text().strip() == OLD


@pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs ssh-keygen")
def test_tag_is_signed_against_real_git(tmp_path):
    """The stubs above trust verify-tag; this checks the real git invocation."""
    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    other = tmp_path / "o"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
    signers = tmp_path / "signers"
    signers.write_text(f'drb-release namespaces="git" {(key.with_suffix(".pub")).read_text()}')
    repo = tmp_path / "r"
    g = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "gpg.format=ssh"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(g + ["commit", "-q", "--allow-empty", "-m", "a"], check=True)
    subprocess.run(g + ["-c", f"user.signingkey={key}", "tag", "-s", "-m", "ok", "good"], check=True)
    subprocess.run(g + ["-c", f"user.signingkey={other}", "tag", "-s", "-m", "x", "forged"], check=True)
    subprocess.run(g + ["tag", "-a", "-m", "u", "plain"], check=True)
    subprocess.run(g + ["tag", "light"], check=True)
    good_obj = subprocess.run(g + ["rev-parse", "refs/tags/good"], capture_output=True, text=True).stdout.strip()
    subprocess.run(g + ["update-ref", "refs/tags/relabelled", good_obj], check=True)

    funcs = "".join(SCRIPT.read_text().splitlines(keepends=True)[:-1])   # drop `main "$@"`

    def signed(tag):
        r = subprocess.run(["bash", "-c", funcs + f'\ncd "{repo}"; tag_is_signed {tag}'],
                           env={**os.environ, "DRB_UPDATER_SIGNERS": str(signers)})
        return r.returncode == 0
    assert signed("good")
    assert not signed("forged")
    assert not signed("plain")
    assert not signed("light")
    assert not signed("relabelled")   # a real signature, served under the wrong name


def test_checkin_reports_host_facts_for_the_signing_rollout(env):
    env["env"]["STUB_GIT_VERSION"] = "2.30.2"
    assert _run(env).returncode == 0
    calls = _calls(env)
    assert '"signing":"unsigned_old_git"' in calls
    assert '"git_version":"2.30.2"' in calls


# ── Disk reclaim + portal clean-up (Toughny, 12/2026: 0 GB free) ──────────────
STUB_DF = r"""#!/usr/bin/env bash
echo "Filesystem 1024-blocks Used Available Capacity Mounted"
echo "/dev/root 30000000 29000000 ${STUB_DF_KB} 99% /"
"""
PIN = "src-" + "d" * 40
OLDPIN = "src-" + "e" * 40


def _disk(env, free_kb):
    _exe(env["stub"] / "bin" / "df", STUB_DF)
    env["env"]["STUB_DF_KB"] = str(free_kb)
    root = env["stub"] / "dockerroot"
    cdir = root / "containers" / ("f" * 64)
    cdir.mkdir(parents=True)
    log = cdir / ("f" * 64 + "-json.log")
    with open(log, "wb") as f:
        f.truncate(50 * 1024 * 1024)
    (cdir / ("f" * 64 + "-json.log.1")).write_text("old")
    env["env"]["STUB_DOCKER_ROOT"] = str(root)
    env["env"]["STUB_IMAGES"] = f"reg/edge-node:{PIN} reg/edge-node:{OLDPIN} <none>:<none>"
    with open(env["inst"] / ".env", "a") as f:
        f.write(f"DRB_TAG_EDGE_NODE={PIN}\n")
    rec = env["inst"] / "recordings"
    (rec / "spool").mkdir(parents=True)
    (rec / "spool" / "owed.flac").write_text("x")
    old = rec / "orphan.mp3"
    old.write_text("x")
    os.utime(old, (1, 1))
    (rec / "fresh.mp3").write_text("x")
    return log, rec


def test_disk_ok_means_no_reclaim(env):
    _disk(env, 20_000_000)
    assert _run(env).returncode == 0
    calls = _calls(env)
    assert "docker builder prune" not in calls and "image rm" not in calls


def test_low_disk_normal_reclaim_keeps_pins_and_compose_containers(env):
    log, rec = _disk(env, 2_000_000)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    calls = _calls(env)
    assert "docker container prune -f --filter label!=com.docker.compose.project" in calls
    assert f"docker image rm reg/edge-node:{OLDPIN}" in calls
    assert f"image rm reg/edge-node:{PIN}" not in calls      # installed release: rollback path
    assert "<none>" not in calls
    assert os.path.getsize(log) > 0                          # logs only in the aggressive tier
    assert (rec / "orphan.mp3").exists()
    # Reclaim runs before the check-in (which needs disk for its temp dir).
    assert calls.index("docker builder prune") < calls.index("update-check")


def test_very_low_disk_aggressive_reclaim(env):
    log, rec = _disk(env, 300_000)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert os.path.getsize(log) == 0
    assert not log.with_name(log.name + ".1").exists()
    assert not (rec / "orphan.mp3").exists()
    assert (rec / "fresh.mp3").exists()                     # could be a call mid-upload
    assert (rec / "spool" / "owed.flac").exists()            # still owed to C2: never touched
    assert (env["inst"] / "configs" / "credentials.json").exists()


def test_portal_clean_request_runs_once_and_is_reported(env):
    log, rec = _disk(env, 20_000_000)
    (env["stub"] / "response").write_text(json.dumps({"clean_requested_at": "2026-12-20T10:00:00+00:00"}))
    r = _run(env)
    assert r.returncode == 0, r.stderr
    calls = _calls(env)
    assert os.path.getsize(log) == 0
    assert '"clean_result":"ok"' in calls
    assert '"clean_applied_request_at":"2026-12-20T10:00:00+00:00"' in calls
    assert '"disk_free_kb":20000000' in calls
    assert "docker compose" not in calls                     # a clean-up is not an update
    (env["stub"] / "calls").write_text("")
    assert _run(env).returncode == 0
    assert "docker builder prune" not in _calls(env)


def test_clean_sentinel_triggers_clean_and_is_consumed(env):
    log, _ = _disk(env, 20_000_000)
    s = env["inst"] / "configs" / "clean-requested"
    s.write_text("rm -rf /")
    assert _run(env).returncode == 0
    assert not s.exists()
    assert os.path.getsize(log) == 0
    assert "rm -rf" not in _calls(env)


def test_malformed_clean_request_is_ignored(env):
    log, _ = _disk(env, 20_000_000)
    (env["stub"] / "response").write_text(json.dumps({"clean_requested_at": "$(reboot)"}))
    assert _run(env).returncode == 0
    assert os.path.getsize(log) > 0


def test_compose_caps_every_service_log():
    import yaml
    d = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    for name, svc in d["services"].items():
        opts = (svc.get("logging") or {}).get("options") or {}
        assert svc["logging"]["driver"] == "json-file" and opts.get("max-size") and opts.get("max-file"), name


# ── Safe updates (remote-ops WP-3) ─────────────────────────────────────────
STUB_STUB = REPO_ROOT / "scripts" / "drb-update-stub.sh"


def _fresh(env, **extra):
    """C2 answers: update requested, and this node's MQTT check-in is recent."""
    body = {"update_requested_at": "2026-10-04T12:00:00+00:00", "last_checkin_age_s": 1.0, **extra}
    (env["stub"] / "response").write_text(json.dumps(body))


def _head(env):
    return (env["stub"] / "head").read_text().strip()


def test_healthy_release_becomes_last_known_good_and_old_images_go(env):
    _fresh(env)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert (env["state"] / "last_good").read_text().strip() == NEW
    assert not (env["state"] / "probation").exists()
    assert "docker builder prune" in _calls(env)


def test_failed_health_gate_rolls_back_to_the_release_it_was_running(env):
    _fresh(env, last_checkin_age_s=9999.0)            # C2 says: this node is not checking in
    (env["env"])["STUB_INSPECT"] = "running healthy"
    r = _run(env)
    assert _head(env) == OLD                           # back where it was
    assert "ROLLED BACK" in r.stdout
    assert (env["state"] / "failed_release").read_text().strip() == NEW
    assert '"result":"rolled_back"' in _calls(env)
    assert "docker builder prune" not in _calls(env)  # old images were kept, nothing pruned


def test_unhealthy_containers_roll_back_and_up_is_run_for_the_old_release(env):
    _fresh(env)
    env["env"]["STUB_INSPECT"] = "restarting none"
    _run(env)
    assert _head(env) == OLD
    ups = [ln for ln in _calls(env).splitlines() if ln.startswith("docker compose up -d")]
    assert len(ups) == 2                               # new, then the rollback


def test_up_failure_also_rolls_back(env):
    _fresh(env)
    env["env"]["STUB_UP_FAIL_ONCE"] = "1"
    _run(env)
    assert _head(env) == OLD
    assert '"result":"rolled_back"' in _calls(env)


def test_c2_unreachable_keeps_the_release_on_probation_with_old_images(env):
    # No last_checkin_age_s: C2 cannot confirm. Containers are healthy: do not revert a good release.
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": "2026-10-04T12:00:00+00:00"}))
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert _head(env) == NEW
    assert (env["state"] / "probation").read_text().strip() == NEW
    assert "docker builder prune" not in _calls(env)
    # Next run C2 confirms: proven.
    (env["stub"] / "response").write_text(json.dumps({"last_checkin_age_s": 2.0}))
    assert _run(env).returncode == 0
    assert (env["state"] / "last_good").read_text().strip() == NEW
    assert not (env["state"] / "probation").exists()


def test_probation_release_that_stops_checking_in_is_rolled_back_later(env):
    (env["stub"] / "response").write_text(json.dumps({"update_requested_at": "2026-10-04T12:00:00+00:00"}))
    _run(env)
    (env["stub"] / "response").write_text(json.dumps({"last_checkin_age_s": 5000.0}))
    _run(env)
    assert _head(env) == OLD


def test_rolled_back_release_is_not_auto_retried_until_something_newer(env):
    _channel(env, "latest", ["v1.1.9", "v1.2.0"], ["v1.2.0"], ["v1.1.9"])
    (env["state"]).mkdir(exist_ok=True)
    (env["state"] / "failed_release").write_text(NEW)
    r = _run(env)
    assert "rolled back" in r.stdout and not _pulled(_calls(env))


def _signed_stable(env, head_tags):
    _channel(env, "v1", ["v1"], ["v1"], head_tags)
    _enforce(env, ["v1"] + head_tags)
    (env["stub"] / "tags_new").write_text("v1.2.0\n")
    _fresh(env, last_checkin_age_s=9999.0)       # the new release never checks in


def test_rollback_refused_when_previous_release_is_unproven_and_unsigned(env):
    _signed_stable(env, [])                      # old commit: no signed tag, never recorded good
    (env["state"]).mkdir(exist_ok=True)
    (env["state"] / "last_good").write_text("c" * 40)    # some other release was the last proven one
    r = _run(env)
    assert _head(env) == NEW and "rollback refused" in (r.stderr + r.stdout)
    assert '"result":"failed"' in _calls(env)


def test_rollback_allowed_to_signed_previous_release(env):
    _signed_stable(env, ["v1.1.9"])
    (env["stub"] / "tags_head").write_text("v1.1.9\n")
    r = _run(env)
    assert _head(env) == OLD and "ROLLED BACK" in r.stdout


def test_rollback_impossible_when_previous_images_are_gone(env):
    _fresh(env, last_checkin_age_s=9999.0)
    env["env"]["STUB_MISSING_AFTER_UP"] = "1"    # images vanish once the new release is up
    r = _run(env)
    assert _head(env) == NEW and "no longer on this node" in (r.stderr + r.stdout)
    assert '"result":"failed"' in _calls(env)


def test_failed_pull_changes_nothing_and_old_containers_keep_running(env):
    _fresh(env)
    env["env"]["STUB_PULL_FAIL"] = "ghcr.io git.example.net git.vpn.cusano.net"
    r = _run(env)
    assert r.returncode != 0
    assert _head(env) == OLD
    assert not any(ln.startswith("docker compose up") or ln.startswith("docker compose down")
                   or ln.startswith("docker stop") for ln in _calls(env).splitlines())


def test_stale_lock_file_does_not_block_but_a_held_lock_does(env, tmp_path):
    lock = tmp_path / "lock"
    lock.write_text("pid 99999 (dead)\n")            # leftover from a crashed run: no flock held
    r = _run(env)
    assert "already running" not in r.stdout
    holder = subprocess.Popen(["flock", str(lock), "sleep", "5"])
    try:
        import time
        time.sleep(0.5)
        assert "already running" in _run(env).stdout
    finally:
        holder.kill()
        holder.wait()


def test_unsigned_release_is_refused_so_never_reaches_the_gate(env):
    _fresh(env)
    _enforce(env, [])
    (env["stub"] / "tags_new").write_text("v1.2.0\n")
    (env["stub"] / "tags_all").write_text("v1.2.0\n")
    _run(env)
    assert _head(env) == OLD and not _pulled(_calls(env))


def test_metered_link_defers_the_pull_unless_images_are_local_or_admin_overrides(env):
    _fresh(env, metered=True)
    env["env"]["STUB_MISSING_IMAGE"] = "1"
    r = _run(env)
    assert r.returncode == 0                           # deferred is not a failure
    assert not _pulled(_calls(env)) and _head(env) == OLD
    assert '"result":"deferred"' in _calls(env)
    assert not (env["state"] / "last_request").exists()  # still pending
    # Admin's explicit per-node override pulls anyway.
    _fresh(env, metered=True, allow_metered=True)
    (env["stub"] / "calls").write_text("")
    del env["env"]["STUB_MISSING_IMAGE"]
    assert _run(env).returncode == 0 and _pulled(_calls(env))


def test_metered_link_with_images_already_local_costs_nothing(env):
    _fresh(env, metered=True)
    assert _run(env).returncode == 0 and _head(env) == NEW


def test_invalid_channel_state_like_v1_is_dropped_not_obeyed(env):
    env["state"].mkdir(exist_ok=True)
    (env["state"] / "channel").write_text("v1")
    r = _run(env)
    assert "ignoring invalid channel state" in r.stdout
    assert not (env["state"] / "channel").exists()


def test_self_test_passes_on_the_real_script(env):
    r = subprocess.run(["bash", str(SCRIPT), "--self-test"], env=env["env"], capture_output=True, text=True)
    assert r.stdout.strip() == "DRB_UPDATER_SELFTEST_OK", r.stderr


def _stub_env(env):
    e = dict(env["env"])
    e["DRB_UPDATER_STATE"] = str(env["state"])
    return e


def _fake_checkout_script(env, body):
    s = env["inst"] / "scripts"
    s.mkdir(exist_ok=True)
    (s / "drb-update.sh").write_text(body)
    return s / "drb-update.sh"


def test_stub_runs_the_checkout_script_and_keeps_a_known_good_copy(env):
    _fake_checkout_script(env, '#!/bin/bash\n[ "${1:-}" = --self-test ] && { echo DRB_UPDATER_SELFTEST_OK; exit 0; }\necho RAN\n')
    r = subprocess.run(["bash", str(STUB_STUB)], env=_stub_env(env), capture_output=True, text=True)
    assert "RAN" in r.stdout and r.returncode == 0
    assert "RAN" in (env["state"] / "drb-update.good.sh").read_text()


def test_stub_falls_back_to_known_good_when_the_checkout_script_is_broken(env):
    good = _fake_checkout_script(env, '#!/bin/bash\n[ "${1:-}" = --self-test ] && { echo DRB_UPDATER_SELFTEST_OK; exit 0; }\necho GOOD\n')
    subprocess.run(["bash", str(STUB_STUB)], env=_stub_env(env), capture_output=True, text=True)
    good.write_text("#!/bin/bash\nif then fi (((\n")                       # a release ships a syntax error
    r = subprocess.run(["bash", str(STUB_STUB)], env=_stub_env(env), capture_output=True, text=True)
    assert "GOOD" in r.stdout and "known-good" in r.stderr
    good.write_text('#!/bin/bash\necho selftest-lies\n')                    # parses, but fails the self-test
    r = subprocess.run(["bash", str(STUB_STUB)], env=_stub_env(env), capture_output=True, text=True)
    assert "GOOD" in r.stdout and "selftest-lies" not in r.stdout


def test_stub_with_nothing_good_yet_fails_closed_without_running_garbage(env):
    _fake_checkout_script(env, "#!/bin/bash\n(((\n")
    r = subprocess.run(["bash", str(STUB_STUB)], env=_stub_env(env), capture_output=True, text=True)
    assert r.returncode == 1 and "no known-good copy" in r.stderr
