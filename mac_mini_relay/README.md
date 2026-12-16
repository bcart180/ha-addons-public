# CallCatch relays on the Mac mini

Rule 7 (Bryson, 2026-12-09): mail on Bryson's behalf leaves only through Proton Bridge on the Mac mini.
Proton Bridge listens on 127.0.0.1 only, so the CallCatch add-on on the Home Assistant host reaches it through
two small relays on the Mac mini.  Both are Python 3.9 standard library only and run under the
macOS /usr/bin/python3 as the logged-in user (LaunchAgents, KeepAlive), never as root.

| Relay | File | LaunchAgent | Listens | Carries |
|---|---|---|---|---|
| GDIT work notice | callcatch_gdit_relay.py | home.arpa.callcatch-gdit-relay | Mac mini LAN IPv4, TCP 8443, HTTPS | POST /v1/gdit-notice from the add-on's gdit_relay sender |
| Proton phone-message email | callcatch_smtp_relay.py | home.arpa.callcatch-smtp-relay | Mac mini LAN IPv4, TCP 1026, raw TCP | the add-on's own email (mail_backend smtp), STARTTLS end to end to Bridge |

## GDIT notice relay (callcatch_gdit_relay.py)

Checks, in order, all fail closed:

1. Source IPv4 on the allowlist (the HA host), checked before the TLS handshake.  Others are closed unanswered.
2. TLS 1.2+ with the relay's own self-signed certificate.  The add-on pins its SHA-256 (gdit_relay_tls_sha256).
3. Global lockout for 10 minutes after 5 bad tokens in 10 minutes.
4. Bearer token compared in constant time (hmac.compare_digest over SHA-256 digests) before the path,
   content type or body is read.  401 on a missing or wrong token.
5. POST only, exact path, application/json, body of at most 16 KB, exact key set {ref, to, subject, text, html},
   ref matches CC-XXXXX.
6. "to" must be exactly the one GDIT address pinned in this file (the same constant as the add-on).
7. The exact CallCatch 0.9.8 notice shape: "Call from <label>", "Callback: (XXX) XXX-XXXX" or "not provided",
   "Time: ...", "Voicemail left: Yes/No", and the fixed line "Missed call. Details are in CallCatch at home."
   Nothing else: no synopsis, summary or transcript text.  The label is "unknown caller", "Family member",
   or a plain name (letters, spaces, . ' -, at most 4 words, no digits).  A "Family member" notice must read
   "Callback: not provided".  The HTML is rebuilt here and compared byte for byte; the subject must repeat
   the label; no CR/LF, links, tel: or "@".  A CI test keeps the HTML builder equal to the add-on's.
8. Idempotency-Key must be "callcatch-gdit-<ref>".  Keys are kept 48 hours (only the SHA-256 of the key and
   of the body, never the body).  A repeat answers 200 "duplicate" and sends nothing.  A key marked
   "sending" for under 2 minutes answers 409 (retryable); older than that means the relay died mid-send,
   and the notice is sent again (at least once: a duplicate work notice is harmless, a lost one is not).
9. Caps: 10 sends per hour, 30 per day (429, retryable in the add-on; the add-on drops it at 15 minutes).
10. Proton Bridge SMTP on 127.0.0.1 only, STARTTLS required, Bridge certificate SHA-256 pinned before
    login.  From: "Bryson Carter" <the Proton Bridge address from config.json "from_addr", which must be a proton.me or
    protonmail.com address>; envelope sender is the same; To is the pinned address.
    Bridge credentials are read at send time from ~/.config/proton-bridge.env (mode 600, never logged).

Answers: 200 sent or duplicate; 400/403/413/415/422 refused (the add-on parks the job); 401; 409/429/502 retryable
(502 carries a code such as bridge-pin).  Logs: time, ref, HTTP status and a short code; denied source
addresses.  Never a subject, body, name, number, token or address.  Log file mode 600, rotated at 1 MB x 3.
Health: GET /healthz answers "ok" with no detail (allowlisted source only).

## Proton phone-message email (callcatch_smtp_relay.py), design choice

The add-on already has a reviewed SMTP client (0.8.12): STARTTLS before AUTH, Bridge certificate pinned
(smtp_tls_sha256), recipient limited to Bryson's own Proton address, From "Bryson Carter".  The simplest design
that keeps Rule 7 is a byte pipe: HA host -> Mac mini LAN:1026 -> 127.0.0.1:1025 Bridge.  The pipe never
terminates TLS, so it sees ciphertext after the greeting and never sees the password or the message.  No add-on
code changes; Phase B only sets mail_backend to smtp.

Trade-off (Security Audit 2026-12-11, section 6): the Bridge password sits in the add-on options (and so in
HA backups, which are password-protected).  The target design (B-lite) is a second endpoint on the HTTPS relay,
/v1/phone-message, with the recipient pinned to Bryson's Proton address and the password only on the Mac
mini.  That needs an add-on sender change and is the follow-up; until then this pipe is the interim, with the
SA conditions: source allowlist plus pf, rotation of the Bridge password after any HA incident.

Pipe limits: one LAN IPv4 bind, source allowlist (deny logged with the source), 4 connections, 60 s idle,
120 s absolute lifetime (SA R-L1), 4 MiB per connection, fixed upstream 127.0.0.1.

## Install (Mac mini)

- Code: ~/house-services/callcatch-relay/ (dir 700, files 600).
- Secrets and config: ~/.config/callcatch-relay/ (dir 700): config.json (600), token (600, 48 random
  characters, also set as the add-on option gdit_relay_token), relay.key (600), relay.crt.
- Certificate: openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=callcatch-relay.home.arpa".
  Pin: openssl x509 -in relay.crt -outform der | shasum -a 256.
- LaunchAgents: fill the templates in launchd/ and launchctl bootstrap gui/$(id -u) <plist>.
- pf one-shot installer (needs an admin password, run once at the Mac mini): sudo sh ~/.config/callcatch-relay/install-pf.sh (pf/install-pf.sh).  It backs up pf.conf, installs the anchor, adds the two pf.conf lines only if missing, refuses any anchor that is not exactly the four CallCatch lines (SA R-L1), adds a missing trailing newline to pf.conf before appending (SA R-L2), validates with pfctl -nf, loads and enables pf, installs LaunchDaemon /Library/LaunchDaemons/home.arpa.callcatch.pf.plist, and prints PASS/FAIL with the anchor rules.  If any step after the backup fails, including the LaunchDaemon step or the final checks, it restores pf.conf and removes the LaunchDaemon it added (SA R-I3).  Manual steps, if preferred: copy pf/home.arpa.callcatch.anchor.template filled in to
  /etc/pf.anchors/home.arpa.callcatch, add to /etc/pf.conf the two lines
  anchor "home.arpa.callcatch" and load anchor "home.arpa.callcatch" from "/etc/pf.anchors/home.arpa.callcatch",
  then sudo pfctl -f /etc/pf.conf && sudo pfctl -e.  To survive reboot, pf must be enabled at boot
  (a LaunchDaemon running pfctl -e, or the macOS firewall setting that enables pf).

## Renewal and rotation

- Relay certificate (825 days): generate a new pair, then update the add-on option gdit_relay_tls_sha256, then
  restart the LaunchAgent and the add-on.
- Token: write a new token file, update gdit_relay_token, restart both.
- Bridge certificate changes (Bridge reinstall): update bridge_pin in config.json and the add-on smtp_tls_sha256.

## Tests

pytest -q mac_mini_relay/tests: bad token, lockout, pin mismatch against a throwaway STARTTLS server (no AUTH,
MAIL, RCPT or DATA reach it), pin match (From and recipient), shape refusals (synopsis, transcript, changed fixed
line, links, header injection, a sentence as the label), Family member with a number, wrong recipient, replay
dedupe and 24-hour retention, crash mid-send, caps, allowlist before TLS, no PII in logs, add-on parity.
