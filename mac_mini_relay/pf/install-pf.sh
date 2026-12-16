#!/bin/sh
# CallCatch pf installer for the Mac mini.  Run once:  sudo sh ~/.config/callcatch-relay/install-pf.sh
#
# What it does: only traffic TO 10.0.1.72 (the Mac mini LAN address) on TCP 8443 and 1026 is
# touched.  From 10.0.1.25 (the Home Assistant host) it passes; from any other address it is
# dropped.  SSH, screen sharing, Proton Bridge on 127.0.0.1, the spelling bridge and every
# other port and address are not matched by these rules.  The rules name no interface (SA L-1), so
# they apply whichever interface carries the LAN; loopback traffic never targets 10.0.1.72.

set -u
ANCHOR_NAME="home.arpa.callcatch"
SRC_ANCHOR="$HOME/.config/callcatch-relay/home.arpa.callcatch.anchor"
[ -n "${SUDO_USER:-}" ] && SRC_ANCHOR="$(eval echo "~$SUDO_USER")/.config/callcatch-relay/home.arpa.callcatch.anchor"
DST_ANCHOR="/etc/pf.anchors/$ANCHOR_NAME"
PFCONF="/etc/pf.conf"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="/etc/pf.conf.callcatch-backup-$STAMP"
ANCHOR_LINE="anchor \"$ANCHOR_NAME\""
LOAD_LINE="load anchor \"$ANCHOR_NAME\" from \"$DST_ANCHOR\""
PLIST="/Library/LaunchDaemons/$ANCHOR_NAME.pf.plist"
LABEL="$ANCHOR_NAME.pf"

fail() { echo "FAIL: $*"; exit 1; }

[ "$(id -u)" = "0" ] || fail "run with sudo: sudo sh ~/.config/callcatch-relay/install-pf.sh"
[ -f "$SRC_ANCHOR" ] || fail "anchor source not found: $SRC_ANCHOR"
[ -f "$PFCONF" ] || fail "$PFCONF not found"

# Safety check on the anchor: every rule must be inbound TCP to 10.0.1.72 port 8443 or 1026.
RULES_IN="$(grep -v '^[[:space:]]*#' "$SRC_ANCHOR" | grep -E '^[[:space:]]*(pass|block)')"
[ -n "$RULES_IN" ] || fail "anchor has no rules; nothing changed"
BAD="$(printf '%s\n' "$RULES_IN" | grep -Ev '^(block drop in quick|pass in quick) proto tcp from (! )?[^ ]+ to \$mini port \{ 8443, 1026 \}( flags S/SA keep state)?$' || true)"
[ -z "$BAD" ] || fail "anchor contains a rule outside 'to 10.0.1.72 port { 8443, 1026 }'; nothing changed"
grep -q '^mini = "10.0.1.72"' "$SRC_ANCHOR" || fail "anchor mini address is not 10.0.1.72; nothing changed"
grep -q '^ha_host = "10.0.1.25"' "$SRC_ANCHOR" || fail "anchor HA address is not 10.0.1.25; nothing changed"

cp -p "$PFCONF" "$BACKUP" || fail "could not back up $PFCONF"
echo "backup: $BACKUP"

restore() {
  cp -p "$BACKUP" "$PFCONF"
  pfctl -f "$PFCONF" >/dev/null 2>&1
  echo "restored $PFCONF from $BACKUP"
}

install -o root -g wheel -m 644 "$SRC_ANCHOR" "$DST_ANCHOR" || { restore; fail "could not install $DST_ANCHOR"; }

# Idempotent: add each line only if it is not already present (ignoring leading/trailing spaces).
add_line() {
  if grep -Eq "^[[:space:]]*$(printf '%s' "$1" | sed 's/[.[\*^$\/]/\\&/g')[[:space:]]*$" "$PFCONF"; then
    echo "already present: $1"
  else
    printf '%s\n' "$1" >> "$PFCONF"
    echo "added: $1"
  fi
}
add_line "$ANCHOR_LINE"
add_line "$LOAD_LINE"

if ! pfctl -nf "$PFCONF" 2>&1; then
  restore
  fail "pfctl -nf rejected the new $PFCONF"
fi
if ! pfctl -a "$ANCHOR_NAME" -nf "$DST_ANCHOR" 2>&1; then
  restore
  fail "pfctl -nf rejected the anchor"
fi
echo "validation: ok"

pfctl -f "$PFCONF" 2>&1 || { restore; fail "could not load $PFCONF"; }
pfctl -E 2>&1 | grep -v 'already enabled' || true

# Keep pf enabled after a reboot.  pf itself is not enabled at boot unless something enables it.
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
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
chown root:wheel "$PLIST"; chmod 644 "$PLIST"
plutil -lint "$PLIST" >/dev/null || fail "LaunchDaemon plist is invalid"
launchctl bootout system/"$LABEL" 2>/dev/null || true
launchctl bootstrap system "$PLIST" || fail "could not load $PLIST"
echo "LaunchDaemon: $PLIST loaded"

echo "--- anchor rules ---"
RULES="$(pfctl -a "$ANCHOR_NAME" -sr 2>&1)"
echo "$RULES"
STATUS="$(pfctl -s info 2>&1 | head -1)"
echo "pf: $STATUS"
LD="$(launchctl print system/"$LABEL" >/dev/null 2>&1 && echo loaded || echo missing)"
echo "LaunchDaemon: $LD"

OK=1
echo "$RULES" | grep -q 'block drop in quick inet proto tcp from ! 10.0.1.25 to 10.0.1.72 port' || OK=0
echo "$RULES" | grep -q 'pass in quick inet proto tcp from 10.0.1.25 to 10.0.1.72 port' || OK=0
echo "$STATUS" | grep -q 'Enabled' || OK=0
[ "$LD" = "loaded" ] || OK=0
if [ "$OK" = "1" ]; then
  echo "PASS: CallCatch pf rules active (only 10.0.1.25 may reach 10.0.1.72:8443 and :1026); pf enabled; survives reboot."
else
  echo "FAIL: see the lines above.  To undo: sudo cp -p $BACKUP $PFCONF && sudo pfctl -f $PFCONF"
  exit 1
fi
