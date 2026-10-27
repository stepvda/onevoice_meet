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
#
# The new daemon must answer /health with the models warmed up within three minutes;
# otherwise it is stopped and the LaunchAgent comes back. Run it again after changing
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
rsync -a --delete --exclude .venv --exclude models --exclude tests --exclude __pycache__ --exclude .pytest_cache --exclude .DS_Store "$HERE/" "$ROOT/app/"
rsync -a --delete "$FROM/.venv/" "$ROOT/app/.venv/"
rsync -a --delete "$FROM/models/" "$ROOT/app/models/"
rsync -a --delete "$OWNER_HOME/.cache/huggingface/hub/$MODEL_CACHE/" "$ROOT/hf/hub/$MODEL_CACHE/"
install -m 640 -o root -g "$SVC" "$ENV_SRC" "$ROOT/etc/env"
chown -R root:wheel "$ROOT/app" "$ROOT/hf"
chmod -R go-w,a+rX "$ROOT/app" "$ROOT/hf"
chown root:wheel "$ROOT" "$ROOT/etc"
chmod 755 "$ROOT" "$ROOT/etc"
chown -R "$SVC:$SVC" "$ROOT/var"
chmod 700 "$ROOT/var"
# The venv's python is a link to Homebrew's; check that the service user can run it and load everything.
(cd "$ROOT/app" && sudo -u "$SVC" env HOME="$ROOT/var" HF_HOME="$ROOT/hf" PYTHONDONTWRITEBYTECODE=1 \
  "$ROOT/app/.venv/bin/python" -c 'import meetpp_speech.app, mlx_whisper, kokoro_onnx, soundfile') ||
  die "$SVC cannot load the service's Python packages"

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
health="http://${bind:-127.0.0.1}:${port:-9310}/health"
launchctl bootout "gui/$OWNER_UID/$LABEL" 2>/dev/null || true
[ -f "$AGENT" ] && mv "$AGENT" "$AGENT.disabled-by-install-daemon"
launchctl bootout "system/$LABEL" 2>/dev/null || true
for _ in $(seq 1 30); do lsof -nP -iTCP:"${port:-9310}" -sTCP:LISTEN >/dev/null 2>&1 || break; sleep 1; done
launchctl bootstrap system "$PLIST"

rollback() {
  echo "the daemon did not become healthy; the LaunchAgent comes back" >&2
  tail -20 "$ROOT/var/log/meetpp-speech.log" >&2 || true
  launchctl bootout "system/$LABEL" 2>/dev/null || true
  mv "$PLIST" "$PLIST.failed"
  [ -f "$AGENT.disabled-by-install-daemon" ] && mv "$AGENT.disabled-by-install-daemon" "$AGENT"
  launchctl bootstrap "gui/$OWNER_UID" "$AGENT" 2>/dev/null || launchctl asuser "$OWNER_UID" launchctl load "$AGENT"
  exit 1
}
ok=false
for _ in $(seq 1 90); do
  if curl -fsS -m 2 "$health" 2>/dev/null | grep -q '"ok":true'; then ok=true; break; fi
  sleep 2
done
[ "$ok" = true ] || rollback

say "5/5 Check"
pid="$(lsof -nP -t -iTCP:"${port:-9310}" -sTCP:LISTEN | head -1)"
user="$(ps -o user= -p "$pid" | tr -d ' ')"
echo "listening on ${bind:-127.0.0.1}:${port:-9310} as $user (pid $pid)"
[ "$user" = "$SVC" ] || rollback
curl -fsS -m 2 "$health"
echo
echo "Done. The old LaunchAgent is kept as $AGENT.disabled-by-install-daemon; $FROM is no longer used."
