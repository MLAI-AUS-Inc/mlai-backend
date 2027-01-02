# Research and drafting

## Access and rollout

These additions to the [My Startup API](my-startup-api.md) require a Chat
account and exactly one `?company_id=<uuid>`. They have no public, tool or
legacy API aliases. `MY_STARTUP_ARTICLE_BRIEFS_ENABLED` defaults to false and
gates the workspace and editing routes. `MY_STARTUP_ARTICLE_ONLY_READER_ENABLED` defaults to
false and separately gates the temporary reader. Neither flag starts work.
`MY_STARTUP_REVIEWED_ORDERS_ENABLED` defaults to false and gates quotes,
new orders and replacements. Receipt recovery and stopping an admitted
order remain available after a write pause, subject to current access.
With the master gate enabled, `MY_STARTUP_REVIEWED_OPERATIONS` limits starts
to a comma-separated subset of `research,article,switch` (the default).
Use `research` for a research-only trial or `research,article` to pause
new topic changes. Switching also requires `article`. An empty list pauses
all new starts. Keep receipt readers, in-flight processing, reconciliation and
returns running throughout a pause.

Enable starts only after updating both worker intake and every task consumer.
Reviewed jobs carry `request_source=roo_slackbot_reviewed_v1`. Old HTTP
intakes reject that source. Older queue consumers can still lose instructions.
Drain reviewed jobs on compatible consumers before rolling those back.

The React entry also requires `VITE_MLAI_REVIEWED_ARTICLES=true` at build time.
The iPhone client has its own release gate.
Migration `content_factory.0056_private_article_brief` adds a single table.
Keep new orders off until worker interoperability, production database locking and release checks pass.

Use the new definitions in `contracts/founder-article-v2.schema.json`.
The existing bootstrap and article response stay unchanged. All paths below
are relative to `/api/v1/my-startup/`. Send JSON bodies with `version: 1`.
Do not include an owner, organisation, payment, consent or startup in a body.

| Request | Input and result |
| --- | --- |
| GET `article-briefs/` | Returns the current author’s active briefs, newest first. |
| POST `article-briefs/` | Send `changes` and an `Idempotency-Key` matching `[A-Za-z0-9_-]{1,128}`. Returns 201, or 200 with the latest revision on an identical retry. Reusing the key with a different body returns 409. |
| GET `article-briefs/<uuid>/` | Restores a saved brief for the same account and startup. |
| PATCH `article-briefs/<uuid>/` | Send `expectedRevision` and sparse `changes`. The response contains the acknowledged revision. A no-op preserves it. |
| DELETE `article-briefs/<uuid>/` | Send `expectedRevision`. Discard erases text and the body digest. A tombstone prevents a delayed save or creation retry restoring the brief (410). Existing orders remain intact. |
| GET `article-research/<run_id>/` | Reads a single accessible discovery run, including older runs, with no refresh, charge, feedback or schedule change. Retired runs expose no options. |
| GET `article-research/<run_id>/search/` | The page of one search, by its run: state, heading, sentence, and its lines or ideas. |
| GET `article-requests/<key>/search/` | The same page by the founder’s own order, from the moment it is accepted. |
| GET `article-ideas/` | The ideas of all searches that can still be picked, each only once, newest search first. |

## The words of a search

`content_factory/idea_search.py` holds every heading, sentence, line and button
label of a search for ideas. The web, the Mac, the phone and the messages show
them as they come, and choose only layout and icons by `state`. Change a word
there and nowhere else.

A client that understands these fields sends
`Accept: application/vnd.mlai.article-ideas+json`. The workspace then also has
`searches` (searches under way, or the newest finished one that still waits)
and `ideaOffer` (the price for each number of ideas, and what is missing).
Older clients check the workspace strictly and don’t get them.

A line is ticked only when its work is done, and a number stands on it only
when the search reported it. The worker reports in `result.idea_search`, while
it runs and again with its result:

```json
{"version": 1, "stage": "articles|searches|used|ideas", "articles": 74, "found": 196, "used": 79,
 "phrases": [{"text": "herbs for shade", "searches": 480, "fate": "found|out|best"}],
 "covered": [{"query": "shade loving herbs", "searches": 480}]}
```

Leave out what isn’t known. When a run fails, the worker reports that first and
its reason a moment later. The search counts as running until the reason is
there, for 30 seconds at most, so nobody sees the wrong ending.

`POST /api/seo/topics/used-up/` answers which topics of a search are used up, by
the same rule that the page applies to its results. An earlier skip doesn’t block
a topic in a search that a founder started.

## Privacy and editing

Every brief is scoped to owner, organisation and startup. Access is checked
again on every operation. Shared members can access their own briefs. Legacy
article invitations do not confer discovery access, even by selecting a search
through a brief. Active briefs persist until discarded or their parent records
are deleted. This version allows up to 100 active briefs per author per startup
and 32,768 UTF-8 bytes of JSON content per brief.

On a 409 `brief_changed`, preserve the unsaved copy. The response contains
revision numbers and the names of differing fields. Read the current brief
again to compare, then offer a separate copy with a fresh key. Never log
brief bodies, put them in a URL, pass them into a support code or include them
in a team notification. Drop local state when the account or startup changes.
Only acknowledged saves may be described as synced. The original brief contract
keeps `activeOperations` empty. Join the workspace receipts to the exact
brief ID and revision instead of using a title.

Selecting a result sends only its run ID, candidate ID and result revision.
The server resolves its title and original query. Editing the title keeps
the query. Clearing a title is allowed while editing. At review the title
must have 3–160 characters and a reader description 3–280 after normalising
whitespace. `privateNotes` never enter a reviewed order. `writerNotes` do.

## Preparing an article

The future admission transaction must recheck permissions, catalogue, author,
voice, site, profile, payer and offer before dispatch. Resolve the exact
revision with `ArticleBriefService.resolve_review` and map the accepted fields
using `reviewed_article.writer_fields`. Do not map a saved brief or a raw
request directly. A temporary reader requires full startup access, the
dedicated flag and a fresh worker admission. It cannot use an offer, create
a customer profile or publish anything. An approved reader still uses the
[editorial contract](content-factory-editorial-contract.md). A different
description for the same approved reference becomes an article-only choice
subject to those rules. Present that change before ordering.

## Measuring delivery

`reviewed_discovery_inputs` binds general, custom and saved-theme searches to
their accepted inputs. Preserve explicit empty lists and competitor exclusions.
General discovery needs at least one usable seed or competitor. Check that
before quoting or charging. Custom and saved-theme searches have their own
seed. Reviewed searches currently support English in AU, CA, GB, IE, IN, NZ,
SG and US. New-theme exploration remains a separate operation.

Only a new, explicitly admitted manual search may set `settlement_policy` to
`manual_topic_v1`. The delivery handler must call `freeze_delivery` after
binding the worker run ID and before exposing results. This stores a backend
receipt in `research_delivery_v1` for confirmed deliveries. Worker callbacks
cannot author or replace that receipt. Replays use the same classification.
Current availability can change after delivery, including dismissal or use in
an article. Historical runs are never retroactively settled.

A qualifying result is new, selectable at delivery, in scope and backed by
provider evidence for the phrase and market. A reported zero counts. Missing
evidence, a generated fallback, a duplicate or a carryover cannot count.
Only completed months contribute a history range. An estimate can have
no month range. Missing or inconsistent delivery stays unresolved.

| Frozen result | Decision returned by `settlement_action` |
| --- | --- |
| One or more qualifying results, even a partial batch | Keep the quoted price or consume the free attempt. |
| Zero qualifying results on a paid manual search | Return `refund_pending` for the full charge. |
| Zero on a free attempt | Give the free search back. It stays free until one finds something new, up to three tries per account in 30 days. |
| Unresolved delivery or invalid receipt | Wait for authoritative evidence. |

The classifier makes no ledger or grant changes. The settlement handler
uses the original payer, charge or free grant to reconcile each action once. A pending return is never proof of a posted refund.
One-off activity follows the [reminder policy](daily-research.md).

## Reviewed requests

Use the same explicit company, JSON version and account scope as the brief.
Commands carry the same opaque value in `clientRequestId` and the
`Idempotency-Key` header. Use different keys for new actions and reuse the
exact submitted key and body after an ambiguous reply.

| Request | Behaviour |
| --- | --- |
| GET `article-workspace/` | Returns private briefs, the first library page, recent and open receipts, available readers and approved defaults. The guided suggestion keeps its original candidate ID and result revision where applicable. Opening this view does not save or order it. |
| POST `article-library/` | Supply `query` and a one-based `page`. Saved drafts, historical articles and permitted research are joined before pagination. A partial response means a source could not be read. |
| POST `article-briefs/<uuid>/quote/` | Supply `expectedRevision`, `product` and `scope`. Article scope is null. Research requires a market, source and count. Quotes expire after ten minutes. A balance belonging to another payer stays hidden. |
| The same, for a covered topic | 409 `topic_covered` names the `article` that covers it, and `atWork` says whether it is being written now. `writeAnyway: true` in the quote and in its order is the founder’s own choice to write it all the same. It doesn’t apply while that article is being written. |
| POST `article-briefs/<uuid>/order/` | Add the quote ID and command key. Access is checked before a replay returns the original order. A new order rechecks billing, site eligibility and the accepted inputs, then reserves a debit or grant and a durable dispatch in one transaction. |
| GET `article-requests/<key>/` | Recover the original receipt after a lost answer. Only an accessible saved article ID and revision enable opening a draft. |
| POST `article-requests/<key>/control/` | Use a fresh command key and either `stop` with null replacement or `switch` with the confirmed replacement title. Check the latest receipt first. A successful stop must be confirmed before a replacement can dispatch. |
| POST `article-research/<run_id>/feedback/` | Send `candidateId`, `resultRevision` and `dismiss`. A user can undo their own dismissal for the same search. |

The existing dispatch sweep retries unresolved deliveries, settlement and
replacement controls. A timeout alone does not justify a refund or a second
worker run. While an acknowledgement is missing, poll the original receipt.
A separate server decision is required to confirm a return of points.
A new review after an edit or a return from checkout does not imply an order.

The reviewed article request is for a saved, editable draft. Opening it passes
the server's article ID to the existing editor. Publication and paid picture
changes remain separate operations.
