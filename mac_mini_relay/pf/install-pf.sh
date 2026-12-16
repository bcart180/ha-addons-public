#!/bin/sh
# CallCatch pf installer for the Mac mini.  Run once:  sudo sh ~/.config/callcatch-relay/install-pf.sh
#
# What it does: only traffic TO 10.0.1.72 (the Mac mini LAN address) on TCP 8443 and 1026 is
# touched.  From 10.0.1.25 (the Home Assistant host) it passes; from any other address it is
# dropped.  SSH, screen sharing, Proton Bridge on 127.0.0.1, the spelling bridge and every
# other port and address are not matched by these rules.  The rules name no interface (SA L-1), so
# they apply whichever interface carries the LAN; loopback traffic never targets 10.0.1.72.
#
# 2026-12-15 follow-up (SA re-gate of PR #96): R-L1 exact anchor allowlist, R-L2 newline before
# append, R-I2 set -e and checked chown/chmod, R-I3 restore on LaunchDaemon or final-check
# failure, R-I4 no eval.

set -eu
ANCHOR_NAME="home.arpa.callcatch"
SRC_ANCHOR="${HOME}/.config/callcatch-relay/home.arpa.callcatch.anchor"
if [ -n "${SUDO_USER:-}" ]; then
  # No eval: look the home directory up, and accept only a plain user name.
  case "${SUDO_USER}" in
    *[!A-Za-z0-9._-]* | "") echo "FAIL: unexpected SUDO_USER; nothing changed"; exit 1 ;;
  esac
  SUDO_HOME="$(dscl . -read "/Users/${SUDO_USER}" NFSHomeDirectory 2>/dev/null | sed -n 's/^NFSHomeDirectory: //p')"
  [ -n "${SUDO_HOME}" ] || { echo "FAIL: could not find the home directory of ${SUDO_USER}; nothing changed"; exit 1; }
  SRC_ANCHOR="${SUDO_HOME}/.config/callcatch-relay/home.arpa.callcatch.anchor"
fi
DST_ANCHOR="/etc/pf.anchors/${ANCHOR_NAME}"
PFCONF="/etc/pf.conf"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="/etc/pf.conf.callcatch-backup-${STAMP}"
ANCHOR_LINE="anchor \"${ANCHOR_NAME}\""
LOAD_LINE="load anchor \"${ANCHOR_NAME}\" from \"${DST_ANCHOR}\""
PLIST="/Library/LaunchDaemons/${ANCHOR_NAME}.pf.plist"
LABEL="${ANCHOR_NAME}.pf"
PLIST_BACKUP="/etc/${ANCHOR_NAME}.pf.plist.callcatch-backup-${STAMP}"

fail() { echo "FAIL: $*"; exit 1; }

[ "$(id -u)" = "0" ] || fail "run with sudo: sudo sh ~/.config/callcatch-relay/install-pf.sh"
[ -f "${SRC_ANCHOR}" ] || fail "anchor source not found: ${SRC_ANCHOR}"
[ -f "${PFCONF}" ] || fail "${PFCONF} not found"

# R-L1: the anchor must be exactly the four CallCatch lines (comments and blank lines aside),
# each exactly once.  Any other line, a repeat, or a missing line is refused.
guard_anchor() {
  awk '
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    $0 == "ha_host = \"10.0.1.25\"" { ha++; next }
    $0 == "mini = \"10.0.1.72\"" { mini++; next }
    $0 == "block drop in quick proto tcp from ! $ha_host to $mini port { 8443, 1026 }" { blk++; next }
    $0 == "pass in quick proto tcp from $ha_host to $mini port { 8443, 1026 } flags S/SA keep state" { pas++; next }
    { bad = 1 }
    END { exit (bad || ha != 1 || mini != 1 || blk != 1 || pas != 1) }
  ' "$1"
}
guard_anchor "${SRC_ANCHOR}" || fail "anchor is not exactly the CallCatch rules; nothing changed"

cp -p "${PFCONF}" "${BACKUP}" || fail "could not back up ${PFCONF}"
echo "backup: ${BACKUP}"
HAD_PLIST=0
HAD_ANCHOR=0
if [ -f "${PLIST}" ]; then
  cp -p "${PLIST}" "${PLIST_BACKUP}" || fail "could not back up ${PLIST}"
  HAD_PLIST=1
fi
[ -f "${DST_ANCHOR}" ] && HAD_ANCHOR=1

restore() {
  cp -p "${BACKUP}" "${PFCONF}" || echo "could not restore ${PFCONF}; backup is ${BACKUP}"
  pfctl -f "${PFCONF}" >/dev/null 2>&1 || true
  echo "restored ${PFCONF} from ${BACKUP}"
}

# R-I3: undo everything this run changed: pf.conf, the loaded rules, the anchor file and the
# LaunchDaemon.  A LaunchDaemon or anchor from an earlier successful install is put back.
undo_all() {
  launchctl bootout system/"${LABEL}" >/dev/null 2>&1 || true
  if [ "${HAD_PLIST}" = "1" ]; then
    cp -p "${PLIST_BACKUP}" "${PLIST}" || echo "could not restore ${PLIST}"
    launchctl bootstrap system "${PLIST}" >/dev/null 2>&1 || true
    echo "restored the earlier LaunchDaemon ${PLIST}"
  else
    rm -f "${PLIST}"
    echo "removed LaunchDaemon ${PLIST}"
  fi
  if [ "${HAD_ANCHOR}" = "0" ]; then rm -f "${DST_ANCHOR}"; fi
  restore
}

install -o root -g wheel -m 644 "${SRC_ANCHOR}" "${DST_ANCHOR}" || { restore; fail "could not install ${DST_ANCHOR}"; }

# R-L2: if pf.conf does not end with a newline, add one before appending.
ensure_newline() {
  if [ -s "${PFCONF}" ] && [ -n "$(tail -c 1 "${PFCONF}")" ]; then
    printf '\n' >> "${PFCONF}"
  fi
}

# Idempotent: add each line only if it is not already present (ignoring leading/trailing spaces).
add_line() {
  if grep -Eq "^[[:space:]]*$(printf '%s' "$1" | sed 's/[.[\*^$\/]/\\&/g')[[:space:]]*$" "${PFCONF}"; then
    echo "already present: $1"
  else
    ensure_newline
    printf '%s\n' "$1" >> "${PFCONF}"
    echo "added: $1"
  fi
}
add_line "${ANCHOR_LINE}"
add_line "${LOAD_LINE}"

if ! pfctl -nf "${PFCONF}" 2>&1; then
  undo_all
  fail "pfctl -nf rejected the new ${PFCONF}"
fi
if ! pfctl -a "${ANCHOR_NAME}" -nf "${DST_ANCHOR}" 2>&1; then
  undo_all
  fail "pfctl -nf rejected the anchor"
fi
echo "validation: ok"

pfctl -f "${PFCONF}" 2>&1 || { undo_all; fail "could not load ${PFCONF}"; }
pfctl -E 2>&1 | grep -v 'already enabled' || true

# Keep pf enabled after a reboot.  pf itself is not enabled at boot unless something enables it.
if ! cat > "${PLIST}" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/sbin/pfctl</string>
    <string>-E</string>
    <string>-f</string>
    <string>/etc/pf.conf</string>
  </array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
PL
then
  undo_all; fail "could not write ${PLIST}"
fi
chown root:wheel "${PLIST}" || { undo_all; fail "could not set owner of ${PLIST}"; }
chmod 644 "${PLIST}" || { undo_all; fail "could not set mode of ${PLIST}"; }
plutil -lint "${PLIST}" >/dev/null || { undo_all; fail "LaunchDaemon plist is invalid"; }
launchctl bootout system/"${LABEL}" >/dev/null 2>&1 || true
launchctl bootstrap system "${PLIST}" || { undo_all; fail "could not load ${PLIST}"; }
echo "LaunchDaemon: ${PLIST} loaded"

echo "--- anchor rules ---"
RULES="$(pfctl -a "${ANCHOR_NAME}" -sr 2>&1)" || RULES=""
echo "${RULES}"
STATUS="$(pfctl -s info 2>/dev/null | grep -m1 '^Status:')" || STATUS=""
echo "pf: ${STATUS}"
LD="$(launchctl print system/"${LABEL}" >/dev/null 2>&1 && echo loaded || echo missing)"
echo "LaunchDaemon: ${LD}"

OK=1
echo "${RULES}" | grep -q 'block drop in quick inet proto tcp from ! 10.0.1.25 to 10.0.1.72 port' || OK=0
echo "${RULES}" | grep -q 'pass in quick inet proto tcp from 10.0.1.25 to 10.0.1.72 port' || OK=0
echo "${STATUS}" | grep -q 'Enabled' || OK=0
[ "${LD}" = "loaded" ] || OK=0
if [ "${OK}" = "1" ]; then
  echo "PASS: CallCatch pf rules active (only 10.0.1.25 may reach 10.0.1.72:8443 and :1026); pf enabled; survives reboot."
else
  undo_all
  echo "FAIL: final checks failed; pf.conf and LaunchDaemon restored.  Backup kept at ${BACKUP}"
  exit 1
fi
