# Articles: what may be asked for, what it costs, and what an AI agent can do

How a request becomes an article and how a founder edits and publishes it is in
[A founder's article](founder-articles.md) and [A founder's website](website-adapter.md).
This guide holds the rules around it, and those of the accounts that Pulse reads.

## One answer about what is possible

`articleCapabilities` (version 1) comes with the Articles page's answer
(`content_factory/activation.py`).

| Field | Meaning |
| --- | --- |
| `canResearch`, `canGeneratePortableDraft` | The startup has a website address. Nothing else is asked, neither GitHub nor a connected website. |
| `prices` | Whole Roo Points: `article`, `researchTopic`, `research` (four topics), `islandResearch`, `automationResearch` (three topics). What is free right now costs 0. |
| `firstArticle` | Whether the first article and its topics are still free, and how many attempts are left. |
| Everything else | One fixed answer for apps from before 25 December 2026 (`OLDER_APPS`). It goes on 1 July 2027. |

Whether the *first* article waits for a connected website is a rule of its own:
the setting `ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE` and
`content_first_article.website_gate_open`. Whether *every* article waits for one is
`ARTICLES_REQUIRE_CONNECTED_WEBSITE` and `content_first_article.require_website`.

The writer asks again before every step that costs money:
`GET /api/content-factory/org/config?article_admission=1` with `domain`,
`requested_by_slack_user_id` and the marks of an article that is kept in MLAI Chat
(`delivery_mode=content_only`, `delivery_mode_confirmed`,
`delivery_mode_explicit`). It gets 200 with the capabilities and its own request
echoed, 400 when something is missing, 403 when this person may not have articles
written for this startup, and 409 for a request from the older website setup.

## Prices and points

- An article costs 12 points, 6 for a founder with the monthly update's discount.
  A topic costs one point, one to eight topics in one go. MLAI's own website
  researches for free.
- Whoever starts something paid sends the price they saw (`expectedCostPoints`).
  If it isn't the price any more, the answer is `409 roo_points_quote_changed` with
  the current `costPoints`, and nothing is charged. Don't press again for the
  founder: show the price and let them decide.
- A repeated request keeps the price of its first charge, but only when that
  charge is in the ledger for the same startup and the same payer. A key alone
  proves nothing.
- Who pays is decided in `company_billing.resolve_content_billing_user`.
- What comes back, and when: an article that is not written
  (`founder_articles/unwritten.py`), research that fails or finds nothing
  (`content_factory/island_research.py`), a start that never reached the writer
  ([One press, one effect](articles-dispatch-admission.md)). Every refund uses the
  identity of the original charge, so it is given once.
- Research needs a website address, not a connected website. Its request and its
  charge are saved together. A repeat with the same key gives the same run, and
  another topic under the same key is refused before anything is charged.

## A founder's own AI agent

MLAI's connection for AI agents (`startup_updates/mcp/`) offers articles as rights
that a founder grants one by one. Every call looks up the grant, the startup and the
person again.

| Right | What the agent can do |
| --- | --- |
| `article:read` | See what can be written, the approved customers and offers, prices, drafts, and how a run is doing. |
| `article:generate` | Start research or an article, with the price the founder accepted and a UUID as key. |
| `article:draft:write` | Change texts of a draft, against its current revision and each text's original words. |
| `article:publish` | See where an article stands on the website and get the link where its founder publishes it. |

An agent can't publish, approve, create pictures or change the website. An article
that Claude starts uses stock photos only, because Anthropic's directory forbids
AI image generation. Connections from the two public directories see private drafts
only, without pictures of the startup.

## Accounts that Pulse reads, and GitHub

The Connections page shows GitHub and Search Console next to Pulse's own sources.
They belong to the website and can't be chosen for an update. GitHub's state comes
from the startup's website connection.

A trip to a provider starts from a signed, short-lived ticket that is bound to the
person's session and the startup. The mark in the address a founder comes back to is
no proof: the apps read the account's state afresh before they go on. From GitHub
everybody returns to the website page. The phone and desktop apps get their own link
back, and only addresses of MLAI's own apps are accepted there. A session that ended
or a startup that changed hands can't finish a trip that is under way.

- `POST sources/<provider>/` with `enabled` includes a source in updates or leaves it
  out. The choice is kept per startup and survives a lost connection. Sources that
  were never connected start as off, connected ones as on.
- `DELETE sources/<provider>/` ends the connection. Luma and Humanitix connect with
  `apiKey` and count as connected only after the provider has confirmed it.
- Google Drive can be connected, but updates can't read it.

An update checks its sources before anything is charged. One that is disconnected,
still loading or not available gives `409 startup_update_sources_unavailable` with
`unavailableSources`; the founder reconnects it or takes it out and keeps their notes.
An update from notes alone needs no account. Which entries belong to a month is decided
by the month, not by older manual choices.

## Tests

`content_factory.tests_activation_unit`, `content_factory.tests_island_research_unit`,
`content_factory.tests_research_automation_billing_unit`,
`content_factory.tests_research_dispatch_unit`,
`content_factory.tests_mcp_operations_unit`,
`startup_updates.tests_mcp_articles_unit` and
`community_chat.tests.test_startup_connections_unit` run without a database:
`python scripts/test_without_database.py <names>`. They prove the order of checks,
prices, keys and refunds with an invented ledger and writer, not the locks of the
database or a provider's real answers.
