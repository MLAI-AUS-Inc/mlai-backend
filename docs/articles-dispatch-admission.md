# One press, one effect: founder commands and charged article starts

A founder's press can arrive twice: the answer got lost, the app was closed, or
somebody pressed again. Presses that cost points or delete something therefore
carry a key, and the server keeps a receipt under it.

| What is pressed | Address below `/api/v1/my-startup/` | Key | Receipt in `pillar_strategy` | Code |
| --- | --- | --- | --- | --- |
| Start the first article, or change its topic while it is written | `first-article/start/`, `first-article/switch-topic/` | `Idempotency-Key` | `first_article_commands` | `first_article_commands.py`, `first_article_switch_commands.py` |
| Start any other article | `vibe-marketing/article/` | `clientRequestId`, and the same as `Idempotency-Key` | `paid_article_commands` | `paid_article_commands.py` |
| Decline a topic or take that back, discard an article, save the first author | `vibe-marketing/topic-feedback/`, `…/written-articles/<id>/discard/`, `…/settings/` | `Idempotency-Key` | `founder_library_commands_v1` | `founder_library_commands.py` |
| Change or approve a customer profile, pick the first audience, ask for a suggested plan | `vibe-marketing/editorial-catalog/…` | `Idempotency-Key` | `editorial_catalog_commands_v1` | `catalog_commands.py`, `catalog_brief_commands.py` |

The receipts live in the startup's `OrganizationContentConfig`. They need no
table of their own and never leave the server.

## What holds for all of them

- The same key with the same body gives the result of the first press. The same
  key with another body is refused with a 409.
- A receipt belongs to one person in one startup. Whether they may do this is
  looked up again at every step, and at every repeat.
- A receipt keeps ids and hashes, not whole answers. Only a suggested plan is
  kept, because asking the model again would give another one.
- Nothing is sent over the network while the startup's rows are locked. What
  must not happen twice is written down before the request goes out.
- When nobody knows whether something happened, it is held. That never counts
  as "it didn't happen", and no clock turns it into permission to try again.
- Requests without a key still work. A key that already has a receipt can't be
  used that way.

## The first article

`first-article/start/` saves the exact plan that was approved with the press
before anything is charged or sent. A repeat finds the run, or the start that
still waits, whatever became of it in the meantime. While the first press is at
work (at most 120 seconds) a repeat gets `409 in_progress`.

`first-article/switch-topic/` keeps the new plan first and then asks the writer
to stop the article that is being written. The new one starts only when the
writer's receipt says that nothing was made. Without that proof the answer is
`503 switch_pending`, and neither a second article nor a paid one starts. The
free attempt of the stopped article is given back in the same transaction that
saves the receipt, and the owner's right to start is looked at once more in the
one that writes the new start.

## Every other article

The press names a price (`expectedCostPoints`) and says that it is confirmed
(`costConfirmed`). When the price is another one by now, the answer is
`409 roo_points_quote_changed` and nothing is charged. A member of the team needs
the right to write articles and to spend the startup's points. Their article is
never the free one, and whoever pays for the startup pays for it.

The receipt is bound to the row in the dispatch outbox that the press made. A
start whose points went back is never sent again under its old key.

## The library and the catalogue

Declining a topic and taking that back commit together with their receipt.
Discarding an article notes the article and all its runs first, asks the writer
to stop those that still run, and deletes only when every one of them has
answered. An article that is on the website, or on its way there, can't be
discarded.

Catalogue commands compare the revision the founder saw with the current one. A
suggested plan costs a model call. Its claim is saved before the call, an unknown
answer is never asked for again under the same key, and an answer that arrives
after the catalogue changed is not used.

## How a charged start reaches the writer

The charge (or the free attempt) and a row in `ContentFactoryDispatchOutbox` are
written in one transaction (`dispatch_outbox.reserve_dispatch`). Most starts are
delivered in the same request. What wasn't is picked up by the minute sweep
`article_dispatch_outbox`:

1. The writer is asked by key whether it already has this request. If so, that
   run is adopted, and nothing is checked or charged again.
2. An article is checked against today's customer profile and today's rules, a
   research against its startup and its approved audience.
3. The request is sent with the same key, five times at most, one, two, five and
   ten minutes apart.
4. When the attempts are used up, the row waits in `awaiting_resolution`. It is
   looked up every 15 minutes and never sent again.

Points go back only on proof: the writer refused the request before queueing it,
or a look by key says that it never got it or never started it. A timeout proves
nothing. The refund uses the identity of the original charge, so repeating it
does no harm.

A start that was once asked for the older website setup's way is never sent. It
is looked up by key, and without a run its points go back.

## Tests

`tests_first_article_commands`, `tests_first_article_switch_commands`,
`tests_founder_library_commands`, `tests_catalog_commands`,
`tests_catalog_brief_commands`, `tests_editorial_dispatch_unit` and
`tests_research_dispatch_unit` in `content_factory`, and
`tests.test_dispatch_idempotency_seam`. They use an invented writer, never the
real one.
