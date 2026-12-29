# Customers, offers and briefs: the editorial contract with Content Factory

The apps talk to the server (`/api/v1/vibe-marketing/…`, for Chat accounts below
`/api/v1/my-startup/`). The server owns who may do what, the points, the saved
customers and offers, and what an article is asked for. Content Factory owns the
research, the choice of the model and the writing. How a finished article is edited
and published is in [A founder's article](founder-articles.md) and
[A founder's website](website-adapter.md).

## Reviewed articles

The [private working brief](research-and-drafting.md) can be saved without
changing the catalogue, requesting a draft or giving permission to publish.
The existing approved-audience contract below still applies to existing clients.
For a reviewed article the backend resolves the exact saved revision and maps
approved audience and offer references through the same catalogue. A separately
enabled article-only reader requires fresh permission and carries no offer.
The writer receives the reviewed instructions separately from company facts.
Never send scratch notes or the saved brief object to the writer.

## What the writer reads about a startup

`GET /api/content-factory/org/config/?domain=…`, with the service key, read afresh for
every run. Nothing can be written through it.

- `audience_options`: the customers, each with its status, version and approval.
- `cta_options`: the offers, with the customers and countries they are for, their
  destination and what they may promise.
- `editorial_catalog_version`: the catalogue's revision, 0 at first.
- `startup`: `name`, `description`, `problem_solved` and `target_audience`, as the
  founder typed them on their startup's profile. It is `{}` without a description, and
  `name` is empty while it is only the website's address. `company_context` is an
  overview that we make later and is empty for a new founder, so a writer that reads
  only that one knows nothing of the startup. An article may say what the startup
  offers with these words, and nobody else's.
- `editorial_feedback_hints`: what the founder wants in every article. These are the rules
  that they read as "Learned editorial rules" in the app and can take back there, the
  newest twelve, each with `rule`, `component_type` and `component_label`
  (`founder_articles/learned.py`). Rules that were not accepted, were taken back or held
  for one article only are left out.
- `country`: two upper-case letters, one of `AU`, `CA`, `GB`, `IE`, `IN`, `NZ`, `SG` and
  `US`. It is where the startup says it is, else the country in the ending of its
  website's address, else `AU` (`content_factory.editorial_first_audience.market`, the
  rule that an article's brief starts from). The writer counts the searches there and
  reads the results that people get there. An order for a research of a startup's
  profile carries it too, taken from the draft.

The rest of the answer is what the older website setup saved. The writer stops asking
for it with its own next release, and then it goes.

## The catalogue

Customers and offers live in `OrganizationContentConfig.pillar_strategy`, under
`editorial_catalog`. The shape of an entry is in
[editorial_contract.py](../content_factory/editorial_contract.py), the rules for changing
it in [editorial_catalog.py](../content_factory/editorial_catalog.py).

- Every change names the revision it was made on
  (`expected_editorial_catalog_version`). An older one is refused with 409, and an app
  loads the catalogue again before it tries once more.
- A changed entry gets a higher version. Entries are retired, never deleted, so an
  identifier and its version always mean the same words.
- An entry is only usable with a receipt that the server made for exactly these words:
  who saved it and when. An entry that says it is approved without such a receipt reads
  as a draft. Reading never repairs or approves anything.
- When a customer changes or is retired, its approved offers come in the same change, as
  drafts with a higher version. An offer is never approved for a customer in words that it
  wasn't approved with.
- Entries with `catalog_schema_version: 2` also have a name, a description and the
  reader's problems and goals. Older entries keep their exact form, because their
  receipts were made for it.

### Saving

`GET` and `PUT /api/v1/vibe-marketing/editorial-catalog/` need a signed-in member of the
startup and an explicit `company_id`; the service key can't save anything. The person's
place in the startup is checked again under the same lock as the write.

An app sends the lists it changed and names what it wants to be usable in
`activate_entries`, as `{kind, id, version}`. All of it is saved in one step, or none.
Saving a customer approves its unchanged offers again too, and nothing else. Without
`activate_entries` the entries are saved as drafts, which older apps approve with
`POST …/editorial-catalog/approve/` and the exact `review_entries` of the last answer.
A press with an `Idempotency-Key` has one effect, however often it is sent
([One press, one effect](articles-dispatch-admission.md)).

Beside what is saved, the answer carries some things that an app only shows and never
sends back:

- `audience_names`: a whole name for each customer whose saved name breaks off. Until
  25 December 2026 a name was the first six words of what was said about the customer
  ("First-time founders in Australia who are"). Who edits such a customer finds the
  whole name in the form.
- `offer_page_checks`: see below.
- `country`: what "Where are your readers?" starts with.
- `open_runs`, after a save: articles that are being written with the earlier words.
- `research_suggestions`, with `?include_suggestions=1`: customers and offers that the
  research of the startup's profile proposed. They count for nothing until the founder
  saves one. Where it came from is then kept in `editorial_suggestion_reviews`.

`GET …/editorial-catalog/articles/` lists the written articles, 25 a page, by words, by
customer (`__unknown__` for none recorded) and by offer (`__none__` for articles without
one).

### Offer page checks

The writer can't change an approved offer, so the server looks early whether the page
behind an offer says what the offer says. It is advice and never blocks a save.

Saving an offer (at most five a save, 30 an hour for a startup) notes a `pending` check
in `pillar_strategy.offer_page_checks`, bound to the offer's words. After the save a
thread reads the page through the guarded public reader; every hop must stay on the
startup's own website. The page's text, which is treated as untrusted, and the offer's
sentences go to `OFFER_PAGE_CHECK_MODEL`, with a strict shape for the answer and without
storage at the provider. What it finds may quote only the founder's own sentences, and
is kept only while the offer still says the same.

```json
{"status": "checked", "reason": null, "page_url": "https://example.com/studio",
 "requested_at": "…", "checked_at": "…",
 "findings": [{"sentence": "Browse testimonials and case studies from MLAI Studio.",
               "message": "Your offer mentions testimonials; the linked page shows none."}]}
```

`status` is `pending`, `checked` (no findings: the page supports the offer), `skipped`
(`external_destination`, `check_limit`) or `unavailable` (`page_unavailable`,
`page_unreadable` with fewer than 200 visible characters, `check_failed`, or
`check_expired` after 15 minutes). The writer never sees these records.

`OFFER_PAGE_CHECK_ENABLED` (on by default) and `OPENAI_API_KEY` must both be set. For
offers from before, an operator can run
`python manage.py check_offer_pages --domain <domain> [--offer <id>]`.

## From one sentence to a brief

A brief says who an article is for, what the reader wants to do, what the article adds,
where its readers are, and which offer it ends with, or that it ends with none. An
article is written for one customer of the catalogue, in a version that is approved.

- **Pressing "Write" approves the customer.** The founder's one sentence comes with the
  press (`firstAudience.description`) and is saved as a customer, together with the
  start (`content_first_article.with_described_customer`).
- **The first article's card** (`GET …/first-article/?profile_intake=1`) names what is
  still missing in `profileIntake.missingFields`. The answers go to
  `POST …/first-article/profile-intake/` as `oneLiner`, `targetAudience` and
  `readerTask`. Saving them twice changes nothing, and an answer that contradicts a
  saved one asks for the card to be loaded again. Saving writes no article.
- **A start without a brief** gets one from what is approved, or one question for the
  founder, never a code
  ([editorial_default_brief.py](../content_factory/editorial_default_brief.py)). Nothing
  is ever approved on that way.
- **A page that is older than the customer:** a customer who was changed since is taken
  as they are now (`content_first_article.with_current_plan`), unless the plan names an
  offer that changed or went away. Then the founder is asked.
- **A suggestion** comes from `POST …/editorial-catalog/suggest-brief/`: `topic`,
  `country`, the catalogue's revision and, if wanted, `audience_id`; at most twelve an
  hour. It approves nothing and starts nothing.

The brief is checked against the catalogue before the points are taken, before the
request goes out, and when a start that waited is sent. A brief that isn't good any more
stops the start before it reaches the writer. Once a request may have arrived, only its
key decides what became of it, never a new check of the brief.

## What the writer's reports may change

The writer reports to `PUT /api/content-factory/runs/<run_id>/` and to the callback door.
Its reports say how far a run is. They can't change what was asked for: the brief, the
startup, the key of the request and what belongs to the points stay as the server saved
them, and a report that leaves one of them out doesn't clear it
([editorial_run_state.py](../content_factory/editorial_run_state.py)). A report that
contradicts them gets 409 `editorial_run_conflict` and changes nothing. A failure of an
article whose offer was withdrawn meanwhile is still recorded: what was allowed then is
not looked at again.

A report about an article that nobody asked for here is refused
(`dispatch_binding.require_our_article`).

`article_admission_attention` says that a start which waits at the writer meets a
question about its brief. It is kept in `result.article_admission_notice` and changes
nothing else. Before the run is known here it gets 409, so the writer sends it again
later.

Reports carry `generation` and `state_version`. Within one generation the higher version
wins, a new generation replaces the older one, and a run that has once used versions
takes no report without one.

## What a written article keeps

`WrittenArticle` remembers for whom it was written, from the run that wrote it and never
from today's customers ([article_editorial.py](../content_factory/article_editorial.py)).
The first record counts. `python manage.py backfill_article_editorial
--organization-id <id>` shows what could be recovered for older articles from their own
runs, and saves it with `--apply`. It never guesses from the customers of today.

## A draft of the startup's profile

`POST /api/v1/vibe-marketing/autofill/` researches a startup from its website. Nothing
that it finds is saved: the founder gets it back to read and change, and it counts when
they save it.

- `draftMode: true` is the quick way for the details form. It needs the name, the website
  and the location; what else the form holds goes along as context, also when it was
  emptied, and isn't saved.
- `draftOnly: true` doesn't even save the name and the website. A new startup gets a
  workspace that nobody sees until its profile is saved.
- `researchDepth: "first_profile"` is the first look at a startup that was just added
  with one field ([startup_first_profile.py](../content_factory/startup_first_profile.py)).

The answer names the run and the startup it is for (`companyId`, `researchCompanyId`).
A research that is under way is given back instead of a second one. Only a `draftOnly`
request with other words waits for it to end (409 `startup_research_in_progress`).

## The size of the answers

The Articles page's answer is `view=summary` unless an app asks for `view=full`. Its runs
in `latestRuns` are short. Who needs a run's whole result asks for that run. Neither
asks GitHub or the writer anything, and the answer is kept for up to five minutes; the
key it is kept under changes with everything that it shows
(`_bootstrap_state_fingerprint` in `content_factory/vibe_marketing_views.py`). What a
founder waits for, such as the journey, is worked out every time. No answer about a run
carries the text of an article: that is on the article's own page.

## Tests

These run without a database (`python scripts/test_without_database.py <names>`):
`content_factory.tests_editorial_catalog_unit`,
`content_factory.tests_editorial_catalog_api_unit`,
`content_factory.tests_editorial_default_brief_unit`,
`content_factory.tests_editorial_dispatch_unit`,
`content_factory.tests_editorial_snapshot_unit`,
`content_factory.tests_offer_page_checks_unit` and
`content_factory.tests_startup_profile_draft_unit`. Locks, rights and refunds are proven
with a database, on GitHub: `content_factory.tests_content_first_article`,
`content_factory.tests_editorial_first_audience`, `content_factory.tests_catalog_commands`
and `content_factory.tests_catalog_brief_commands`.
