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

## Release sequence and verification

1. Review the separate backend and website draft PRs. This work does not authorize
   merge, deployment, live configuration changes or an event resource release.
2. After separate approval, deploy backend first. No migration is added or needed.
   Without protected configuration it stays unavailable even to eligible users.
3. Configure a staging backend with synthetic offer data. Deploy the website to
   protected staging and verify signed-out, no-team, pending, approved, creator,
   staff-without-team, wrong-event and revoked-member access through document,
   React Router data, and direct API requests. Check no-store, noindex and copy UI.
4. Separately provision the reviewed real payload in the protected production
   runtime only when authorized. Verify every source instruction and unresolved
   term with an eligible account. Do not copy staged briefs or modify row 5.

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
