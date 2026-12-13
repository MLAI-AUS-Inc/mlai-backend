# Community theme creator rewards

MLAI Chat pays the creator of a released theme. The [server registry](../community_chat/theme_registry.py)
starts empty. Sending an email, downloading a kit, previewing a design and adding
a registry entry earn nothing. A review and the first verified selection by
each other member are separate events.

| Event | Default credit to creator | When it applies |
| --- | ---: | --- |
| Acceptance | 12 Roo Points | Once per released theme after another verified MLAI administrator accepts it |
| Adoption | 1 Roo Point | Once per theme per other eligible member account, across all devices |

These are whole earned wallet credits. They do not increase Volunteer level or
record time. The defaults match the published newsletter contribution and the
first useful post in the [volunteer catalogue](../community_chat/volunteer/policy.py).
Each reviewed entry can set positive whole `acceptance_points` and
`adoption_points`. Rate changes apply to future credits. Keep published reward
copy in sync with any changes.

## Register and review

1. Confirm the creator's consent, rights, public Chat profile UUID and original
   submission with the member. Resolve ownership disputes before proceeding.
   Keep email addresses, attachment URLs, private correspondence and credentials
   out of the registry.
2. Check the release in the installed Chat picker. Record the immutable
   forty-character Chat commit and only the platforms on which the theme is
   actually selectable. Use a stable, lowercase ID matching
   `[a-z][a-z0-9]*(?:-[a-z0-9]+)*`, at most 48 characters. Reserve
   `relaxed`, `mlai` and `kindness` for the built-ins.
3. Through normal code review, add a `ShippedTheme` to `SHIPPED_THEMES`. Give
   it the exact configured [community ID](../community_chat/volunteer/access.py).
   The following is an illustration with synthetic identifiers. Keep the
   registry empty until there is a real release.

   ```python
   ShippedTheme(
       theme_id="paper-moon",
       creator_profile_id=UUID("00000000-0000-4000-8000-000000000001"),
       community="chat.example",
       chat_commit="f" * 40,
       platforms=frozenset({"web", "ios"}),
       acceptance_points=12,
       adoption_points=1,
   )
   ```

4. After rollout, an independent reviewer checks the release, identity and
   published award against that entry. Use a verified Chat account session
   with [MLAI Admin authority](../community_chat/admin_access.py). An active
   linked admin or committee account, or a superuser, qualifies. A Chat
   moderator appointment alone confers no points authority. The author may
   never approve their own theme.
5. With permission to credit the real wallet, submit the acceptance request
   below. Check the recorded event before announcing eligibility. An adoption
   attempted before acceptance is ineligible. There is no automatic backfill.

## API contract

Both routes require the existing Chat account session and a verified,
unrevoked installation bound to its user and public key. Both participants must
be active, email-verified and admitted to Chat. A pending deletion or account
ban prevents payment. The following paths are under `/api/v1/community-chat/`.
Requests use JSON. No API accepts a client-supplied creator, amount, selector,
operation key or release status.

| Request | JSON body | Successful response |
| --- | --- | --- |
| `POST admin/themes/paper-moon/accept/` | `{}` | `{"accepted":true,"awarded":true}` on first award. Retries return `awarded:false`. |
| `POST account/theme-adoptions/` | `{"theme_id":"paper-moon"}` | `{"recorded":true}` for eligible selections including retries. The creator's own selection returns `{"recorded":false}`. |

Report adoption only after an explicit selection has succeeded on a released
client. Never send for previews, automatic restore, defaults or theme toggling
on behalf of the member. Avoid queuing requests across account switches.
The server verifies the account, session platform, release and approval.
It relies on the client's selection report and cannot verify time spent using
the theme or that different accounts belong to different people.

A malformed request returns 400. Missing or invalid credentials return 401,
a failed authority or device check returns 403, an unavailable theme, creator
or platform returns 404, conflicting wallet history returns 409, and rate
limits return 429. The adoption budget is 12 requests per account per minute.
An unavailable reward endpoint must leave the member's local choice intact.

## Audit and recovery

- The [reward service](../community_chat/theme_rewards.py) locks participating
  accounts in ID order. It calls [PointsService.award](../roo/services.py) with
  a unique operation ID scoped to community, immutable theme ID, event and, for
  adoption, a digest of the selector's stable profile ID. Device, release
  version, rate and reviewer are excluded. The creator's wallet description
  and reference contain only the theme slug and event.
- Check the admin audit for one `CrmAuditEvent` with target type
  `chat_theme_acceptance`, target ID equal to the theme slug, and the expected
  community. Its actor, release commit, platforms, creator, original terms and
  ledger ID are committed with the acceptance credit. Failure rolls back both.
- Reconcile that ledger ID to the creator's `EARN` / `EVENT` receipt with
  `reference_type=CHAT_THEME_ACCEPTED`. For usage, count
  `CHAT_THEME_ADOPTED` rows and sum their actual deltas for the same creator,
  slug and community key prefix. The prefix is `theme:<SHA-256 of community>:<slug>:`.
  Filter to issuer `system:chat_themes`. Avoid publishing operation keys or
  trying to identify individual selectors.
- On a timeout repeat the same authenticated request. On 409 stop and check
  the original creator and receipts. A transfer is a separate reviewed
  operation. Never change the ID for an update, reuse it for a new theme or
  issue an extra manual credit to repair a retry.
- To stop future awards, remove the affected platform or the entire registry
  entry through review. Existing credits and audit history remain. A later
  release of the same design keeps its original ID and owner.

## Local validation

```sh
python scripts/test_without_database.py community_chat.tests.test_theme_rewards_unit
python scripts/test_without_database.py --check-models
python scripts/check_test_assignment.py
```

These checks exercise route handling, account gates and reward logic with
synthetic storage. They do not verify a real wallet transaction. Before
launch, on an approved disposable database, race two approvals and two
same-account adoptions, confirm a single credit of each kind, then check
another adopter, another platform, a revoked installation and audit rollback.
Follow the [migration approval rules](../AGENTS.md) before database-backed tests.
