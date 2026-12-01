# Native Dot sign-in pilot

Apps & agents can start a handoff to a qualified broker for an existing personal Dot. This is a backend contract. The current Beeper ChatGPT Dots connector has no supported provider redirect that can complete it. Leave the broker unset until a provider-authorized adapter can establish a new native session and confirm the selected Dot.

## Owner API

All routes use the existing `/api/v1/agent-runtime/` prefix. Configure the API issuer as the actual public HTTPS API origin.

- `POST installations/{id}/link/` receives `{"authorize_bridge":true}` with owner authentication and the verified enrolling device's `X-MLAI-Public-Key`. It returns an API-origin `url` and `expires_in` of 900 seconds. Each new start supersedes the previous pending request for that grant.
- Opening the URL sends the browser to the configured broker. Both ends must suppress query strings in access and analytics logs. Only the opaque state and installation identifier are forwarded.
- `GET installations/{id}/link/` returns `{"linked": true}` after verifying the bound room's current privacy and participants. Any verified device of the authenticated owner can check it. The installations response supplies `native_dm_channel_id` for the Message action. The UI should poll only while the owner is linking.
- An eligible, unbound installation includes `native_link_available: false` while the provider is unavailable. A broker URL or Matrix file on its own cannot enable this action.

## Broker

Enable only explicitly enrolled installation UUIDs in `AGENT_RUNTIME_DOT_LINK_INSTALLATIONS`. Use a pinned HTTPS authorization endpoint in `AGENT_RUNTIME_DOT_LINK_BROKER_URL` and a separate strong `AGENT_RUNTIME_DOT_LINK_SERVICE_KEY` on both services. The existing Matrix origin, private CA and read-only bindings file are also required for completion. Host binding updates belong to the broker and must be atomic. No database migration is required.

The broker makes the following authenticated POST requests with its dedicated bearer credential.

1. Publish readiness to `internal/dot-link/{id}/readiness/` with `method` set to `native-provider-redirect-v1`, a boolean `ready`, and a `pairing` SHA-256 digest identifying the pilot's expected upstream provider account and existing Dot. Derive it from stable provider IDs. A display name or email address alone is insufficient. The broker must positively verify native provider authorization is available for this installation before each positive report. The report expires after 90 seconds. Report `ready: false` to withdraw it immediately.
2. At the browser handoff, retain the MLAI state server-side. Run the provider's supported native authorization flow with its own browser session, CSRF protection and provider-required PKCE. Verify the authenticated account and selected Dot against the original pairing. The broker owns provider tokens and must enforce provider sign-out and revocation. Do not collect an existing browser session credential or put provider tokens in URLs, backend logs or MLAI storage.
3. Stage the private one-to-one room in the operator-owned Matrix file for this installation. Set `link_state_sha256` to the lowercase SHA-256 digest of the original MLAI state. The existing room and channel must be exclusive to this installation. Keep `retire_legacy_watch` false until live DM and guest acceptance. A broker-staged entry cannot serve conversations until it matches the completed handoff.
4. POST `{"state":"…","binding":"…","pairing":"…"}` to `internal/dot-link/{id}/complete/`. `binding` is the lowercase SHA-256 fingerprint returned by `Binding.fingerprint()` for the staged entry. The backend checks the transaction, provider pairing, room membership, privacy and active signed enrollment. The callback is safely repeatable for the same room and live transaction. An expired, superseded or mismatched request cannot activate a different conversation.

The broker heartbeat is a trusted capability attestation. The backend verifies the current room membership, including outstanding invitations. [Matrix membership API](https://spec.matrix.org/latest/client-server-api/#get_matrixclientv3roomsroomidmembers) Live pilot qualification also requires provider-native Gmail and Calendar results and approvals in the owner's MLAI DM, plus independent owner-only guest replies in shared rooms. Synthetic broker tests cover the handoff contract only.
