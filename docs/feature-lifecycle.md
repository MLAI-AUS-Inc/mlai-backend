# Feature lifecycle register

Reviewed from source on 14 September 2026; next maintainer review is due
14 October 2026. Package ownership below identifies where code belongs. Named
product and operational owners have not yet been assigned, and production usage
has not been measured. No row in this register authorises data deletion.

| Surface | Code owner | Evidence and current disposition | Next decision |
| --- | --- | --- | --- |
| Identity and tenant ownership | core, organizations, founder_tools | Shared JWT moved into core; retained organisations require ownership review before a new link | Define tenant closure, transfer and domain-release policy; approve schema separately |
| Founder reporting and fundraising | startup_updates, vibe_raising | Current feature work includes reporting evidence/revisions in this checkout | Assign reporting owner and retention rules for raw evidence versus approved records |
| Content generation and analytics | content_factory, founder_articles, content_analytics | Current editorial contracts and run callbacks; unused SEO structures already removed. A founder's code is opened only with the MLAI app's own key since December 2026 | Centralise run transitions; define payload retention |
| Founder website: connect, publish, take out | website_adapter | Live for every founder since 24 December 2026 (`docs/website-adapter.md`) | Assign operational owner |
| Older website setup, publishing, disconnect and article review | content_factory | Replaced by `website_adapter` and `founder_articles`, and removed in December 2026. Apps from before get one plain answer, update your app (`content_factory/older_pages.py`), until 1 July 2027. The tables, the runs and the articles stay as saved history | Take the answers for older apps out on 1 July 2027; drop the tables, and empty the founders' own older GitHub keys (separate migration approval) |
| External connectors and financial history | integrations | Financial records now reject implicit connection/tenant changes | Model shared upstream accounts explicitly; reconcile existing ownership using an approved data review |
| Community Home, Volunteer and Slack APIs | community_chat, roo | Current API contracts; duplicate Home implementation removed | Identify supported clients and minimum compatibility window |
| MLAI Chat Slack bridge | community_chat, integrations | Live bridge contract; web and dedicated bridge workers were healthy during the 15 September release preflight | Assign operational owner and measure consumer usage before proposing retirement |
| Organisational memory | org_memory | Governed ingestion, retrieval and publication remain first-class | Keep retention and deletion governed by existing subsystem contracts |
| Jobs discovery | jobs | Daily selector queues work; dedicated worker executes it | Add durable recovery with publication idempotency, then review execution retention |
| eSafety | esafety | Preserve the previous decision to keep; earlier audit reports substantial stored data | Confirm current product owner and retention purpose before proposing deletion |
| HealthHack | hospital | Simulation and scoring contracts remain; MedHack game/prediction deletion exists in migration history | Preserve active contracts and scoring-data boundary |
| MedHack compatibility | hospital | Announcement alias and historical team profile fields remain | Measure client dependence before versioning or removing compatibility fields |
| Watt and generic hackathons | hackathons, generic_hackathons | Preserve the previous keep decision; Watt engine shares dependency installation | Review event ownership and archived event retention |
| Studio | mlai_studio | Recruitment and project website forms consume intake | Keep current consumer contract |
| Victor AI intake/reporting | victor_ai | Retired by user request on 12 October 2026; historical models/admin remain | Release consumer retirement before backend endpoint removal; decide retention separately |
| Roo Quests | roo, data_access | Retired. The five `/api/v1/points/quests/` routes, progress admin and `quest_progress` resource are removed. Introduction points still use `activity/first-post-award/`. | Migration `roo.0054_retire_quest_progress` removes only Django model state. Preserve any historical tables and ledger entries. |
| Office Manager | roo | Removed: runtime retired 12 October 2026, remaining code removed 29 November 2026. Historical bookings, ledger rows and migrations stay; cancelling an old booking returns 409 `historical_booking`. The six tables stay read-only until an operator runs `archive_office_manager_history` in production and records the artefact's SHA-256 on the approved table-removal migration | Archive, then drop the tables (separate migration approval) |
| Contacts store and event email | crm | Added 23 October 2026: Luma guest sync runner (off by default), backfill and CSV import commands; holds contact PII and consent evidence; retention undecided | Approve the initial migration; decide retention and erasure handling before the API phase |
| MLAI Wrapped self-serve | community_chat | Added 23 December 2026, off by default (`COMMUNITY_CHAT_WRAPPED_ENABLED`), committee and volunteer pilot first. Entry points: member and admin APIs under `/api/v1/community-chat/wrapped/` and `admin/wrapped/`, public `/wrapped/<code>` share page, `wrapped-worker` (`process_wrapped`). Data: a member's photo (deleted when the video is ready and at most 24 hours after upload), consent evidence, a stats and badge snapshot, the video and poster. Withdrawal and account deletion remove the media; retention of ready videos and of withdrawn request rows is undecided. Added 28 December 2026, off by default (`COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED`): media-intel makes new videos instead of an operator, so the photo and the show live in media-intel until the video is copied back or withdrawn. Contract: `docs/community-chat-wrapped.md` | Approve applying migrations `community_chat.0029` and `community_chat.0031` to shared databases; legal check of the consent wording before opening to all members; decide how long ready videos are kept |
| Committee weekly remuneration | roo | Automatic payout service/command retired; committee authorization remains | Preserve historical ledger entries |

For each new feature, its change should identify the owning package, product
owner, entry points, workers, data classes, retention decision and review date.
Use “retention undecided” when no policy exists; do not invent a deletion period.
When superseding a feature, record the replacement and compatibility end date.

Retirement needs evidence about API consumers, scheduled work, provider webhooks,
model references and stored data. Separate disabling new entry points from
archiving or deleting historical records. Keep migration history and
compatibility imports until their consumers and fresh-database replay are
accounted for. A table with no recent writes is not automatically safe to drop.

At the next review, assign named owners, resolve the oldest CI omissions,
record actual usage evidence where authorised, and turn each approved retirement
into a bounded change with its own migration proposal.
