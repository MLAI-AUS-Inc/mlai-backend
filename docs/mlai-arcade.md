# MLAI Arcade

Publishing a Pulse update for the first time earns its publisher a pull, regardless
of the update's audience. A saved draft, a republished edit or a teammate viewing
the same update does not earn another pull. Each newly crossed level on the
member-facing Roo ladder earns another pull, including when one contribution
crosses several thresholds. Wallet prizes do not count toward this ladder.

## Account API

Use the MLAI Chat account session. All responses are private and uncached.

| Method | Path under `/api/v1/community-chat/` | Result |
| --- | --- | --- |
| GET | `arcade/rounds/` | Oldest 50 unacknowledged rounds belonging to this member |
| POST | `arcade/rounds/{id}/spin/` | Reveals the round, or returns the previously committed result |
| POST | `arcade/rounds/{id}/acknowledge/` | Dismisses a revealed round (204); an unspun round returns 409 |

The list is wrapped in `{"rounds": [...]}`. Each round has `id`, `trigger`
(`pulse` or `level`), optional `level` and nullable `prize`. A spin returns the
round object directly. Clients submit no draw or reward parameters. They can
display the same result after an interruption and acknowledge it after the member
finishes. A subsequent list call returns the next page when earlier rounds are
acknowledged. Cross-account UUIDs return 404.

| Draw | Initial chance | What the member receives |
| --- | --- | --- |
| `roo_points` | 7% | 10 Roo points, credited to the member's wallet. |
| `roo_points` | 19% | 5 Roo points, credited to the member's wallet. |
| `roo_points` | 30% | 1 Roo point, credited to the member's wallet. |
| `event_ticket` | 8% | One use of a stocked half-price ticket code for an MLAI event. The payload includes `eventName`, `eventUrl`, and `ticketCode`. |
| `codex_credits` | 1% | A $50 Codex credit code, emailed to the winner's verified account address. The API never returns a Codex code. |
| `none` | 35% | No prize. |

The points payload includes the awarded amount in `points`. An unavailable
ticket or Codex draw pays 5 Roo points. Codex eligibility also
requires an eligible recipient, configured sender, available stock and at least
36 hours since the previous Codex award. At capacity the first and twentieth
awards fall at least 28½ days apart. Lower activity stretches the stock further.
The locked stock reservation and persisted outcome commit together. Duplicate
pulls across devices return that same award.

Staff import stock and monitor delivery in MLAI Admin CRM. See
[CRM prize stock and email operations](crm.md#mlai-arcade-prize-stock-and-email).
The durable round is a scoped Volunteer source receipt and the points
award uses the existing Roo ledger. The feature requires no database migration.

## Profile celebrations and saved plays

Chat clients show the confirmed contribution level and an unseen celebration
indicator in the account header. The signed-in member's contribution Profile
shows the number of available plays and the number of saved results separately.
It offers the next play and the next result, oldest first in each group.
The queue includes previously earned level and Pulse plays.

| Method | Path under `/api/v1/community-chat/` | Result |
| --- | --- | --- |
| GET | `arcade/level-up/` | Private summary with `relayUrl`, nullable `level` and `celebration`, exact `available` and `unreadResults` counts, and nullable `nextPlay` and `nextResult` receipts |
| POST | `arcade/level-up/acknowledge/` | Legacy dismissal records the owned celebration receipts in `{"round_ids": ["…"]}` as seen (204) |
| POST | `arcade/level-up/claim/` | Confirms the contiguous owned crossing IDs in `{"round_ids": ["…"]}` and returns the updated private summary. A retry returns the same confirmed standing. A stale selection returns 409. |
| GET | `arcade/rounds/?trigger=pulse` | Pulse-only automatic delivery, filtered before the 50-round limit |

Current clients display `displayLevel` and open `pendingCelebration`. The
remaining plays shown in Profile use `playable` and `nextEligiblePlay`, which
skip level rounds awaiting their ceremony. `earnedLevel` reflects qualifying
contributions immediately. A correction caps display at the earned level and
a re-crossing restores already confirmed levels.

The legacy celebration groups unseen crossings at or below the member's current
verified level. It includes the exact receipt IDs, first and last levels,
rank, whether the rank changed, eligible wardrobe items and their prices,
optional recognition copy, and an available play linked to the celebration.
The member can view it and save their play for later. Closing the celebration
never acknowledges an Arcade prize. The prize acknowledgment endpoint still
requires a completed spin. Earlier rounds stay available in Profile without
creating retrospective celebration prompts. The default unfiltered round list
continues to support clients released before Profile gained this flow.

## Welcome draw rollout

An eligible first or second lifetime play draws Codex at 20%, a half-price
ticket at 12%, 10 Roo at 7%, 5 Roo at 19%, 1 Roo at 30%, or a miss at 12%.
The standard draw remains the table above. A verified startup has two shared
welcome draws across its affiliated founders. The global 36-hour Codex pace
applies to both tables. A stock or verification fallback pays 5 Roo.

Ready rounds can include a private `policy` object with the active rules and
eligibility estimate. The account holder can POST to
`arcade/rounds/{id}/verification/` to request review and save the play while
it is pending. The original round always remains the idempotency key.

Use `manage.py arcade_review list --actor-id ID` to find pending requests.
An independent MLAI administrator can `approve`, `reject` or `revoke` with
the request `--id` and a private `--evidence` case reference. For a startup,
`--business abn:NUMBER` requires current registry and site evidence as well
as independently established affiliation. A pre-registration business uses
a reusable `review:KEY` only after independent staff corroboration. Community
approval requires a uniquely attributable organiser check-in or a known
member's staff-confirmed contribution. Use the same evidence reference when
it is presented by a different account. Avoid putting names, addresses,
document links or codes in the evidence reference.

For the initial deploy enable `MLAI_ARCADE_WELCOME_TRACKING_ENABLED` and, for a
bounded collection window, `MLAI_ARCADE_WELCOME_SHADOW`. Leave stock
verification off and `MLAI_ARCADE_WELCOME_PERCENT=0`. `manage.py arcade_report`
reports anonymous aggregates, shadow candidates and current stock. Shadow
counts do not project replenishment or provider acceptance. Compare them with
actual stock availability and the global 36-hour pace before enabling sponsor
verification across the pool. Set the welcome percentage only after publishing
the rules, preparing the verification queue and confirming sufficient coverage.
Set it to zero to roll back the early odds while preserving recorded usage.
