# Kindness participant credits

`GET /api/v1/hackathons/kindness/app/credits/` uses existing session authentication.
An actual `GenericHackathonTeam.members` relationship in the `kindness` event is
required on every request. Successful team creation and accepted joins establish
that relationship. Signed-out users, Luma-only registrants, users without teams,
pending/rejected/cancelled joins, members of other events, and staff without a
Kindness team cannot retrieve content. Leaving/disbanding removes access on the
next request. No additional password. Responses, including errors, are private,
no-store and noindex. An eligible user may retain content already delivered to them.

## Protected runtime content

A deployment operator must populate `KINDNESS_CREDITS_JSON` in the backend's
secret configuration. It is empty by default (503), read only after membership is
verified, and never written to a database by this change. Neither this PR nor its
tests contain real claim URLs, offer codes, private copy or video destinations.
Never put the value in Git, issue/PR text, CI output, frontend environment variables,
Docker build arguments, static bundles or public preview configuration.

The JSON contract (all text is rendered as plain text, never HTML):

- `title`, `intro`: strings.
- `before_arrival`: non-empty list of strings.
- `offers`: exactly three entries, ordered with `id` values `autohand`, `exa`, `prune`.
- Each offer has `title`, `description`, non-empty `steps`, `callouts`, and `help`.
- Each step has `text`, `links` (list of `{label, url}`), optional `code`, optional
  `example` (multiline source text). Links must be HTTPS without URL credentials.
- `footer`: non-empty list of strings.

Use the original approved `credits-page-brief.md` shared with the project owner
as the source, not the shortened visual mock. Copy **all** participant-facing
content into this protected payload: intro, before-arrival checklist, all three
offers, numbered instructions, provider-key setup and full Python example,
plain-text support emails, and prize wording. Keep claim links/codes on the
corresponding numbered step. Put the full AutoHand Sydney window, card requirement
and renewal/cancellation warning in `callouts`; retain the exact times and currency
from the source. The renderer does not calculate or silently alter vendor terms.

Unresolved terms must remain unresolved: AutoHand no-card alternative; Exa expiry,
redemption cap and card requirement; Prune per-team versus per-person entitlement,
automatic Billing versus code, and missing Discord invite. Do not invent answers,
claim an alternative is available, or create/redeem vendor accounts to test.

## Release ownership and runbook (not executed by this PR)

The **backend deployment operator / secrets custodian** owns provisioning,
validation, runtime recreation and rollback. The **event content approver** owns
comparison with John's original Markdown and unresolved vendor wording. The
**release tester** owns signed-in acceptance. These are required roles, not claims
that a named person has accepted responsibility. Assign them before release.

Both linked PRs remain draft; nothing here authorizes merge, deployment, secret
writes, resource release, account creation or redemption. Backend goes first,
then protected staging frontend, then separately approved production frontend.
Credits adds no migration. Main's separate deadline migration still requires its
own specific approval: do not apply it through these instructions. If the target
schema is not ready for main's deadline code, stop the release until that separate
work is approved/completed. Do not change the migration or event deadline here.

1. In an approved private operator environment, prepare a UTF-8 candidate JSON
   file outside the checkout/build context with owner-only permissions (0600).
   Obtain content through the authorized private source; do not paste it into
   shell arguments/history, PRs, logs or public previews. Keep all three known,
   unique IDs in the required order. Subsets intentionally fail closed; one bad
   offer makes the whole endpoint unavailable until the operator fixes it.
2. Validate before provisioning using the candidate code and dependencies:
   `python manage.py check_kindness_credits --file /secure/kindness-credits.json`.
   Exit 0 means valid; a nonzero exit lists field paths such as
   `content.offers[1].steps[0].links[0].url` and fixed schema diagnostics. It never
   prints values, filenames or raw serializer/parser errors. It does not connect
   to a database, run migrations, provision offers or check vendor entitlements.
   Correct the reported fields in the private file and repeat until valid.
3. Compare every participant instruction with John's source before provisioning:
   all three offers; before-arrival checklist; numbered steps; AutoHand card,
   renewal/cancellation and exact Sydney window; Exa US$50; complete Prune setup
   including the example; help emails and prizes. Preserve the open questions
   listed above explicitly. Schema validation does not verify these semantics.
4. For staging, use synthetic values only. For separately approved production,
   the secrets custodian sets the GitHub Actions secret `KINDNESS_CREDITS_ENCODED`:
   the validated JSON file as URL-safe base64 (`-` and `_`, padding optional), read
   from the file, never pasted into a command, e.g.
   `python3 -c "import base64,sys;print(base64.urlsafe_b64encode(open(sys.argv[1],'rb').read()).decode().rstrip('='),end='')" kindness-credits.json | gh secret set KINDNESS_CREDITS_ENCODED`.
   Each deploy installs it into the host `.env` (raw JSON isn't safe there: Compose
   interprets `$` and ` #`). A non-empty `KINDNESS_CREDITS_JSON` still takes priority.
   Retain an encrypted/access-controlled prior version for rollback. `.env` is
   runtime input through Compose `env_file`; never use a Docker build argument.
5. On the authorized target console with the candidate image available, validate
   the *parsed runtime setting* before replacing web:
   `docker compose run --rm --no-deps web python manage.py check_kindness_credits`.
   This overrides the service command, runs no migration and prints no payload.
   A candidate-file pass alone is insufficient because dotenv escaping can alter
   the runtime value. Do not use `docker compose config`, `printenv`, or commands
   that display the secret. Do not run a general deploy/migration script for this
   configuration-only step.
6. After release approval, recreate only web so the new environment is read:
   `docker compose up -d --no-deps --force-recreate web`.
   The checked-in web service sets `RUN_MIGRATIONS_ON_START: "0"`; keep it at 0
   and do not supply an override that enables migrations. A plain restart does
   not reload Compose env-file values. Confirm the running configuration with
   `docker compose exec -T web python manage.py check_kindness_credits`.
7. The release tester enters through `/kindness/app` using approved staging test
   accounts. Verify sign-in, team creation, pending join denied, accepted join
   allowed, leave/revocation denied again; also staff without a team and a member
   of another event denied. Check `/kindness/app/credits`, `.data`, and the direct
   `/api/v1/hackathons/kindness/app/credits/` API: denied cases disclose no offers;
   eligible responses show all content with private/no-store/noindex headers.
   Check mobile copy success/failure, exact content and help links without
   redeeming anything. Verify moved/closed Home and Submit deadlines using safe
   staging data only; separately check sealed/released brief and video behavior.
8. If validation or acceptance fails, keep the frontend release blocked. Restore
   the prior protected config (or remove only this key to fail closed), repeat
   runtime validation if restoring a valid payload, and recreate web as above.
   With an empty key the checker intentionally fails and eligible API calls must
   return 503 without content. Verify signed-out/no-team access is still denied.
   Roll back the app image only through the separately approved release process;
   no migration rollback or live resource change belongs to this runbook.

## Test scope

`python scripts/test_without_database.py generic_hackathons.tests_credits_unit`
checks authenticated/anonymous view decisions with mocked membership, exact
`hackathon=event, members=user` query arguments, rechecking after a mocked
revocation, resource filtering before serialization, and validator redaction.
It does **not** prove real ORM join/approval/staff records. The frontend browser
suite exercises create → pending → accepted → leave with a stateful synthetic API.
A real staging DB/session smoke remains required; no migration runner was used
for these checks. Existing main deadline tests and enforcement are preserved.

## Existing resource embargo

The resource list still removes unreleased rows for non-staff before serialization.
The website's resource redirect route re-fetches that list and rechecks `release_at`
for every click, so guessed/stale portal links fail closed. Existing organiser
release behavior is unchanged. No resource or storage migration is included.

**External-origin limitation:** application guards cannot revoke a raw storage or
unlisted-video URL a person already knows. Before release acceptance, the storage
owner must verify that staged source files are private and cannot be anonymously
read; externally hosted videos may rely on their host's access settings. This PR
does not change bucket ACLs, video visibility, live URLs or their release state.
If those origins are public, the application alone cannot promise a direct-origin
embargo. Keep this as an explicit release blocker until verified.
