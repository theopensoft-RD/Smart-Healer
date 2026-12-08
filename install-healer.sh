#!/bin/bash
# install-healer.sh - install (or rebuild) pat-fleet-healer on ONE node, in the layout the live
# fleet runs. Fleet boards are normally built by copying a working board; from then on the healer
# keeps itself current (pat-healer-update.timer -> workers/healer-selfupdate.sh pulls the signed
# release in dist/ on main). Use this script to REBUILD a node whose healer is missing or broken.
#
# Run it ON the node, from a checkout (or a copy) of this repository, as root:
#     sudo ./install-healer.sh [options]
# The script never contains, pipes or asks for a password itself: sudo prompts once, normally.
#
# What it writes (the layout read from a live station running healer v540):
#   ~USER/.config/pat-smart/workers/healer.pyz           signed release, signature verified
#   ~USER/.config/pat-smart/workers/healer.pyz.good      rollback target, after one healthy tick
#   ~USER/.config/pat-smart/workers/healer-release.pub   release public key (ed25519)
#   ~USER/.config/pat-smart/workers/healer-selfupdate.sh the self-updater, as in selfupdate/
#   /etc/systemd/system/pat-fleet-healer.service  (+ .service.d/zipapp.conf) and .timer
#   /etc/systemd/system/pat-healer-update.service and .timer
#   /etc/sudoers.d/pat-healer                            the commands the healer runs with sudo -n
# workers-selfupdate.sh (Dashboard-Hardware) and /etc/sudoers.d/pat-dropler are NOT this script's.
#
# Options:
#   --user NAME          the account the healer runs as (default: admin)
#   --from-dir DIR       take healer.pyz + healer.pyz.sig from DIR (e.g. ./dist) instead of
#                        downloading them from the release channel (HEALER_RELEASE_BASE)
#   --allow-camera-scan  enable the timers although .env still holds the __CAM_IP__ placeholder
#                        (only ON the station LAN: the healer then finds the camera by scanning)
#   --no-enable          install the files, leave both timers disabled (e.g. on the office bench)
#   --root DIR           test mode: write everything below DIR, run no systemctl / visudo / chown,
#                        no root needed, the first tick is a DRY tick (tests/test_install.py)
#
# Exit: 0 installed - 1 usage/environment error, or the first tick failed (timers left off) -
#       2 verification failed (signature, selftest, sudoers): nothing was installed -
#       3 installed but HELD: timers not enabled because .env holds the camera placeholder.
set -u
umask 022

HERE="$(cd "$(dirname "$0")" && pwd)"
SELFUPDATE="$HERE/selfupdate/healer-selfupdate.sh"
RELEASE_PUB="$HERE/selfupdate/healer-release.pub"
BASE="${HEALER_RELEASE_BASE:-https://raw.githubusercontent.com/theopensoft-RD/Smart-Healer/main/dist}"
# every unit the healer restarts (core/systemd.py restart(), healers/stream_socket.py). Each gets
# exactly "systemctl reset-failed <unit>" + "systemctl restart <unit>" - nothing broader.
# tests/test_install.py fails when the code names a unit that is missing here.
# The last four are the SmartPlant IRIV edge board's units (healers/edge_services.py restarts them only
# when systemd reports them FAILED). On a node without them the rules match nothing.
HEALER_UNITS="pat-smart-radar pat-smart-dropler pat-smart-stream redis-server beszel-agent pat-sig pat-sig-stream smartplant-edge smartplant-console smartplant-oled mosquitto"
MMCLI=/usr/bin/mmcli          # healers/connectivity.py calls this exact path: sudo -n /usr/bin/mmcli -m any --reset

U=admin; FROM=""; ALLOW_SCAN=0; NO_ENABLE=0; R=""
say(){  printf '%s\n' "$*"; }
warn(){ printf 'WARNING: %s\n' "$*"; }
die(){  printf 'ABORT: %s\n' "$2"; exit "$1"; }
usage(){ awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --user)              [ $# -ge 2 ] || die 1 "--user needs a name"; U="$2"; shift 2 ;;
    --from-dir)          [ $# -ge 2 ] || die 1 "--from-dir needs a directory"; FROM="$2"; shift 2 ;;
    --allow-camera-scan) ALLOW_SCAN=1; shift ;;
    --no-enable)         NO_ENABLE=1; shift ;;
    --root)              [ $# -ge 2 ] || die 1 "--root needs a directory"; R="$2"; shift 2 ;;
    -h|--help)           usage; exit 0 ;;
    *)                   die 1 "unknown option: $1 (see --help)" ;;
  esac
done

if [ -n "$R" ]; then
  R="$(cd "$R" 2>/dev/null && pwd)" || die 1 "--root: no such directory"
elif [ "$(id -u)" != 0 ]; then
  die 1 "run it as root: sudo $0 (sudo asks for the password; nothing else does)"
fi
[ -f "$SELFUPDATE" ] && [ -f "$RELEASE_PUB" ] || \
  die 1 "run it from a checkout of the repository: selfupdate/healer-selfupdate.sh and selfupdate/healer-release.pub must sit next to this script"
[ "$(tr -dc '\r' < "$SELFUPDATE" | wc -c)" -eq 0 ] || \
  die 1 "selfupdate/healer-selfupdate.sh has CRLF line endings (a checkout made on Windows?): it would not run on the node"

# ---------------------------------------------------------------- paths ---------------------------
# Node paths (what the units see) are $H/...; this script touches them as $R$H/... ($R = "" on a node).
if [ -n "$R" ]; then
  H="/home/$U"; G="$U"
else
  ENT="$(getent passwd "$U")" || die 1 "no such user: $U"
  H="$(printf '%s' "$ENT" | cut -d: -f6)"; G="$(id -gn "$U")"
fi
W="$H/.config/pat-smart/workers"
ENVF="$H/.config/pat-smart/.env"
STATE="$H/.local/state/pat-smart"
# interpreter: the pipx venv when it exists (RPi5 stations), else the system python (IRIV signs) -
# the same rule as healer-selfupdate.sh, so the unit and the updater agree on the python.
VENV_PY="$H/.local/share/pipx/venvs/pat-smart/bin/python"
if [ -x "$R$VENV_PY" ]; then PY_UNIT="$VENV_PY"; PY="$R$VENV_PY"
else PY_UNIT="$(command -v python3 || echo /usr/bin/python3)"; PY="$PY_UNIT"; fi
SYSCTL="$(command -v systemctl || echo /usr/bin/systemctl)"
UNITDIR="$R/etc/systemd/system"
SUDOERS_DIR="$R/etc/sudoers.d"

as_user(){                    # run a command as the healer's account, with its HOME
  if [ -n "$R" ]; then env HOME="$R$H" "$@"
  elif command -v runuser >/dev/null 2>&1; then runuser -u "$U" -- env HOME="$H" "$@"
  else sudo -n -u "$U" env HOME="$H" "$@"; fi
}
sysd(){                       # systemctl, skipped in --root test mode
  if [ -n "$R" ]; then say "  [--root] skipped: systemctl $*"; return 0; fi
  systemctl "$@"
}
put(){                        # put MODE OWNER:GROUP SRC DST - atomic (DST.new + mv), like the updater
  if [ -n "$R" ]; then install -m "$1" "$3" "$4.new" || return 1
  else install -m "$1" -o "${2%%:*}" -g "${2##*:}" "$3" "$4.new" || return 1; fi
  mv -f "$4.new" "$4"
}

say "== pat-fleet-healer install: host=$(hostname 2>/dev/null) user=$U home=$H python=$PY_UNIT"

# ---------------------------------------------------------------- 1. .env preflight ---------------
HOLD=""
if [ -f "$R$ENVF" ]; then
  # The stream healer checks the WHOLE .env for this exact string (healers/stream_camera.py).
  # With it present it scans 192.168.1.2-220 for :554, writes the one camera it finds into .env
  # and forces that camera to H.264 - on an office LAN that is somebody's office camera.
  if grep -qF '__CAM_IP__' "$R$ENVF"; then
    if [ "$ALLOW_SCAN" = 1 ]; then
      warn "$ENVF holds the camera placeholder __CAM_IP__; --allow-camera-scan given, so the healer WILL scan this LAN for a camera and write the one it finds into .env."
    else
      HOLD="camera-placeholder"
      warn "$ENVF still holds the camera placeholder __CAM_IP__. With it the stream healer scans 192.168.1.2-220 for a camera, writes the one it finds into .env and forces it to H.264 - on the office LAN that is an office camera. The timers will NOT be enabled. Put this station's camera into RTSP_URL and re-run, or re-run with --allow-camera-scan when the board is on its station LAN."
    fi
  fi
  # UPLINK: unset or unknown = auto-detect (healers/connectivity.py): ANY Quectel modem (mmcli says
  # EC25/Quectel, or USB vendor 2c7c) is classed "ec25", and an ec25 node gets its modem reset
  # (mmcli -m any --reset) after 3 WAN-down ticks. Same parsing as the healer: last line wins.
  UPL="$(grep -E '^[[:space:]]*UPLINK=' "$R$ENVF" | tail -n 1 | cut -d= -f2- | tr -d "\"' \t\r" | tr 'A-Z' 'a-z')"
  case "$UPL" in
    ec25|robustel|none) say "  UPLINK=$UPL (set explicitly in .env)" ;;
    *) warn "UPLINK is not set explicitly in $ENVF (found: '${UPL:-nothing}'). The connectivity healer will auto-detect: any Quectel modem counts as 'ec25' and gets reset with 'mmcli -m any --reset' when the WAN is down. Add one line to .env: UPLINK=robustel (behind a Robustel router: detect + escalate only), UPLINK=ec25 (the node's own modem is its uplink) or UPLINK=none." ;;
  esac
  # A real camera address that does not answer looks like a MOVED camera to the stream healer: it
  # scans the LAN and re-points .env to a single camera it finds. Only a warning - at the station
  # that is the repair we want; on the office bench it is not.
  CAM_IP="$(grep -E '^[[:space:]]*RTSP_URL=' "$R$ENVF" | tail -n 1 | grep -oE '@[0-9]+(\.[0-9]+){3}:554' | head -n 1 | tr -d '@' | cut -d: -f1)"
  if [ -z "$R" ] && [ -n "$CAM_IP" ] && [ "$(systemctl is-enabled pat-smart-stream 2>/dev/null)" = enabled ] \
     && ! timeout 3 bash -c "exec 3<>/dev/tcp/$CAM_IP/554" 2>/dev/null; then
    warn "the camera in RTSP_URL ($CAM_IP:554) does not answer from here. The stream healer treats that as a moved camera and re-points .env to a single camera it finds on 192.168.1.0/24. If this board is not at its station, re-run with --no-enable."
  fi
else
  warn "no $ENVF yet: the healer runs only its infra healers (no DEVICE_ID) until the station .env is in place"
fi

# ---------------------------------------------------------------- 2. fetch the release -------------
TMP="$(mktemp -d)" || die 1 "mktemp failed"
trap 'rm -rf "$TMP"' EXIT
chmod 0755 "$TMP"                                   # the selftest below runs as $U
if [ -n "$FROM" ]; then
  SRC="$FROM"
  { cp "$FROM/healer.pyz" "$TMP/healer.pyz" && cp "$FROM/healer.pyz.sig" "$TMP/healer.pyz.sig"; } 2>/dev/null || \
    die 1 "need healer.pyz and healer.pyz.sig in $FROM"
else
  SRC="$BASE"
  { curl -fsSL --max-time 60 "$BASE/healer.pyz" -o "$TMP/healer.pyz" && \
    curl -fsSL --max-time 20 "$BASE/healer.pyz.sig" -o "$TMP/healer.pyz.sig"; } || \
    die 1 "download from $BASE failed (offline? use --from-dir DIR with a copy of dist/)"
fi
chmod 0644 "$TMP/healer.pyz" "$TMP/healer.pyz.sig"

# ---------------------------------------------------------------- 3. verify the signature ----------
# The SAME check the self-updater runs on every release: verify_sig() is lifted out of the very
# healer-selfupdate.sh this script installs, so the two cannot drift apart (OpenSSL 3 -rawin first,
# python-cryptography as the authority on OpenSSL 1.1 nodes, fail closed when neither exists).
VERIFY_SRC="$(sed -n '/^verify_sig(){/,/^}$/p' "$SELFUPDATE")"
case "$VERIFY_SRC" in *"return 2"*) ;; *) die 2 "verify_sig() not found in $SELFUPDATE: nothing installed" ;; esac
eval "$VERIFY_SRC"
PUB="$RELEASE_PUB"                                  # verify_sig reads $PUB and $PY
verify_sig "$TMP/healer.pyz" "$TMP/healer.pyz.sig"; VRC=$?
case "$VRC" in
  0) say "  signature OK: healer.pyz from $SRC, key selfupdate/healer-release.pub" ;;
  2) die 2 "no ed25519 verifier on this node (needs OpenSSL 3, or python3-cryptography): nothing installed" ;;
  *) die 2 "BAD signature on healer.pyz from $SRC: nothing installed" ;;
esac

# ---------------------------------------------------------------- 4. selftest on THIS node ---------
# A DRY tick into a throwaway state dir, publishing nothing (the updater's gate). With the camera
# placeholder in .env it runs against an empty .env, so the gate itself cannot start a LAN scan.
ST_ENV="$R$ENVF"
if [ -n "$HOLD" ] || [ ! -f "$ST_ENV" ]; then ST_ENV="$TMP/empty.env"; : > "$ST_ENV"; chmod 0644 "$ST_ENV"; fi
if ! ST_OUT="$(as_user env HEALER_ENV_PATH="$ST_ENV" "$PY" "$TMP/healer.pyz" selftest 2>&1)"; then
  die 2 "selftest of the new healer.pyz failed on this node: $(printf '%s' "$ST_OUT" | tail -n 1)"
fi
NEWV="$(as_user "$PY" "$TMP/healer.pyz" --version 2>/dev/null | tr -dc '0-9')"
say "  selftest OK: healer v${NEWV:-?}"

# ---------------------------------------------------------------- 5. sudoers (validated first) -----
{
  echo "# pat-fleet-healer: exactly the commands the healer runs with 'sudo -n' (written by install-healer.sh)."
  echo "# systemctl: core/systemd.py restart() and healers/stream_socket.py; mmcli: healers/connectivity.py."
  for u in $HEALER_UNITS; do
    echo "$U ALL=(root) NOPASSWD: $SYSCTL reset-failed $u, $SYSCTL restart $u"
  done
  echo "$U ALL=(root) NOPASSWD: $MMCLI -m any --reset"
} > "$TMP/pat-healer.sudoers"
chmod 0440 "$TMP/pat-healer.sudoers"
if command -v visudo >/dev/null 2>&1; then
  visudo -cf "$TMP/pat-healer.sudoers" >/dev/null 2>&1 || \
    die 2 "the generated sudoers file does not pass visudo -cf: nothing installed (a broken sudoers file locks sudo)"
  say "  sudoers OK (visudo -cf)"
elif [ -z "$R" ]; then
  die 2 "visudo not found: refusing to install an unvalidated sudoers file"
else
  say "  [--root] visudo not available here: sudoers syntax not checked"
fi

# ---------------------------------------------------------------- 6. units -------------------------
# Same text as the live fleet. The base unit already points at healer.pyz (on the live boards it
# still names the long-gone healer.py and only the drop-in makes it work); the drop-in is kept so
# both look alike and an ExecStart swap works the same way on every node.
cat > "$TMP/pat-fleet-healer.service" <<EOF
[Unit]
Description=pat-fleet-healer (ADR-037)
After=network-online.target
[Service]
Type=oneshot
User=$U
ExecStart=$PY_UNIT $W/healer.pyz
EOF
cat > "$TMP/zipapp.conf" <<EOF
[Service]
ExecStart=
ExecStart=$PY_UNIT $W/healer.pyz
EOF
cat > "$TMP/pat-fleet-healer.timer" <<EOF
[Unit]
Description=run pat-fleet-healer every 60s
[Timer]
OnBootSec=120
OnUnitActiveSec=60
[Install]
WantedBy=timers.target
EOF
cat > "$TMP/pat-healer-update.service" <<EOF
[Unit]
Description=fleet-healer pull self-update (signed, outbound-only)
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=$U
ExecStart=$W/healer-selfupdate.sh
EOF
cat > "$TMP/pat-healer-update.timer" <<EOF
[Unit]
Description=run the fleet-healer self-update every 30 min
[Timer]
OnBootSec=10min
OnUnitActiveSec=30min
RandomizedDelaySec=20min
Persistent=true
[Install]
WantedBy=timers.target
EOF

# ---------------------------------------------------------------- 7. install -----------------------
# Every check is behind us. Stop the timers so neither a tick nor the updater runs mid-install,
# and let a run that is already going finish (a oneshot is "activating" while it runs).
sysd stop pat-fleet-healer.timer pat-healer-update.timer 2>/dev/null
if [ -z "$R" ]; then
  for _ in $(seq 1 150); do
    case "$(systemctl is-active pat-fleet-healer.service pat-healer-update.service 2>/dev/null)" in
      *activating*) sleep 2 ;;
      *) break ;;
    esac
  done
fi
if [ -f "$R$W/healer.pyz" ]; then
  OLDV="$(as_user "$PY" "$R$W/healer.pyz" --version 2>/dev/null | tr -dc '0-9')"
  if [ -n "$OLDV" ] && [ -n "$NEWV" ] && [ "$OLDV" -gt "$NEWV" ] 2>/dev/null; then
    warn "replacing installed v$OLDV with the OLDER v$NEWV from $SRC; the self-updater moves it to the current release later"
  fi
fi
as_user mkdir -p "$R$W" "$R$STATE" || die 1 "cannot create $W / $STATE as $U"
mkdir -p "$UNITDIR/pat-fleet-healer.service.d" "$SUDOERS_DIR" || die 1 "cannot create $UNITDIR or $SUDOERS_DIR"
put 0644 "$U:$G" "$TMP/healer.pyz" "$R$W/healer.pyz"                 || die 1 "install healer.pyz failed"
put 0644 "$U:$G" "$RELEASE_PUB" "$R$W/healer-release.pub"           || die 1 "install healer-release.pub failed"
put 0755 "$U:$G" "$SELFUPDATE" "$R$W/healer-selfupdate.sh"          || die 1 "install healer-selfupdate.sh failed"
# provenance, in the updater's own format: this artifact came from the signed channel, so the
# updater may promote it (and later releases) to .good. Never a pending marker here.
sha256sum "$R$W/healer.pyz" | cut -d' ' -f1 > "$TMP/installed.sha256"
put 0644 "$U:$G" "$TMP/installed.sha256" "$R$STATE/installed.sha256" || die 1 "write installed.sha256 failed"
for f in pat-fleet-healer.service pat-fleet-healer.timer pat-healer-update.service pat-healer-update.timer; do
  put 0644 root:root "$TMP/$f" "$UNITDIR/$f"                       || die 1 "install $f failed"
done
put 0644 root:root "$TMP/zipapp.conf" "$UNITDIR/pat-fleet-healer.service.d/zipapp.conf" || die 1 "install zipapp.conf failed"
put 0440 root:root "$TMP/pat-healer.sudoers" "$SUDOERS_DIR/pat-healer" || die 1 "install sudoers failed"
say "  installed: workers/healer.pyz v${NEWV:-?}, healer-release.pub, healer-selfupdate.sh; 4 units + zipapp.conf; /etc/sudoers.d/pat-healer"
if [ -z "$R" ]; then
  NOPW_BAD=""
  for u in $HEALER_UNITS; do
    as_user sudo -n -l "$SYSCTL" restart "$u" >/dev/null 2>&1 || NOPW_BAD="$NOPW_BAD $u"
  done
  as_user sudo -n -l "$MMCLI" -m any --reset >/dev/null 2>&1 || NOPW_BAD="$NOPW_BAD mmcli"
  if [ -z "$NOPW_BAD" ]; then say "  NOPASSWD OK for $U (checked with sudo -n -l, nothing run)"
  else warn "sudo -n -l could not confirm NOPASSWD for:$NOPW_BAD"; fi
fi
sysd daemon-reload

# ---------------------------------------------------------------- 8. enable, or hold ---------------
# Both timers or neither: an updater without healer ticks installs a release, never sees the
# healthy tick that clears update.pending, and rolls back (or, with no .good, reports
# rollback-impossible) every cycle.
if [ -n "$HOLD" ] || [ "$NO_ENABLE" = 1 ]; then
  sysd disable --now pat-fleet-healer.timer pat-healer-update.timer 2>/dev/null
  if [ -n "$HOLD" ]; then
    say "HELD: files installed, timers NOT enabled (.env holds __CAM_IP__). Fix RTSP_URL, then re-run this script."
    exit 3
  fi
  say "DONE (--no-enable): files installed, both timers disabled. Re-run without --no-enable at the station."
  exit 0
fi

# The first tick proves the artifact AND the unit on this node, with the updater's own signal: a
# completed tick deletes update.pending (runner._clear_update_pending). Only then does the build
# become the rollback target .good - the updater's rule (proved here, from the signed channel).
as_user touch "$R$STATE/update.pending" || die 1 "cannot write $STATE as $U"
if [ -n "$R" ]; then
  as_user env HEALER_DRY_RUN=1 HEALER_NO_PUSH=1 HEALER_STATE_DIR="$R$STATE" HEALER_ENV_PATH="$R$ENVF" \
    "$PY" "$R$W/healer.pyz" >/dev/null 2>&1
  TRC=$?
else
  timeout 900 systemctl start pat-fleet-healer.service; TRC=$?
  journalctl -u pat-fleet-healer.service -n 12 --no-pager -o cat 2>/dev/null | sed 's/^/  | /'
fi
if [ -e "$R$STATE/update.pending" ]; then
  rm -f "$R$STATE/update.pending"          # a leftover marker would make the updater roll back
  sysd disable --now pat-fleet-healer.timer pat-healer-update.timer 2>/dev/null
  die 1 "the first healer tick did not complete (rc=$TRC). Both timers left disabled. Look at: journalctl -u pat-fleet-healer.service -n 50"
fi
put 0644 "$U:$G" "$R$W/healer.pyz" "$R$W/healer.pyz.good" || die 1 "write healer.pyz.good failed"
say "  first tick OK -> healer.pyz.good"
sysd enable --now pat-fleet-healer.timer pat-healer-update.timer || die 1 "systemctl enable --now failed"
[ -z "$R" ] && systemctl list-timers pat-fleet-healer.timer pat-healer-update.timer --no-pager 2>/dev/null | sed 's/^/  /'
say "DONE: healer v${NEWV:-?} installed, pat-fleet-healer.timer + pat-healer-update.timer enabled."
exit 0
