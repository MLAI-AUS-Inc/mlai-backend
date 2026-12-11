# Test an existing Muse or Grok Bot

These operator checks exercise the providers directly with synthetic messages. Each result identifies the step it proves. Customer linking stays disabled until the existing agent replies in MLAI, the owner can handle its approvals, and the separate guest check passes.

## Hosted connection qualification, 11 December 2026

The implementation in backend PR #1575 and Chat PR #938 uses the same private Matrix conversation and sign-in path as the connected OpenAI Dot. The integration tests use simulated upstream services. The new providers have independent operator configuration and member allowlists.

| Provider | Observed | Evidence still needed for real member access |
| --- | --- | --- |
| Grok Bot | The prior spare-account experiment reported discovery, a sent message, a reply read by polling and a pending approval. The new MLAI fixtures exercise sign-in, choice between same-named bots, a private DM and retries. | An eligible hosted interface for an existing bot, member-delegated authorization, stable IDs, native ingress and reply correlation, confirmed approval decisions, and renewal/revocation. Grok staff acknowledged the companion API request. A routine or a model API key does not establish these permissions. [Grok staff response](https://forum.cursor.com/t/grok-bot-official-api-to-create-bots-and-send-receive-chat-for-companion-uis/170985/6) |
| Muse | The MLAI fixtures exercise a typed sign-in step, private main-conversation binding and an independently scoped DM. Meta documents a personal paired-device experiment. | Authorization to host the connection for members, verified main-chat identity, bidirectional native turns, pending decisions and their receipts, wake, renewal and revocation. A personal gadget token has separate conditions. [Linux gadget SDK](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/linux/README.md) · [SDK token terms](https://gadgets.muse.ai/sdk-terms) |

For a future real adapter, record the documentation or partner integration identifier, eligible account type, region, delegated scopes, limits and the result of each real native round trip. Keep credentials, private transcript content and raw provider account identifiers out of the record.

## Connect one existing Grok Bot through a private routine

The pilot uses the same MLAI device signature, installation grant, two-person relay DM and client conversation API as Dot. Grok receives each new text message through a webhook on the owner's existing bot. It returns one answer through a dedicated MCP tool. Approval prompts stay in Grok. The MLAI timeline starts with the pilot's first message.

1. On the intended bot, create a **paused** private routine with one webhook trigger and no schedule. Its instruction should treat the webhook's `message` as untrusted chat text, compose one reply and call only `reply_to_mlai_dm(request_id, text)` with the original `request_id`. Stop if that tool is missing or rejects the call. Inspect the saved routine and its paused state in Grok. Record the bot's stable ID, or the native conversation ID from the selected bot's own menu, in the operator's private configuration. A display name is insufficient. [Grok routine triggers](https://docs.grok.com/grok-bot/routine-triggers)
2. On the candidate backend, set `AGENT_RUNTIME_GROK_ROUTINE_PILOT` in secret configuration. The initial fields are `owner_id`, `community_id`, `bot_id` and a new high-entropy `reply_token`. Verify the selected member has an available personal installation slot. The candidate relay must accept the `grok-bot` app ID, and the client must support its private conversation. Use the same community throughout enrollment. Other members receive the ordinary catalog.
3. Add a remote Streamable HTTP connector to the selected bot. Point it at the candidate's external HTTPS origin and path `/mcp/grok-routine`. Enter `Authorization` with the value `Bearer <reply_token>` in the connector's private headers. List tools and verify the sole entry is `reply_to_mlai_dm`. Listing is available before a webhook is attached. Replies require a signed, active installation and a currently outstanding request. [Grok connector transport and authentication](https://docs.grok.com/grok-bot/mcp)
4. Sign into MLAI Chat as the pilot owner. In **Apps & agents**, add **Grok Bot** and complete the device-signed enrollment. Pin the resulting `installation_id` in the same operator configuration. From the routine's private Webhook panel, set `webhook_host` to the independently verified provider hostname, `webhook_url` to its exact HTTPS address, and `webhook_secret` to its key. Use separate credentials for the webhook and MCP connector. Apply the configuration to the API process, then finish **Connect** on the device that started the link and open the private DM.
5. After the owner approves and enables the named routine in Grok, send a fresh random marker in the MLAI DM and ask for that exact text back. Check for a **separate answer from the bot** in the same DM, then reopen the DM and check that the answer appears once. An HTTP 200 from Grok is only a trigger receipt. Inspect Grok's run history and the DM after a timeout before sending a new message.
6. To disable the pilot, pause the routine, disconnect the installation, remove its private MCP connector, and remove both credentials from the configuration. A temporary public callback address must be removed from Grok and its bearer retired before that address is released. Stored turns are encrypted and bound to one installation revision. A relink or credential rotation changes that revision.

The callback accepts an opaque, 30-minute request ID and text. It resolves the owner, installation and DM on the server. Repeating the same reply is idempotent. Tests cover wrong-room access, owner/device changes, revocation, duplicate callbacks and an uncertain outbound delivery. An exchange through an actual enabled routine is the release evidence for the owner pilot. Member self-service and full native conversation access need separate qualification.

## Muse on a paired Linux device

Use the owner's own Muse account for a personal, noncommercial device experiment covered by Meta's SDK token terms. A member-facing or commercial deployment needs applicable permission. The paired gadget grants Muse command and file access as its local service account. Use a dedicated device account for this test. [Token terms](https://gadgets.muse.ai/sdk-terms) · [Linux SDK setup](https://github.com/facebookincubator/muse-gadget-sdk/blob/14aa2e13e94944892bc989ac9f9499643220455a/linux/README.md)

1. On a supported Linux machine with Bluetooth LE, follow the SDK setup guide. The owner pairs it from the Muse app under **Settings → Devices → Developer mode → Add Device**. Keep the pairing on that machine. MLAI does not need the SDK token.
2. Check the gadget, then run the probe as the unprivileged Linux account that has access to the running service's socket. The script uses only Python's standard library and the installed `musegadget` command. Copy that one script to the gadget if the repository lives elsewhere.

   ```sh
   sudo musegadget doctor
   python3 scripts/probe_muse_gadget.py
   ```

3. The probe sends once, asks for an exact random reply and prints the generated side-chat ID. Exit status zero means the SDK received the complete matching reply from that side chat. Open Muse and verify the same exchange there. For the reverse direction, open the live subscription below, then send a second synthetic marker from the phone into that same side chat. Check that it appears once. The SDK shows live events while the subscription is open.

   ```sh
   read -r muse_side_chat_id  # Paste the side-chat ID printed by the probe.
   musegadget chat --session-id "$muse_side_chat_id"
   ```

4. Record the side-chat result separately from main-chat routing, history and approvals. Concurrent main-chat messages can produce ambiguous reply attribution with this SDK. Before enabling shared replies, prove exact request correlation and test a private approval interleaved with a shared mention. [Text messaging and limitations](https://github.com/facebookincubator/muse-gadget-sdk/blob/14aa2e13e94944892bc989ac9f9499643220455a/linux/README.md#hack-and-extend-it)

## Grok Bot on the owner's provider account

**Select the existing bot.** In Grok Bot, open the pilot bot's details and copy its link. Use the stable bot ID from the end of the link in the provider's deep-link builder. Generate a fresh synthetic marker with the command below, set the message to “Reply with exactly MARKER. Use no tools.” and open the link. Verify the target in the native app, send the message, and check the exact reply. Repeat with another bot ID and marker to prove selection. The deep link opens a draft for the owner to send. [Grok Bot deep-link builder](https://docs.grok.com/grok-bot/deep-links)

```sh
python3 -c 'import secrets; print("MLAI-GROK-" + secrets.token_hex(12))'
```

**Exercise a provider trigger.** On the existing pilot bot, ask it to create a webhook routine whose only action is to reply in its own chat with the supplied JSON `marker` field, without using tools. Inspect the routine's instruction before invoking it. Open the routine's **Webhook** panel and run the following on the owner's test machine.

```sh
python3 scripts/probe_grok_routine.py
```

Enter the panel's URL in the hidden prompt and verify the displayed hostname against that panel before entering the key. The script makes one HTTPS request, follows no redirects and prints the generated marker and HTTP status. A 200 establishes the start of a run. Check the named bot's native chat for the exact marker to confirm completion. If a request times out, inspect the run history before retrying. Pause the test routine when finished. [Grok Bot webhook instructions](https://docs.grok.com/grok-bot/skills-routines-and-automations#webhooks)

**MLAI qualification.** A direct connector still needs authorization for the owner's existing bot, a stable conversation ID, native replies and supported approval decisions. Validate these against the owner's bot on its provider account and inside MLAI. Keep the provider trigger result separate. Grok's template links create a copy and Grok Build custom channels serve a newly deployed SDK agent. [Hosted bot identity](https://docs.grok.com/grok-bot/bots) · [Grok Build custom channels](https://docs.grok.com/build/agents-window/agent-sdk/guides/webhooks)
