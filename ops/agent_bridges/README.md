# Agent bridge host

One-click sign-in for a member's own AI agent works the way Beeper's does. A small bridge program runs on a private MLAI server. The member signs in to the provider once, in a private window inside MLAI Chat, and the bridge then talks to the provider for them around the clock. The member's computer is not involved after sign-in.

The Compose build needs Docker Compose 2.17 or later for its pinned additional build context. The local Dockerfile applies the versioned Matrix presentation extension and runs its contract tests before compiling. Deploy the complete `chatgpt-dots/` directory. Existing untyped requests can be reviewed in ChatGPT.

The image includes the bridge’s complete pinned source, licence notices, MLAI changes and build recipe at `/usr/share/licenses/chatgpt-dots/chatgpt-dots-source.tar.gz`. To make this distribution’s corresponding source available to people using the service, export that archive from the running container and serve it alongside your release information. The archive is built entirely from checked-in sources, before mounting member data.

```sh
docker compose cp chatgpt-dots:/usr/share/licenses/chatgpt-dots/chatgpt-dots-source.tar.gz ./chatgpt-dots-source.tar.gz
```

This folder is what an operator needs to run that host. The backend side is `agent_runtime/bridge_signin.py`.

**Status: not yet run against a real bridge.** The backend contract is covered by `agent_runtime/tests/test_bridge_signin.py` against a simulated bridge that answers the way the pinned commit does. The first real sign-in is the owner-only check at the end of this page.

## What runs where

| Part | Where | Reachable from |
| --- | --- | --- |
| Synapse, federation off, registration closed | Bridge host | Backend only, over the private network |
| `beeper/chatgpt-dots` at commit `da9c02a59766a916130a96b79bfe76dbc5b344d4`, built from its pinned source with the MLAI presentation extension | Bridge host, one container | Synapse, and the backend for its provisioning API |
| Link records (room, members, start time) | Backend, `AgentAuditEvent` rows. No new tables | n/a |
| Members' ChatGPT access and session tokens | Bridge database only | Nobody else |

The host has no public inbound ports. Outbound is limited to `chatgpt.com`, its media hosts and the private network.

## The bridge database is the sensitive part

Whoever can read `/srv/agent-bridges/chatgpt-dots` can act as each connected member in ChatGPT, across their whole account, not only the Dot. The upstream bridge does not encrypt the tokens itself.

- Keep that directory on an encrypted volume, owner `1337`, mode `0700`, with `config.yaml` at mode `0600`. The container refuses to start otherwise.
- Do not back it up. Losing it only means members press Connect again.
- Shell access only for named staff with their own SSH keys, and every login logged.
- Logging stays at `info`. Never turn on HTTP payload tracing or the debug provisioning endpoints.
- The backend never stores or logs provider tokens. It forwards them once, at sign-in, and Sentry already drops request bodies.

## Set up

1. **Homeserver.** Use the existing private Synapse or install one on this host. Federation off, registration closed.
2. **Backend account.** Copy `mlai-backend-registration.yaml`, replace both tokens with `openssl rand -hex 32` values, add it to Synapse's `app_service_config_files`, and restart Synapse. The backend uses it to create, and act as, one passwordless account per owner, named `@mlai-u<user id>:<server>`. Nothing else can sign in as those accounts.
3. **Data directory.**

   ```sh
   sudo install -d -o 1337 -g 1337 -m 0700 /srv/agent-bridges/chatgpt-dots
   ```

4. **Build.** From this folder on the host:

   ```sh
   cd ops/agent_bridges/chatgpt-dots
   docker compose build
   docker compose run --rm chatgpt-dots --version
   ```

5. **Configure.** Write the example config and the bridge's own registration the standard mautrix way (`-e` writes an example config, `-g` a registration; check `--help` if the flags differ):

   ```sh
   docker compose run --rm --entrypoint /usr/bin/chatgpt-dots chatgpt-dots -c /data/config.yaml -e
   ```

   Then set these, keeping the generated tokens:

   ```yaml
   homeserver:
       address: http://<synapse private address>:8008
       domain: <server name>
   appservice:
       hostname: 0.0.0.0
       port: 29349
   bridge:
       split_portals: true
       async_events: false
       portal_event_buffer: 0
       permissions:
           "<server name>": user          # local accounts only; there are no others
   backfill:
       enabled: false
       queue:
           enabled: false
   provisioning:
       shared_secret: <openssl rand -hex 32>
       debug_endpoints: false
   encryption:
       allow: false                       # the backend reads these rooms directly
   logging:
       min_level: info
   ```

   Generate the registration (`-g`), add it to Synapse's `app_service_config_files` and restart Synapse. Make sure `config.yaml` is owned by `1337` with mode `0600`.

6. **Expose provisioning privately.** Put the host's TLS proxy on the private interface in front of `127.0.0.1:29349`, with a certificate from the existing private CA. Only `/_matrix/provision/` needs to be reachable, and only from the backend.
7. **Start.** `docker compose up -d`, then `docker compose logs --tail 50`.
8. **Backend settings** in the droplet `.env`, then restart web and the agent scheduler:

   | Setting | Value |
   | --- | --- |
   | `AGENT_RUNTIME_DOT_MATRIX_ORIGIN` | Private HTTPS origin of Synapse (already used by the pilot) |
   | `AGENT_RUNTIME_DOT_MATRIX_CA_FILE` | Private CA file (already used by the pilot) |
   | `AGENT_RUNTIME_BRIDGE_PROVISION_URL` | Private HTTPS origin of the provisioning proxy |
   | `AGENT_RUNTIME_BRIDGE_PROVISION_SECRET` | The bridge's `provisioning.shared_secret` |
   | `AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN` | `as_token` from `mlai-backend-registration.yaml` |
   | `AGENT_RUNTIME_BRIDGE_MATRIX_SERVER` | The Synapse server name |
   | `AGENT_RUNTIME_BRIDGE_GHOST_PREFIX` | Only if the bridge's `username_template` is not `chatgpt-dots_{{.}}` |
   | `AGENT_RUNTIME_BRIDGES` | Only for a bridge added beside the first. JSON keyed by app id: `{"<app id>": {"provision_url", "provision_secret", "ghost_prefix"}}`. Each bridge has its own address and secret. Grok and Muse also require a provider-specific `users` array of string MLAI owner IDs, and `sign_in_origins` lists exact HTTPS origins for link-based login |
   | `AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS` | Comma-separated app ids whose sign-in is on. Defaults to `openai-dot`; a further provider stays off until it is named here and has a record in `agent_runtime/bridge_signin.py` |
   | `AGENT_RUNTIME_BRIDGE_SIGNIN_USERS` | Comma-separated Dot pilot owner IDs when member rollout is off. Empty means nobody |
   | `AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED` | Default false. Explicitly opens ChatGPT Dot sign-in to eligible signed-in community members. Requires a verified device and an active, owner-proven installation. Grok and Muse keep their own provider-specific pilot allowlists |
   | `AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED` | `true`, last, once everything above is in place |

   Hosted Dot enrollment needs `AGENT_RUNTIME_ENABLED=true`, `AGENT_RUNTIME_NATIVE_ENABLED=true` and `AGENT_RUNTIME_PERSONAL_CONTEXT_ENABLED=true` on the backend. Opening the owner's DM also requires `BUZZ_AGENT_NATIVE_ENABLED=true` and `BUZZ_AGENT_PERSONAL_CONTEXT_ENABLED=true` on the community relay, with its gateway identity and backend registry configured.

9. **Check from the backend host.** `sh ops/agent_bridges/smoke.sh` with the variables its header lists. It only reads. It prints the backend's homeserver identity and the login flows, which must include `cookies`.

## Owner-only first sign-in

With one owner in `AGENT_RUNTIME_BRIDGE_SIGNIN_USERS`:

1. In MLAI Chat desktop, open Apps & agents, press **Connect ChatGPT** on the Dot card, and sign in to ChatGPT in the window that opens.
2. The window closes and the Dot's DM opens. If the card stays on "Finishing" for more than a minute, read the bridge log. The usual causes are a Cloudflare challenge (below) or the Dot's room not being created yet.
3. Send a random marker in the DM. One reply arrives in the same DM, and the same exchange is visible in ChatGPT.
4. Run `python3 scripts/check_direct_agent_pilot.py openai-dot --community "$MLAI_QA_COMMUNITY" --installation "$MLAI_QA_INSTALLATION" --verify-tools`.
5. Quit the desktop app, shut the computer, send from the phone. The reply still arrives.
6. A second account tags the Dot in a shared channel and gets the fixed owner-only reply.
7. Repeat the sign-in on a phone.

### If ChatGPT challenges the server address

The bridge logs a Cloudflare block. ChatGPT is refusing a data-centre address. The bridge supports an outbound proxy (the `network` section of its config). Do not add members until the owner's connection has stayed up for a week.

## Opening Dot to eligible members

Before enabling `AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED`, use two independent
pilot accounts and two distinct ChatGPT Dots. Confirm each owner’s private DM,
send/retry receipts, a second verified device, cross-owner denials, and removal
of one account while the other stays connected. Check the privacy disclosure
and available capacity. Existing private pilot membership remains the default.

Enrollment requires a signed challenge from the verified device. Later hosted
requests check the active owner, verified device and current relay membership.
For device-bound MLAI Chat sessions, a supplied device header must match the
key on the session for both bearer and cookie authentication. Platform JWTs
authenticate the account and rely on those endpoint checks. A device header
alone does not prove possession of the signing key or protect a stolen platform token.

A member with a new Dot must select it in ChatGPT and send one message there
before connecting. The pinned connector requires a timestamped message to
establish its history boundary. On the private host, leave Matrix double
puppeting disabled so the bridge publishes both the owner’s provider ghost
and the agent ghost as room members.

The backend binds each Dot to the matching ChatGPT login. It verifies the SHA-256
identity used by pinned upstream `login.go` from the provider-side owner and
agent ghosts in that private Matrix room. An old one-click record without this
evidence requires a new connection and cannot serve private content. The initial
sign-in page and extraction script are pinned to the reviewed Dot release. When
updating upstream, compare the script body, expected page and credential field
IDs with `agent_runtime/bridge_signin.py` and repeat the two-owner test.

Turning the member switch off returns to the explicit Dot pilot allowlist.
Removing an owner from eligibility blocks the owner's bridge immediately. Keep
the private provisioning service and credentials available until its scheduler
has drained those sessions. An unavailable upstream logout leaves a cleanup
claim for retry; the old binding no longer serves the DM.

## Existing Grok Bot via an approved routine

Follow the [private Grok pilot runbook](../../docs/muse-grok-direct-pilots.md#connect-an-existing-grok-bot-on-the-hosted-backend) for a member with a webhook routine.
The web process and native worker need the same read-only registry. The worker
checks the member and community again before publishing the signed profile.
This path uses the private DM and signed enrollment without enabling a Matrix
adapter for Grok. Routine replies are limited to the outstanding message.

## Grok Bot and Muse adapter contract

Both adapters are disabled in the shipped configuration. The tested services are
private test doubles. Enabling a real provider requires a separately qualified
member-authorized messaging service for the existing bot or Muse conversation.

The community relay needs the same two relay switches as Dot and a build that
recognizes the selected provider's registry ID. Its `open_dm` permission for
Grok and Muse accepts an empty participant list to create just the owner/agent
pair. Their private enrollment does not require the backend Dot personal-mentions switch.

- A Grok adapter uses login flow `link` and a `display_and_wait` step. A Muse
  adapter uses flow `code` and may request declared fields through `user_input`.
  For external login links, set `sign_in_origins` on that provider's bridge
  record. Keep provisioning credentials and member session tokens on the private host.
- The stable **login ID** in the BridgeV2 completion response and `v3/whoami`
  is the SHA-256 digest of the UTF-8 external account ID, a single NUL separator,
  and the external owner's stable user ID. Include a joined owner-side ghost
  named `self:<account>:<owner>` and one agent ghost named `bot:<account>:<bot>`
  or `main:<account>:<muse>`, escaped according to the BridgeV2 namespace.
  Use the same identifiers after provider token rotation. Never derive them
  from profile names. Invite-only rooms reject extra members or invitees.
- A link step or status returns `state: choose_agent` and a `choices` array
  when a Grok account has multiple eligible bots. Each choice provides
  `name`, `description` (the provider's distinguishing bot ID) and `handle`.
  POST `{"handle": "..."}` to `installations/{id}/link/choose/` on the same
  verified device. On success the existing link response includes the MLAI DM.
  Repeating the chosen handle returns the same DM. A candidate is reverified
  against the authenticated login and room membership before use.
- Adding a sibling Grok bot reuses the healthy account with a
  `display_and_wait` / `nothing` step. Removing one installation frees its
  slot and stops its delivery. The last removal logs out the upstream session.
  Keep provisioning credentials available during a provider shutdown so the
  scheduler can drain abandoned selection attempts and revoked installations.
  Adapters must also expire abandoned provisional upstream login processes.

## Day to day

- **A member's session ended.** The scheduler checks each connection every five minutes. The card shows "Reconnect needed", the DM shows that it is disconnected and refuses new messages with a clear reason, and Reconnect runs sign-in again with the same DM.
- **A member disconnects.** Disconnect on the card logs the bridge out, which deletes their tokens. Bridge logout does not end the session at ChatGPT, so the card tells them to sign it out in ChatGPT's settings.
- **A Dot is removed, revoked, or its owner leaves the allowlist.** The backend logs the bridge out at once if it can, and the scheduler retries within five minutes if it could not.
- **Stop everything.** Set `AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=false` and restart the backend. Nothing is served or accepted after that. To also delete every stored session: `docker compose down`, then delete the bridge database in `/srv/agent-bridges/chatgpt-dots`.
- **Suspected compromise of the host.** Stop the container, delete the database, tell every connected member to sign out all ChatGPT sessions, and assess notification duties under the Privacy Act's data breach scheme.
- **Update the bridge.** Read the upstream diff from the pinned commit, paying attention to anything that widens what it fetches. Change the commit in `chatgpt-dots/docker-compose.yml` and in the table above in one pull request, rebuild, and repeat the owner-only checks.

## Licence

The bridge is GNU AGPL v3.0, copyright Beeper. MLAI runs it unmodified as a separate program and talks to it over its API. Its image keeps the licence files in `/usr/share/licenses/chatgpt-dots/`. It is unofficial and not affiliated with OpenAI, and a change on ChatGPT's side can interrupt it.
