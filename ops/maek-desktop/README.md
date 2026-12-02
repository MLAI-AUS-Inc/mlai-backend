# Maek on the owner's desktop

This single-installation pilot uses an invite-only, non-federated Matrix DM with joined-only history. The owner sends a message in MLAI. The Mac companion delivers the request in the owner's visible ChatGPT Dot tab. Native tool approvals stay in ChatGPT. The worker posts only a new Dot-authored response bearing the random per-request marker. Its private approval notice links back to ChatGPT.

## Operating the pilot

Pair one active installation, its verified owner device, its existing private MLAI DM, the Matrix human and sender accounts, and the exact selected native Dot URL and handle. Keep newly allocated rooms unbound until the sender, owner and audience checks pass. Set the initial message timestamp to the time of pairing. The backend Matrix settings and read-only binding file follow the native Dot setup guide.

The backend's mounted secret directory also contains a mode 0600 `desktop-permits.json` keyed by installation UUID. Each entry has the SHA-256 digest of an independently generated random bearer credential (`key_sha256`), the authority digest returned by `dot_link.current` (`context`), and `Binding.fingerprint()` (`binding`). The read-only permit expires when the grant, verified device, room or enrollment changes. The only success response is HTTP 204.

Install `room.py` as root-owned code on the Matrix host. A dedicated unprivileged SSH account runs only that script using a restricted forced command with forwarding, PTY and user startup scripts disabled. Its root-managed, group-readable configuration at `/etc/mlai-maek-desktop/room.json` contains the room ID, owner and sender Matrix IDs, sender token, installation UUID, permit credential and initial timestamp. It uses the local Matrix proxy and HTTPS MLAI API. Keep these credentials on the host.

The owner's Mac stores its dedicated restricted SSH key, pinned host key, `ssh.conf` (host alias `maek-room`) and `profile.json` (keys `url`, `handle`, and numeric `tab`) in the owner-only directory `~/Library/Application Support/MLAI/Maek Relay`. Run `companion.py` as that user. Keep the Dot profile visible and the composer empty. No browser session credentials leave Chrome. The local SQLite journal holds pending work and clears text after delivery. A request older than two minutes that has not yet been submitted is reported as undelivered. A request whose provider receipt is ambiguous is never automatically resubmitted.

## Verification and rollback

Run `python3 -m unittest discover -s ops/maek-desktop` and `python manage.py test agent_runtime.tests.test_desktop_permit`. Verify one actual owner message, its native Dot answer, a retry, Gmail and Calendar reads, and the fixed guest reply in both shared QA rooms before retiring the old watch. Check an actual provider approval separately. Stop forwarding by removing the permit entry, then stop the Mac worker. Removing the installation's Matrix binding restores its previous routing.
