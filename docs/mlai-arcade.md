# MLAI Arcade

The first [rewarded Pulse update](shared-update-benefits.md) per verified ABN
and organisation each Melbourne month earns its publisher one pull. A saved draft, a republished edit or a teammate viewing
the same update does not earn another pull. Each newly crossed level on the
member-facing Roo ladder earns another pull, including when one contribution
crosses several thresholds. Roo Point prizes count toward level. Crossing a
threshold grants a play that the member can choose to use later. A prize
never triggers an automatic spin.

## Account API

Use the MLAI Chat account session. All responses are private and uncached.

| Method | Path under `/api/v1/community-chat/` | Result |
| --- | --- | --- |
| GET | `arcade/rounds/` | Oldest 50 unacknowledged rounds belonging to this member |
| POST | `arcade/rounds/{id}/spin/` | Reveals the round, or returns the previously committed result |
| POST | `arcade/rounds/{id}/acknowledge/` | Dismisses a revealed round (204); an unspun round returns 409 |

For a Pulse receipt, request `?trigger=pulse&passes=1&updateId=42`.
The account-scoped filter runs before pagination. A linked Pulse round includes
numeric `updateId` when its stored draft matches its source key. Never infer a
match from ordering or an unlinked legacy round. A ready play stays available
until deliberately spun. Deferring a play requires no acknowledgement.
After acknowledgement the filtered response includes an empty `rounds` and
a `completed` object with `updateId` and optional bonus `points`. Prize codes
and other redemption data are excluded.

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
| `roo_points` | 29% | 1 Roo point, credited to the member's wallet. |
| `event_ticket` | 8% | One use of a stocked half-price ticket code for an MLAI event. The payload includes `eventName`, `eventUrl`, and `ticketCode`. |
| `codex_credits` | 1% | A $50 Codex credit code, emailed to the winner's verified account address. The API never returns a Codex code. |
| `mentorship` | 15% | One free [mentorship session](mentoring.md) priced below 100 Roo points. |
| `security_scan` | 1% | One free [Basic security scan](cybertest-two-phase.md) priced at 200 Roo points or less after discounts. |
| `coworking` | 20% | One free [coworking day](coworking-booking.md), subject to normal booking capacity. |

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

## Service passes

Clients that display the three new prizes send `passes=1` on the round list,
spin and level-up summary requests. The same parameter is accepted on level
claims. These rates apply to verified members using supported clients. Older
clients retain the 35% standard and 12% welcome miss rates. They skip saved pass results and receive
409 if they retry an already won pass from another device. Retrying never
draws again. Deploy the backend before advertising the prizes on clients.

The existing sponsor verification check applies to passes. Members who have
yet to verify use the original draw without service passes. An eligible pass
uses no code stock, email or wallet credit.
It is stored on the winning receipt in the spin transaction. The result exposes
`passAvailable` alongside the prize name. The private Profile summary includes
unused counts in `passes`, for example `{"mentorship": 1, "coworking": 2}`.
Zero counts are omitted. Acknowledging a win only dismisses the result.

The next eligible charge automatically uses the oldest unused pass for that
service. A zero price, a mentor charging 100 or more, a Basic scan above 200,
an upgrade or an already sponsored scan leaves it untouched. A pass covers
the full eligible charge, with no unused value paid out. Different services
cannot spend each other's passes. No expiry applies. The member keeps the
usual service access requirements and mentors receive their normal payout.

Quotes preview coverage. At booking or charge the service locks the member's
matching wins, verifies the price and records its own immutable session,
checkout or booking ID in the same transaction. A stale free quote fails
without a points debit. Refundable cancellations and qualifying failures
restore the original pass. A repeated cancellation cannot release a later
redemption. Only the owning service stores and processes its cancellation
terms. Passes need no new database tables.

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
earned Roo immediately. Existing credits that now qualify can increase
the displayed level without creating retrospective plays. A pending ceremony
still needs a claim. A correction caps display at the earned level and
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
ticket at 12%, 10 Roo at 7%, 5 Roo at 19%, and 1 Roo at 6% on supported clients.
The three service passes have the same rates as the standard draw.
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

Sponsor verification and welcome tracking are always on. For a bounded
collection window, enable `MLAI_ARCADE_WELCOME_SHADOW`. `manage.py arcade_report`
reports anonymous aggregates, shadow candidates and current stock. Shadow
counts do not project replenishment or provider acceptance. Compare them with
actual stock availability and the global 36-hour pace. Raise
`MLAI_ARCADE_WELCOME_PERCENT` only after publishing the rules, preparing the
verification queue and confirming sufficient coverage.
Set it to zero to roll back the early odds while preserving recorded usage.
