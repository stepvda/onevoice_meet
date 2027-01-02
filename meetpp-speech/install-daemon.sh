#!/bin/bash
# Moves meetpp-speech from the owner's LaunchAgent to a LaunchDaemon that runs as its
# own service user, _meetpp (One Voice Mail D-0743). The service decodes audio sent
# from turn over the WireGuard tunnel; as the owner's user, a decoder bug would have
# handed whoever controls turn the owner's files, keys and Keychain. As _meetpp it
# can read only its own copy of the code, models and settings.
#
#   /opt/meetpp-speech/app     code, .venv and models (root:wheel, read-only to _meetpp)
#   /opt/meetpp-speech/hf      the Whisper weights from the owner's Hugging Face cache
#   /opt/meetpp-speech/etc/env the settings (root:_meetpp, 640), from ~/.config/meetpp-speech/env
#   /opt/meetpp-speech/var     HOME, temporary files and the log (_meetpp, 700)
#   /opt/meetpp-speech/voice   One Voice's voice-mode socket (_meetpp:<owner's group>, 750), when
#                              install.sh --voice has built piper-venv/ (voice_socket.py)
#
# The new daemon must answer /health with the models warmed up within three minutes;
# otherwise it is stopped and the LaunchAgent comes back (on an update of the daemon, there is none:
# it says so, and how to start it). Run it again after changing
# the code: it copies the code anew and restarts the daemon.
# Usage: sudo ./install-daemon.sh [--from <the owner's meetpp-speech folder>]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL=org.witysk.meetpp-speech
SVC=_meetpp
ROOT=/opt/meetpp-speech
PLIST=/Library/LaunchDaemons/$LABEL.plist
MODEL_CACHE=models--mlx-community--whisper-large-v3-turbo

die() { echo "install-daemon: $*" >&2; exit 1; }
say() { printf '\n== %s\n' "$*"; }
[ "$(id -u)" = 0 ] || die "run with sudo"
OWNER="${SUDO_USER:-$(stat -f '%Su' /dev/console)}"
OWNER_HOME="$(dscl . -read "/Users/$OWNER" NFSHomeDirectory | awk '{print $2}')"
OWNER_UID="$(id -u "$OWNER")"
FROM="$OWNER_HOME/meetpp-speech"
[ "${1:-}" = "--from" ] && FROM="${2:?--from needs a folder}"
AGENT="$OWNER_HOME/Library/LaunchAgents/$LABEL.plist"
ENV_SRC="$OWNER_HOME/.config/meetpp-speech/env"

[ -x "$FROM/.venv/bin/python" ] || die "$FROM/.venv is missing (the installed service's folder)"
[ -f "$FROM/models/kokoro-v1.0.onnx" ] || die "$FROM/models has no Kokoro model"
[ -d "$OWNER_HOME/.cache/huggingface/hub/$MODEL_CACHE" ] || die "no Whisper weights in $OWNER_HOME/.cache/huggingface/hub"
[ -f "$ENV_SRC" ] || die "$ENV_SRC is missing"

say "1/5 The service user $SVC"
if ! dscl . -read "/Users/$SVC" UniqueID >/dev/null 2>&1; then
  id=463
  while dscl . -list /Users UniqueID | awk '{print $2}' | grep -qx "$id" || dscl . -list /Groups PrimaryGroupID | awk '{print $2}' | grep -qx "$id"; do id=$((id + 1)); done
  [ "$id" -lt 500 ] || die "no free id below 500 for $SVC"
  dscl . -create "/Groups/$SVC"
  dscl . -create "/Groups/$SVC" PrimaryGroupID "$id"
  dscl . -create "/Groups/$SVC" RealName "Meet++ speech"
  dscl . -create "/Groups/$SVC" Password '*'
  dscl . -create "/Users/$SVC"
  dscl . -create "/Users/$SVC" UniqueID "$id"
  dscl . -create "/Users/$SVC" PrimaryGroupID "$id"
  dscl . -create "/Users/$SVC" UserShell /usr/bin/false
  dscl . -create "/Users/$SVC" NFSHomeDirectory "$ROOT/var"
  dscl . -create "/Users/$SVC" RealName "Meet++ speech"
  dscl . -create "/Users/$SVC" Password '*'
  dscl . -create "/Users/$SVC" IsHidden 1
  echo "created $SVC ($id)"
else
  echo "$SVC exists ($(id "$SVC"))"
fi

say "2/5 Code, venv, models and settings in $ROOT"
mkdir -p "$ROOT/app" "$ROOT/hf/hub" "$ROOT/etc" "$ROOT/var/log" "$ROOT/var/tmp"
rsync -a --delete --exclude .venv --exclude piper-venv --exclude models --exclude tests --exclude __pycache__ --exclude .pytest_cache --exclude .DS_Store "$HERE/" "$ROOT/app/"
rsync -a --delete "$FROM/.venv/" "$ROOT/app/.venv/"
rsync -a --delete "$FROM/models/" "$ROOT/app/models/"
# piper (GPL-3.0) in its own venv, run as a separate program for One Voice's voice mode.
if [ -x "$FROM/piper-venv/bin/python" ]; then
  rsync -a --delete "$FROM/piper-venv/" "$ROOT/app/piper-venv/"
else
  rm -rf "$ROOT/app/piper-venv"
fi
SRC_HUB="$(cd "$OWNER_HOME/.cache/huggingface/hub" && pwd -P)"
rsync -a --delete "$SRC_HUB/$MODEL_CACHE/" "$ROOT/hf/hub/$MODEL_CACHE/"
# The weights may live in the cache's store shared by every model (hub/blobs/<xx>/<sha>),
# linked from the model's own blobs: copy what those links point to, at the same place.
find "$SRC_HUB/$MODEL_CACHE/blobs" -type l | while read -r link; do
  dest="$(readlink "$link")"
  target="$(cd "$(dirname "$link")" && cd "$(dirname "$dest")" && pwd -P)/$(basename "$dest")"
  case "$target" in
    "$SRC_HUB"/*) rel="${target#"$SRC_HUB"/}" ;;
    *) die "a Whisper file lives outside $SRC_HUB: $target" ;;
  esac
  [ -f "$target" ] || die "$link points to a missing file ($target)"
  mkdir -p "$ROOT/hf/hub/$(dirname "$rel")"
  rsync -a "$target" "$ROOT/hf/hub/$rel"
done
# install.sh writes the Kokoro paths into the env file, inside the owner's folder, which
# _meetpp cannot read: point them (and any other path there) at this copy instead.
sed -e "s#$FROM/#$ROOT/app/#g" -e "s#$OWNER_HOME/.cache/huggingface#$ROOT/hf#g" "$ENV_SRC" > "$ROOT/etc/env.new"
# One Voice's voice mode: on once install.sh --voice has run, for the owner's user only, unless
# the env file sets MEETPP_SPEECH_VOICE_SOCKET itself (an empty value keeps it off).
VOICE_DIR="$ROOT/voice"
OWNER_GROUP="$(id -gn "$OWNER")"
if [ -x "$FROM/piper-venv/bin/python" ] && ! grep -qE '^[[:space:]]*MEETPP_SPEECH_VOICE_SOCKET=' "$ROOT/etc/env.new"; then
  printf '\n# One Voice voice mode (added by install-daemon.sh)\nMEETPP_SPEECH_VOICE_SOCKET=%s\nMEETPP_SPEECH_VOICE_PEER_UIDS=%s\n' \
    "$VOICE_DIR/voice.sock" "$OWNER_UID" >> "$ROOT/etc/env.new"
fi
left="$(grep -vE '^[[:space:]]*#' "$ROOT/etc/env.new" | grep -F "$OWNER_HOME" | cut -d= -f1 | paste -sd' ' - || true)"
if [ -n "$left" ]; then
  rm -f "$ROOT/etc/env.new"
  die "the env file still names files in $OWNER_HOME ($left): move them into $FROM or $ROOT and rerun"
fi
install -m 640 -o root -g "$SVC" "$ROOT/etc/env.new" "$ROOT/etc/env"
rm -f "$ROOT/etc/env.new"
chown -R root:wheel "$ROOT/app" "$ROOT/hf"
chmod -R go-w,a+rX "$ROOT/app" "$ROOT/hf"
chown root:wheel "$ROOT" "$ROOT/etc"
chmod 755 "$ROOT" "$ROOT/etc"
chown -R "$SVC:$SVC" "$ROOT/var"
chmod 700 "$ROOT/var"
# The socket inherits this folder's group (BSD rule); the service makes it 660 and checks the
# peer's user id as well.
install -d -o "$SVC" -g "$OWNER_GROUP" -m 750 "$VOICE_DIR"
chown "$SVC:$OWNER_GROUP" "$VOICE_DIR"
chmod 750 "$VOICE_DIR"
# Before anything stops: as _meetpp, with the daemon's settings, the packages load and every
# file the settings name can be read (the venv's python is a link to Homebrew's).
sudo -u "$SVC" env -i HOME="$ROOT/var" HF_HOME="$ROOT/hf" PYTHONDONTWRITEBYTECODE=1 PATH=/usr/bin:/bin /bin/bash -c '
  set -euo pipefail
  set -a; . "$1/etc/env"; set +a
  cd "$1/app"
  "$1/app/.venv/bin/python" - <<"PY"
import meetpp_speech.app, mlx_whisper, kokoro_onnx, soundfile  # noqa: F401
from huggingface_hub import snapshot_download
from meetpp_speech.config import Settings
s = Settings.from_env()
for path in (s.kokoro_model, s.kokoro_voices):
    with open(path, "rb"):
        pass
snapshot_download(s.model, local_files_only=True)
print(f"{s.bind}:{s.port}, {s.model_name}, Kokoro {s.kokoro_model}")
if s.voice_socket:
    import subprocess
    subprocess.run([str(s.piper_python), "-m", "piper", "--help"], check=True, capture_output=True)
    with open(s.turn_model, "rb"):
        pass
    # No apostrophe anywhere in this block: it is the single-quoted argument of bash -c, and
    # one ends it (2027-01-02: a join written with apostrophes broke the check; nothing restarted).
    names = ", ".join(sorted(p.stem for p in s.piper_voices.glob("*.onnx")))
    print(f"voice socket {s.voice_socket}: piper runs, turn model readable, voices {names}")
PY
' check "$ROOT" || die "$SVC cannot load the service or read its files with $ROOT/etc/env (the LaunchAgent still runs)"

say "3/5 The LaunchDaemon"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <!-- meetpp-speech as its own user (install-daemon.sh, One Voice Mail D-0743). -->
  <key>Label</key><string>$LABEL</string>
  <key>UserName</key><string>$SVC</string>
  <key>GroupName</key><string>$SVC</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-is</string>
    <string>/bin/bash</string>
    <string>$ROOT/app/run.sh</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>MEETPP_SPEECH_ENV_FILE</key><string>$ROOT/etc/env</string>
    <key>HF_HOME</key><string>$ROOT/hf</string>
    <key>HOME</key><string>$ROOT/var</string>
    <key>TMPDIR</key><string>$ROOT/var/tmp</string>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>WorkingDirectory</key><string>$ROOT/app</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>15</integer>
  <key>ProcessType</key><string>Standard</string>
  <key>StandardOutPath</key><string>$ROOT/var/log/meetpp-speech.log</string>
  <key>StandardErrorPath</key><string>$ROOT/var/log/meetpp-speech.log</string>
</dict>
</plist>
EOF
chown root:wheel "$PLIST"
chmod 644 "$PLIST"
plutil -lint "$PLIST" >/dev/null

say "4/5 Switch from the LaunchAgent to the daemon"
bind="$(sed -n 's/^MEETPP_SPEECH_BIND=//p' "$ROOT/etc/env" | tr -d "\"' ")"
port="$(sed -n 's/^MEETPP_SPEECH_PORT=//p' "$ROOT/etc/env" | tr -d "\"' ")"
# The Mac cannot ask its own tunnel address (10.88.0.2 routes out of utun into WireGuard), so
# readiness is the service's own log line, written once both models are warmed up.
log="$ROOT/var/log/meetpp-speech.log"
seen="$( [ -f "$log" ] && wc -l < "$log" | tr -d ' ' || echo 0)"
rollback() {
  tail -20 "$ROOT/var/log/meetpp-speech.log" >&2 || true
  launchctl bootout "system/$LABEL" 2>/dev/null || true
  if [ -f "$AGENT.disabled-by-install-daemon" ]; then
    echo "the daemon did not become healthy; the LaunchAgent comes back" >&2
    mv "$PLIST" "$PLIST.failed"
    mv "$AGENT.disabled-by-install-daemon" "$AGENT"
    launchctl bootstrap "gui/$OWNER_UID" "$AGENT" 2>/dev/null || launchctl asuser "$OWNER_UID" launchctl load "$AGENT"
  else
    # An update of a daemon already installed: its old code is gone from $ROOT/app, so there is no
    # older service to bring back. Say so plainly: Meet has no speech service until it runs.
    echo "the daemon did not become healthy, and there is no LaunchAgent to go back to:" >&2
    echo "meetpp-speech is NOT RUNNING. Start it again with: sudo launchctl bootstrap system $PLIST" >&2
  fi
  exit 1
}

launchctl bootout "gui/$OWNER_UID/$LABEL" 2>/dev/null || true
[ -f "$AGENT" ] && mv "$AGENT" "$AGENT.disabled-by-install-daemon"
launchctl bootout "system/$LABEL" 2>/dev/null || true
# bootout returns before launchd has let go of the label: a bootstrap at once fails with
# "Bootstrap failed: 5: Input/output error" (2026-12-22 13:02: the old daemon stopped, the new one never
# started, and set -e left before any rollback). Wait until the label is gone and the port is free,
# then bootstrap, a few times if it still refuses.
for _ in $(seq 1 30); do
  launchctl print "system/$LABEL" >/dev/null 2>&1 || lsof -nP -iTCP:"${port:-9310}" -sTCP:LISTEN >/dev/null 2>&1 || break
  sleep 1
done
booted=false
for _ in 1 2 3 4 5; do
  if launchctl bootstrap system "$PLIST"; then booted=true; break; fi
  sleep 3
done
[ "$booted" = true ] || rollback
ok=false
for _ in $(seq 1 90); do
  new="$(tail -n +"$((seen + 1))" "$log" 2>/dev/null || true)"
  if grep -q 'Application startup complete' <<<"$new"; then ok=true; break; fi
  grep -q 'Application startup failed' <<<"$new" && break
  sleep 2
done
[ "$ok" = true ] || rollback

say "5/5 Check"
pid="$(lsof -nP -t -iTCP:"${port:-9310}" -sTCP:LISTEN | head -1)"
user="$(ps -o user= -p "$pid" | tr -d ' ')"
echo "listening on ${bind:-127.0.0.1}:${port:-9310} as $user (pid $pid)"
[ "$user" = "$SVC" ] || rollback
grep -E 'Kokoro loaded|Whisper .* ready' <<<"$new" | tail -2
vs="$(sed -n 's/^MEETPP_SPEECH_VOICE_SOCKET=//p' "$ROOT/etc/env" | tr -d "\"' " | tail -1)"
if [ -n "$vs" ]; then
  if [ -S "$vs" ]; then
    echo "voice socket $vs: $(stat -f '%Sp %Su:%Sg' "$vs")"
    grep -E 'voice: ' <<<"$new" | tail -3
  else
    echo "WARNING: no voice socket at $vs: Meet is served; voice mode stays on its fallback (voiced)"
    grep -E 'voice' <<<"$new" | tail -5
  fi
fi
echo
echo "Done. The old LaunchAgent is kept as $AGENT.disabled-by-install-daemon; $FROM is no longer used."
echo "It answers only through the tunnel, to Meet's containers on turn: check from meetpp-agent (One Voice Mail runbook 10 §E)."
