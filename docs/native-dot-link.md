# Native Dot sign-in pilot

## One-click sign-in through the hosted bridge (bridge-signin-v1)

For owners listed in `AGENT_RUNTIME_BRIDGE_SIGNIN_USERS`, with `AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED` on, the link routes below drive Beeper's ChatGPT Dots bridge on MLAI's private bridge host instead of a broker. This is the Beeper model: **the bridge host holds the member's ChatGPT session**, which reaches their whole ChatGPT account, not only the Dot. It replaces the "do not collect an existing browser session credential" rule for those owners only, and needs the owner's explicit acceptance before anyone else is listed. Host setup and lifecycle: [`ops/agent_bridges/README.md`](../ops/agent_bridges/README.md). Code: `agent_runtime/bridge_signin.py`.

All routes need owner authentication and a verified device's `X-MLAI-Public-Key`. Any verified owner device may start hosted sign-in. The device that started it must finish it.

- `POST installations/{id}/link/` with `{"authorize_bridge":true}` returns `{"method":"bridge-signin-v1","step":{…},"expires_in":900}`. `step` is the bridge's own step without its login handle: `type` (`cookies` for ChatGPT), `step_id`, `instructions`, and the type's parameters. For `cookies` the client opens `cookies.url` in a private window, runs `cookies.extract_js` after each load, and submits the object it resolves to. A new start cancels any earlier attempt.
- `POST installations/{id}/link/step/` with `{"step_id":…,"fields":{…}}` (no `fields` for `display_and_wait`). The values go to the bridge once and are never stored or logged. Returns the next `step`, or the link state below. Refusals are 400 with a message safe to show.
- `POST installations/{id}/link/cancel/` when the owner closes the window.
- `GET installations/{id}/link/` returns `{"linked":bool,"state":…,"native_dm_channel_id"?}`. `state` is `none`, `signing_in`, `finishing` (signed in, the Dot's room is still being made: keep polling), `connected` or `reconnect_required`.
- `GET installations/{id}/link/profile/` returns the private display name, provider name, name and picture sources, and the binding and preference revisions. A provider picture, when selected and available, contains `type`, base64 `data` and `sha256`. The server reads the verified Dot's Matrix profile and accepts local PNG, JPEG, GIF or WebP up to 5 MB. New connections prefer the provider name. Existing aliases and explicit picture choices are preserved.
- `POST installations/{id}/link/profile/` takes both current revisions plus `name_source` (provider or installation), `picture_source` (provider, installation or cleared), or both. A stale choice returns 409. Private preferences are scoped to the binding.
- For an explicit community publication, `GET installations/{id}/link/picture/?publish=<binding_revision>` returns the verified source image. The client uploads the selected image to MLAI Chat and submits its URL with both revisions to `installations/{id}/picture/`. Opening a managed Dot conversation or settings only reads its private profile.
- `DELETE installations/{id}/link/` logs the bridge out, which deletes the tokens, and stops serving the room.
- Apps & agents adds `native_link_method: "bridge-signin-v1"` and `native_link_state`. The conversation GET adds `connection`, and sends are refused while it is `reconnect_required`.

## Private conversation presentation

The installation descriptor supplies `native_dm_channel_id` and, for a verified hosted link, `native_profile_available` and `native_profile_binding_revision`. Use the owner's authenticated, verified device for all conversation reads and actions.

- Request `GET installations/{id}/conversation/{channel}/?presentation=2`. Each row identifies its author and original event. The response supplies `binding_revision` and an optional signed `next_cursor` for the next request's `before`. Older clients can continue reading the original timeline shape.
- Submit text with a stable client transaction ID or submit a single question choice with the exact upstream event and choice IDs. Include the current binding revision. A 202 acknowledges the Matrix receipt. Reload the timeline for the authoritative reply or poll closure.
- Show question choices only when the bridge supplies a recognized interaction. Permission, browser and unsupported interactions take the owner to the provider. Assets are fetched on demand at `conversation/{channel}/media/` under the same installation, with the event ID and binding revision. Inline previews use validated passive media types.
- The bridge image must include the pinned Beeper presentation extension for new typed events. The rich timeline also accepts the hosted Beeper converter’s original plain option pickers after checking the bound Dot sender, the numbered option IDs, the disclosed single-choice schema, the matching numbered message body, unique labels, and the absence of edits. Submission requires the current binding revision. An unmarked form with a Decline command, a tool approval, an unfamiliar schema, or an unverifiable edit history opens in ChatGPT. Older clients retain their readable fallback. The upstream bridge, loopback Synapse and private pilot checks cover different parts of this path. See [bridge build and operations](../ops/agent_bridges/README.md).

### Replying and reacting

Use the capabilities returned by the current conversation page. Omitted capabilities are unavailable. Every action goes to the same conversation URL with the signed-in owner's verified device header. Keep the same transaction ID when retrying an unchanged action.

- For a reply, include the original author, message reference and selected passage or whole message as quoted material in `text`, separate from the owner's new request. The combined text limit is 12,000 UTF-8 bytes. Text-only connectors receive that context through the usual message field.
- When `native_replies` is true, also send `reply_to` with the original message ID alongside `text`, `transaction_id` and `binding_revision`. The service checks the original event against the current room, participants and link date, preserves the text and adds a Matrix `m.in_reply_to` relationship. Use the original ID after an edit. The desktop companion passes the text through, while the [hosted bridge](https://github.com/beeper/chatgpt-dots/blob/da9c02a59766a916130a96b79bfe76dbc5b344d4/docs/architecture.md#messages-and-recovery) also maps the parent to ChatGPT.
- With `reaction_mode` set to `matrix` or `private`, submit only `reaction_to` (original message ID), `emoji`, `transaction_id` and `binding_revision`. Choose one Unicode emoji from the client catalogue. An empty string removes it. A successful request returns HTTP 202 and the selected `emoji`. The next rich history read includes `my_reaction` for messages with an active owner reaction.
- If a Matrix annotation targets an older page, the current page carries it in `owner_reactions`, keyed by the target event ID. Apply these entries only to matching messages in the same binding revision. The newest loaded page wins. Rebuild the mapping on refresh so removed reactions disappear.
- Hosted ChatGPT Dots support one reaction per participant and message. A new Matrix annotation replaces the previous emoji. Only a verified owner annotation on that message can be removed. Private inbox and Grok routine reactions stay in the owner's MLAI conversation. No reaction produces a text request, triggers an agent turn or submits a poll answer.
- Keep approval cards, polls and provider handoffs on their own controls. ChatGPT task cards do not accept reactions. A changed binding returns HTTP 409. Reopen the conversation before choosing another target.

## Broker contract

Apps & agents can start a fresh MLAI conversation with the owner’s existing personal Dot through a qualified broker. A connector only needs to send new messages to that Dot and receive subsequent replies and approval updates. This is a backend contract. The current Beeper ChatGPT Dots connector has no supported provider redirect that can complete it. Leave the broker unset until a provider-authorized adapter can establish a new native session and confirm the selected Dot.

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
3. Stage the private one-to-one room in the operator-owned Matrix file for this installation. Establish the provider’s post-link delivery cursor without importing old messages. On the first successful handoff the backend sets a permanent lower bound for this MLAI timeline using its own completion time. Reconnect keeps the same starting point. Set `link_state_sha256` to the lowercase SHA-256 digest of the original MLAI state. The existing room and channel must be exclusive to this installation. Keep `retire_legacy_watch` false until live DM and guest acceptance. A broker-staged entry cannot serve conversations until it matches the completed handoff.
4. POST `{"state":"…","binding":"…","pairing":"…"}` to `internal/dot-link/{id}/complete/`. `binding` is the lowercase SHA-256 fingerprint returned by `Binding.fingerprint()` for the staged entry. The backend checks the transaction, provider pairing, room membership, privacy and active signed enrollment. The callback is safely repeatable for the same room and live transaction. An expired, superseded or mismatched request cannot activate a different conversation.

Beeper’s standalone bridge connects the account’s primary Dot and establishes this kind of forward-only baseline. A fresh MLAI DM can therefore work without listing the owner’s ordinary ChatGPT conversations. [Upstream messaging and recovery](https://github.com/beeper/chatgpt-dots/blob/da9c02a59766a916130a96b79bfe76dbc5b344d4/docs/architecture.md#messages-and-recovery)

The broker heartbeat is a trusted capability attestation. The backend verifies the current room membership, including outstanding invitations. [Matrix membership API](https://spec.matrix.org/latest/client-server-api/#get_matrixclientv3roomsroomidmembers) Live pilot qualification also requires provider-native Gmail and Calendar results and approvals in the owner's MLAI DM, plus independent owner-only guest replies in shared rooms. Synthetic broker tests cover the handoff contract only.

## Run the Dot adapter against local Synapse

Run `.venv/bin/python scripts/check_dot_matrix_synapse.py` from the backend checkout with `synapse_homeserver` on PATH, or set `SYNAPSE_HOMESERVER` to the executable in a separate Synapse installation. The check starts a disposable TLS homeserver bound to loopback and uses three synthetic Matrix accounts. It exercises private messages, idempotent retries, shared-reply correlation, approvals and guest isolation. Synapse uses its own temporary SQLite file. Live OpenAI sign-in and private tool calls require the connected pilot below.

This command uses the tested Synapse version in an isolated environment and the backend dependencies in the repository's virtual environment.

```sh
uv run --no-project --isolated --python 3.11 --with 'matrix-synapse==1.166.0' -- \
  .venv/bin/python scripts/check_dot_matrix_synapse.py
```

## Test a directly connected pilot DM

The same smoke test works with the MLAI conversation contract for `openai-dot`, `meta-muse` and `grok-bot`. Its read-only inventory can run before a connector exists. A real native conversation requires a qualified transport registered for that provider, an owner-linked pilot installation and its private DM. Muse and Grok currently have catalog entries only.

Use dedicated MLAI QA access tokens issued for the API under test and verified device public keys. Provide `MLAI_PILOT_OWNER_ACCESS_TOKEN` and `MLAI_PILOT_OWNER_PUBLIC_KEY` through the QA environment. For an isolated QA deployment, set `MLAI_PILOT_API_ORIGIN` to that deployment's HTTPS origin; the default is `https://api.mlai.au`. The command contacts only that backend. The owner connects the provider through Apps & agents. The command takes no provider credentials.

```sh
python3 scripts/check_direct_agent_pilot.py meta-muse --community "$MLAI_QA_COMMUNITY"
```

Once the owner has a linked pilot DM, supply a second MLAI account with `MLAI_PILOT_GUEST_ACCESS_TOKEN` and `MLAI_PILOT_GUEST_PUBLIC_KEY` and select the owner's installation. Running the command with `--installation` checks that the owner can read the exact DM, that the guest can authenticate and list installations, and that the same DM returns 404 to the guest. Add `--send-probe` for the private message test.

```sh
python3 scripts/check_direct_agent_pilot.py grok-bot --community "$MLAI_QA_COMMUNITY" \
  --installation "$MLAI_QA_INSTALLATION" --send-probe
```

The send test asks the agent to echo a fresh random marker and retries with the same transaction ID. It requires one owner message matching the receipt, followed by a new agent-authored text event matching the marker, in the native DM timeline. A duplicate receipt mismatch, a local echo, an approval prompt or a historical reply fails the check. The operator sees only the check outcome. Exit 2 means a prerequisite is missing or an installation must be selected, exit 1 means a check failed, and exit 0 indicates the selected checks passed.

To qualify the full product, also verify the same marker in the owner's existing provider conversation, exercise a real provider approval and both confirmation and revocation, and invoke an actual test tool from the private DM. In each shared test room, have the separate account mention the agent and verify exactly one local owner-only reply and zero upstream calls. For Muse, check read-only side chats on attempted writes. For Grok Bot, use two existing bots and verify their messages stay in their respective DMs.

### Verify private Gmail and Calendar tool reads

Use two fresh, private test fixtures that already exist on the owner's connected accounts. The email subject is `MLAI-QA-GMAIL-<id>`. The calendar event title is `MLAI-QA-CALENDAR-<id>` and it falls within the next seven days. Use one unique 12–64 character ID containing only letters, digits and hyphens. Put a different randomly generated 32-character lowercase hexadecimal QA code in the email body and the event description. Choose values known only to the operator and present only in their respective fixture. Supply the ID as `MLAI_PILOT_FIXTURE_ID` and the two expected codes via the QA environment as `MLAI_PILOT_GMAIL_CODE` and `MLAI_PILOT_CALENDAR_CODE`. Use new fixtures for each run because the native DM retains the codes in the answer.

```sh
python3 scripts/check_direct_agent_pilot.py openai-dot --community "$MLAI_QA_COMMUNITY" \
  --installation "$MLAI_QA_INSTALLATION" --verify-tools
```

After checking owner access and guest denial, this mode sends a single read-only tool request. The prompt contains the fixture titles and a fresh response marker. The expected codes stay in the operator process. Maek's reply in the original private DM must contain both codes and the marker after the matching owner message. Standard output reports one result per tool. A wrong code or reported missing fixture fails the run. Resolve any provider-required consent through its normal UI. The test creates no fixtures, submits no votes and never resends the tool request; after an interrupted run, inspect the original DM before starting another. Comparison proves retrieval of the two private fixture values. If execution attribution or call counts are required, independently correlate the request time with the provider's tool activity for each connector. The report records `provider_audit: not_checked` because the MLAI timeline does not expose that audit.
