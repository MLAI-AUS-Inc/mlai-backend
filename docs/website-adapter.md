# A founder's website: the record, the list of changes and the queue

`website_adapter` holds the truth about every website that MLAI looks after. Content Factory does the work and holds
nothing that matters: it asks here for a job, does it, and says how it went. The agreement behind it is Content Factory's
decision log, `docs/decisions.md`, 23 December 2026.

Every website that is connected gets a `WebsiteSetup` row. One that was connected before this app gets it with its owner's
next press, and until then nobody opens its code (`website_adapter.on_new_path(connection)` says which one it is).

| Table | One row for |
|---|---|
| `WebsiteSetup` | each website: its host, how it is built, and the saved steps that put an article on it |
| `WebsiteChange` | each change we made or are about to make to a founder's code, with every file before and after. Rows are never deleted: disconnecting takes off exactly what is listed |
| `WebsiteJob` | each piece of work: `connect`, `check`, `publish`, `remove`, `disconnect` |

`website_adapter.state_of(connection)` works out where a website stands from these facts each time somebody asks. It is
never stored.

## Connecting

`POST /api/v1/my-startup/website/github` starts a deliberate website setup. New clients include `version: 1`,
`requestId`, `expectedTargetRevision` and a `returnIntent` for a known screen or an article this startup may open.
`existing_installation` asks for sign-in only. `returnTo` accepts `mobile` and `desktop-dev` for native returns.
Browsers return to the fixed website page. The client reads the result from Website after every return.

`trips.py` keeps one current attempt per startup and actor, under the organisation lock. The private
`article_system.github_attempts_v1` and `github_pending_v1` records stay out of worker requests. The launch
ticket lasts five minutes, GitHub state an hour and an approval request up to 30 days. A new visit supersedes
the old one. Leaving the startup, stopping the wait or changing the target invalidates outstanding callbacks.

`GET /api/v1/my-startup/website/repositories?github=1` checks the founder's live GitHub identity and lists
projects accessible to both the person and the App. Incomplete results cannot be selected. Project names,
rankings, homepage fields and a single available project are suggestions. `back_from_github.automatic` may
start private preparation for the same verified actor and immutable target, or for a unique full address
corroborated by the live GitHub Pages deployment and source branch during deliberate setup. Other founders
choose a project explicitly. Every choice is checked again against the current grant and website revision.

For owner approval, automatic pickup requires a known target, an identifiable request and fresh permission
checks after a matching signed event. Otherwise the founder checks access and chooses the project on return.
Checking access alone never queues preparation. A GitHub account grant alone never establishes a website or
publishing permission. Security checks use a separate single-project read grant.

`/api/v1/my-startup/website`, for the web app, the desktop app and the phone. `GET` says where the website stands. `POST`
is every press on that screen and gives the same answer, with `detail` when it can't be taken.

### GitHub connection version 1

Keep `WEBSITE_GITHUB_CONNECTION_V1=0` until all API instances understand the versioned input. Deploy the worker
with `CONTENT_FACTORY_DIRECTORY_V1_ENABLED=1` and check for `github_v1`, `directory_v1` and `withdrawal_v1` on its claims
before enrolling a site. The switch applies to the whole API instance. Use a separate test environment for the
first cohort. Existing sites without proof need a fresh check. No migration is needed.

Request `?github=1&directory=1` on the Website read. An absent `githubAccess` means a legacy response. The
viewer-specific version 1 object carries `targetRevision`, optional `attemptId`, `publicUrl`, `returnIntent`,
`access`, `phase`, `actor`, `action` and optional approval details. A missing descriptor after negotiation, an
unknown version or an unsupported action cannot justify a write. The Website screen alone reads the project's
private details and current pictures. Scope cache entries to the account and company. Never use an OAuth
return query or a client cache to establish permission.

`?article=<id>` resolves a return destination without starting a connection. Only a current article in the
selected organisation can supply a title. A missing or inaccessible draft gives `{"kind":"website","unavailable":true}`.
Use `canRefresh` to distinguish a pending local check from a new sign-in that opens GitHub. A completed
attempt cannot restore revoked access. `automaticMatch` can identify GitHub Pages or an existing connection.
Use `actor`, `problem` and the current `action` to distinguish a manager, GitHub owner, developer or MLAI
follow-up. A null action means there is no setup command for this viewer. `canReplace` controls changing
projects. `canWithdraw` can also be true for an article publisher whose setup access is restricted.

A versioned launch needs an attempt ID and an authorization URL on the configured API origin. The browser
route is `/api/v1/community-chat/startups/connect/browser/` with just one `ticket` parameter. If opening fails
after issue or the response is incomplete, read Website again. Only another deliberate press may request a
new launch. Legacy clients may still receive a direct GitHub App installation or OAuth authorization URL.

Use a new request ID for each decision. Retries of the identical request return the current projection.
An example of a correction follows.

```json
{"company_id":"company-id","version":1,"requestId":"unique-request-id","attemptId":null,
 "expectedTargetRevision":"current-target-revision","action":"correct","publicUrl":"https://example.org/shop","folder":""}
```

| Action | Accepted information and effect |
|---|---|
| `refresh_access` | Requires the current attempt. Reads current access without authorising or selecting a site. |
| `stop_waiting` | Requires the current attempt. Cancels the local wait only. |
| `select` | Re-resolves the viewer's `candidateId`. Optional `folder`, `branch`, `publicUrl` and `note`. A null folder is unknown and an empty string explicitly selects the root. |
| `correct` | At least one of the same correction fields. A profile change requires an explicit review of the address. Existing tracked changes cannot be silently moved. |
| `recheck` | Checks the same reviewed site again. A finished articles page is kept and only looked at once more, which takes minutes. A new preparation starts when there is none. |
| `confirm_destination` | Requires `directoryRevision` and fresh independent deployment evidence for an inconclusive comparison. It grants no design or publication approval. It counts for the articles page as well, so nobody is asked twice. |

The public profile address can include a path. Editing the publishing address alone never transfers company
ownership. The server owns the revision, request receipt and scoped confirmation. Recheck role and target after
provider calls and while taking the binding lock. A manual pause survives loss and recovery of GitHub access.
Switching off enrolment leaves previously protected jobs on hold and preserves withdrawal and inspection.

A comparison, and a confirmation by a manager, belong to the project, branch, folder, host and public address. Every
article makes a new commit, and that alone ends neither of them. A later check that finds another website does.
`olderProposals` counts branches that an older app left behind. It is information and holds nobody up.

GitHub ends a sign-in after eight hours. `inventory.saved` renews it with the stored refresh token before it asks GitHub
anything. That token works once, so the rows are locked and every row of the same sign-in gets the new pair. Only when
GitHub refuses does the founder sign in again. An outage keeps the sign-in and counts as `unavailable`.

### Reviewing and releasing a page

The protected Website, GitHub connection and Publishing reads share `pageStatus` when a page is available
to this viewer. The object contains `id`, `revision`, site-relative `path`, public `url`, `title`, `words`,
`state`, `canPublish`, `includesPage` and optional `link`, `problem`, `checkedAt` or `updatedAt`. The public URL
includes a shared host's base path. A proposed URL alone does not show that a page is online.

| State | What a founder can conclude |
|---|---|
| `private` | The current private listing is available. A first article can include this new page. |
| `preview_unavailable` | The current listing could not be shown. A sample article or home screenshot cannot substitute. |
| `existing` | The site has a listing of its own. No standalone publication is offered. |
| `queued`, `github_review`, `hosting` | Work is in progress, awaiting GitHub approval or awaiting the public site respectively. |
| `unverified`, `live` | The change is in the code. Only `live` has a visitor check at the exact current URL. |
| `blocked`, `removing` | Review the connection or the active removal before publishing again. |

For a protected Publishing request use `articlesPage = pageStatus.id` and `directoryRevision = pageStatus.revision`
for both a first release and subsequent articles. The response also includes the identical `articlesPage.id`
and `directoryRevision`. Each checked article has a version-specific `url`. Show the exact addresses first.
A page-only request needs `private`, `canPublish` and `includesPage`. A request for an article retains its own
version and layout checks. A stale page or revision requires a fresh decision. Rejections include a safe
`detail` and a machine-readable `code` such as `page_changed`, `preview_unavailable` or `destination_pending`.

### Legacy Website presses

The following legacy body forms apply to unprotected sites only. Unknown fields and malformed commands are
rejected before dispatch. They must never fall through to an empty retry.

| Sends | Means |
|---|---|
| nothing | try again. What they said before still counts |
| `repository` | `owner/name` from the list. It holds the website, and the work begins |
| `folder` | this folder holds the website (`""` is the top folder). Begins from the start |
| `note` | what isn't right, in their own words. Begins from the start, and the agent reads it |
| `address` | the full public address. A changed target requires fresh preparation. |
| `branch` | the branch that is on their website. Until they say so, the worker looks which one their host puts online |

```json
{"newPath": true, "state": "needs_you", "title": "Your website needs you", "words": "There is more than one website in this repository. ...",
 "button": null, "other": {"text": "Choose your website's code", "does": "choose_repository", "link": "", "busy": false},
 "choices": [{"folder": "apps/web", "text": "apps/web"}], "website": {"address": "...", "link": "...", "repository": "...", "branch": "...", "folder": "...", "host": "..."},
 "found": null, "canChange": true, "canStartOver": true, "pollAfterMs": 15000}
```

- `newPath` is always true. Installed apps that still have the older screens leave them for these when they read it.
- `state` is one of `not_connected`, `getting_ready`, `needs_you`, `we_are_on_it`, `cannot`, `ready`, `leaving`. A screen
  needs it for its colours only. `button.does` is `connect`, `reconnect_github`, `sign_in` (the trip with
  `existing_installation`), `choose_repository`, `address`, `link`, `try_again`, `articles`, or empty for one that only
  shows that we are at work (`busy`).
- `pollAfterMs` is how soon a screen asks again. Asking also tells us that the founder is back, so what waits for them is
  looked at at once.
- A founder can be half way: an owner of their GitHub organisation has to approve first, or GitHub let us in and they have
  not said which repository it is. `words` and the buttons say which one it is.
- `found` says where articles go, once the website is ready. `pictures` show the home page, the articles page and a sample
  article there, and `pages` are those pages themselves, as `built` has them in [founder-articles.md](founder-articles.md).
  `canStartOver` is false as soon as something of ours is in their code: from then on only a disconnect takes it out.
- A positive mismatch blocks forward publication even after an earlier successful visit. The founder can correct the
  project or address. An unknown result stays blocked unless eligible for scoped confirmation.
- Current startup managers also need an appropriate GitHub grant. Limited viewers receive no private project details
  or sample page links from a protected website.

`shown_website.py` describes the Website screen and `connecting.py` handles setup actions. Removing access
changes the connection to `revoked`. For a protected site, restoring access at GitHub alone cannot restart a
job. A manager must reconnect the original project. Removing a team member or merging accounts retires the
departing account's pending visits and revokes the website grant it owned. The other account needs its own
grant. When GitHub reports a change across startups, `granted.py` locks the affected organisations in key
order before changing their website rows.

Connecting and checking stop for the day at `WEBSITE_ADAPTER_DAILY_USD`, and our
staff hears about it. The founder reads in about how many hours we begin (`queue.begins_tomorrow`). Publishing goes on. The
GitHub variable of that name sets the amount with the next release. With `0` both wait until it is raised again.

The home of a startup has one card for everything, and says there in short how its website is (`shown_home.py`):

- An article that is under way keeps the card, and gets one sentence about the website after its own. A card that says already
  what stops the website gets none.
- When none is under way, the card is about the website, as long as something goes on there or waits for its founder. An
  article makes way for it once it is online, or a day after its founder read why there is none. After that day the card also
  goes on when the website has nothing to say: to the article that is online, or to the next one.
- While we are at work on the website they can have an article written. An offer of one then keeps the card, and gets the
  sentence before its own.
- `founder_journey` sends the website's card as stage `setup`. Its button is the action `authorize_github`, because that opens
  the website's page in every app that is out there. A card without a button only says what goes on.
- The words are the ones of that page, so both always say the same. A sentence that needs the page's title or its buttons has
  an `in_short` for the home.
- A ready website says nothing there. A startup that never had a website or an article here is new, and other cards lead it to
  its website. Who can't change anything about the website only gets the sentences about what goes on by itself.
- `articleCapabilities.websiteFirst` in the answer for the Articles page holds a sentence and the text of a button while no
  article can be written: nothing is connected, we lost our access, it is being disconnected, or we can't add articles to it.
  The apps then offer no article anywhere, and lead to the website. A website that we get ready counts as connected, and so
  does one from before this app. It is empty while `ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE` and
  `ARTICLES_REQUIRE_CONNECTED_WEBSITE` are both off. The second one also refuses the request for an article
  (`docs/founder-articles.md`).
- Home asks every few seconds, so asking for this never starts anything. Only the website's own page tells us that the founder
  is back.

Older apps see where the website stands in their list of steps (`older_screens.py`), and every other question of their older
screens gets one answer: update the app (`content_factory.older_pages`), until 1 July 2027.

`start_check(connection, package, user)` tries an article on a copy of the website before anybody presses Publish, and
`check_for(connection, article_id, version)` says what that showed. It is tried with the day it is where the startup is, so
that a press on the same day puts online the very files that were tried.

While the changed website is open for its checks, the worker saves pages of it as a visitor would find them, on a computer
and on a phone. `connect` saves the home page, the articles page and a sample article, and `check` the articles page and the
article. It sends each one to `jobs/<id>/files/` as `page`, packed HTML in base64, the way it sends a picture as `jpeg`: 7 MB
packed at most, and 40 MB unpacked. `pages` stands beside `pictures` in the result and in the row's `checked`, with the same
keys. A founder opens them from `founder_articles.built`. A version that was checked before pages were kept is checked once
more when `start_check` asks for it, and a page that could not be saved never fails a check.

`renew_look(connection)` says that somebody reads an article, or will soon. A worker then sees whether the founder has another
design now: a `check` job about `preview`, asked `{"preview": true}`, at most once in three minutes for each website. Only the
last one is kept. It builds something only when the founder's own code has changed since `facts.look_of`, which names the last
commit that was looked at and the code that `WebsiteSetup.look` is of. The answer is true for as long as nobody knows yet, also
while the website is only being prepared: then the design comes with the rest of it, and nothing extra is asked for.

## The queue

- `queue.ask(connection, kind, request=, about=, user=)` puts work in. When everything it is `about` is on its way
  already, the job that is there is the answer, so asking twice does it once.
- One job at a time is worked on for each website. The database holds that rule (`website_one_working_job`).
- A worker holds a job for three minutes and says every little while that it is still there. When it goes quiet, the next
  one carries on from what the job saved.
- A disconnect ends all other work on that website first, and nothing new starts there.
- A job that waits for a review, a host or the founder looks again by itself when `not_before` comes.
  `queue.look_now(jobs)` makes it look at once.
- When our side fails, a job is tried again after 1, 5, 15 and 60 minutes, or later when GitHub asks for a longer pause. After the fifth time it is `needs_us`.
- A claim says in `problem` what the job waits for, when it only looks whether that is gone. A website that waits for us while it is
  being connected looks every 30 minutes whether Content Factory has a newer release, and then goes on by itself.

- A press that arrives while a job only looks whether its problem is gone still counts: the job starts again right after.
- `queue.founder_is_back` and `queue.heard_from_github` make a job look again when a founder has the screen open or GitHub
  sends an event. Only for problems where looking costs nothing (`SEEN_AT_ONCE`).
- When work waits for twenty minutes and no worker takes it, our staff gets an alert with the problem `nobody_came`.

What a job is `about` has one spelling for everybody: `<article id>:<version>` for an article that is checked or published
(`queue.of_article`), `setup:<change id>` for the articles page (`queue.of_setup`), and `article:<article id>` for one that
is taken off (`queue.of_leaving`). Taking off all of them is about `setup` too. A disconnect is about `keep` or `take_out`.
A check that nobody pressed for is about `look_back`, `look` or `preview` (`queue.BY_ITSELF`). Looking costs nothing, so these go
on when the day's money is spent, and the founder gets no letter about them. The same workers do them that publish and remove, so
one about `preview` is asked to stop as soon as a founder pressed a button on any website, and is done afterwards.

A check about `pictures` sees what the pictures on their website have in common (`own_pictures.py`). It costs about 10 cents, so it
waits when the day's money is spent. Only a worker that says `pictures_v1` gets one. Everything else goes first, also other work on
the same website that arrives while it runs. When it comes to nothing it ends `cancelled`: no founder and nobody of our staff hears of it.


## Publishing

`/api/v1/my-startup/publishing`, for the web app, the desktop app and the phone. `GET` says where the articles of a startup
stand on its website: all of them, only `?article=<id>`, or with `?article=` none, for a screen that shows the articles page
alone. `POST` is the press on Publish and gives the same answer.
Reading needs the right to read the startup, and the press needs the right to publish.
For protected sites echo the current `directoryRevision` from the publishing read. This applies to the page alone,
an article, a bundle and updates. It is additional to article version, layout and role checks. A stale or absent
revision is rejected. The connection flow does not press Publish. Removal follows the original change ledger.

```json
{"company_id": "...", "articles": [{"id": "...", "version": "..."}], "articlesPage": "<the id below, or empty>"}
```

```json
{"website": {"state": "ready", "words": "", "action": null, "host": "vercel"}, "canPublish": true,
 "articlesPage": {"id": "...", "state": "ready", "...": "as an article"},
 "articles": {"<id>": {"version": "...", "liveVersion": "", "state": "ready", "label": "Not published", "words": "",
                       "button": {"text": "Publish", "does": "publish", "link": "", "busy": false, "step": ""}, "other": null}},
 "pollAfterMs": 60000}
```

- `version` comes from the article itself, so a press publishes exactly what the founder saw. One that changed since then
  gives 409 with `detail`, the sentence to show, and nothing is published. The same goes for the articles page.
- `liveVersion` is the version that visitors find and that we can still change, or empty. With one, the apps offer to take the
  article off the website, and to delete it only after that (`publishing.holds`). It is empty once the website is
  disconnected: what stayed there is the founder's own code, and they can delete the article here.
- `state` is one of `not_connected`, `getting_ready`, `needs_you`, `on_us`, `cannot`, `leaving`, `not_ready`, `ready`,
  `publishing`, `removing`, `live`, `changed`. A screen needs it for its colours only: `words`, `button`, `other` and
  `label` (for a list) say everything. While something is on its way, `label` also has what the button says: "Publishing:
  testing it".
- An article that was edited after its last publish is `changed`. Its `label` says "Live, without your last changes" once a
  visitor found any version of it. Until then it says "Not live yet", and no button leads to the page. That is so while it is
  going live, and for as long as a founder who puts their website online themselves hasn't done that (`shown.waits`).
- The startup's home has room for one line of it (`publishing.progress`). A publish that ended without the article on the
  website, closed on GitHub for example, says why there too: "Your article isn't online" with the sentence that stands beside
  its button, instead of "Your draft is ready".
- `button.does` is `publish`, `link` (open `link`), or what the website screen opens with: `connect`, `reconnect_github`,
  `choose_website`, `address`, or `articles_page`, to look at the page a first article brings along. It is empty when the
  button can't be pressed. `busy` means: show a spinner with this text. It is a word or two, so that a button never gets
  wider than it was, and `step` has all of it for a screen reader.
- `button.link` is there to be opened. Hosts let a browser keep a page for a while, GitHub Pages for ten minutes, and whoever
  looked at an article before their last change would see the older words again. So for an hour after a change the link of a page
  that was there before ends in `updated=<when>`, in letters too (`shown.to_open`). After a first publish it is the plain address,
  because founders copy that one and send it round.
- `pollAfterMs` is how long a screen can wait before it asks again: seconds while something is on its way, a minute when
  nothing is. A screen also asks when the founder comes back to it, and then we look at once whether they did their part.
- A new version replaces an older one that isn't in their code yet, and follows one that is. Presses that no worker began
  with go together. A check makes way for a press.
- An article that can't go in with the others never holds them up. It gets a job of its own (`left_out` in the result says
  which), and there it can be mended. One that was alone already needs a person.
- When the articles page had to change to fit the founder's newest code, nothing is published. The job ends as `cancelled`
  with `look_again`, the new page waits in the list of changes with its pictures, and the founder looks at it and presses
  once more.
- A founder may take an article out of their code again: on GitHub, or by going back to an earlier version where they build
  their website. A worker sees that before it does anything else, and what came with the article is `taken_back`. The app says
  so beside it, the articles page waits as it was, and the next press puts both in again. When it happens before the article
  shows, the publish ends as `cancelled` with `taken_out`, instead of asking them for days to publish at their host. When they
  go forward again the article is `live` again, and nothing is put in twice.
- What came back that way isn't on their website before their host has built it, and at Lovable not before they press Publish
  there. So its `landed.seen_live_at` is empty until a visitor finds it, and as long as it is, a `publish` job about
  `there_again` waits for that (`publishing.wait_for_visitors`). Nobody pressed for it: it puts nothing in, nobody gets a letter
  about it, and what a founder does press for never waits behind it. The app shows it like any other article on its way. When
  nobody can tell from outside, `seen_live_at` becomes `null`, and nobody looks again.
- `publishing.holds(organization, article_id)` says whether an article is on the website or on its way there or out of
  there. One that is can't be deleted here before it is taken off.

`publishing.py` is the press, and `shown.py` has every state, sentence and button.

## Taking things off, and disconnecting

`/api/v1/my-startup/leaving`, for the same apps. `GET` gives each way out with the pages it takes away, how far the last
press is and how the one before ended. `?article=<id>` adds the way out for that article. `POST` is the press: it answers
202 with the same, and 409 or 403 with `detail`, the sentence to show, and the same.

On a protected site every choice except `stay` also requires the opaque `scope` returned with that choice.
Send it together with `does`, `pages` and the article ID for one article. Read `list`, `retained`, `words` and
`button` back to the founder before committing. A retry in `now.buttons` has its own complete choice.
`scope_changed` requires a new review even when the page count is unchanged. Article publishers without
management rights may remove only the specific article and see its own progress. The reviewed scope binds
the site, repository, branch, folder, versions, files, URLs and any affected discovery or research schedules.
Disconnecting can leave unfinished GitHub requests. It does not uninstall the app. The scoped receipt reports
actual schedule changes and distinguishes code removal, delayed hosting and confirmed public removal.
The following examples show the legacy fields.

```json
{"company_id": "...", "does": "remove_article", "pages": 2, "article": "<id, for one article>"}
```

```json
{"here": true, "website": {"state": "ready", "words": "", "action": null, "host": "vercel"},
 "ways": [{"does": "remove_all", "title": "Take all articles off", "words": "3 pages will stop working: ...", "pages": 3,
           "list": [{"title": "How to pitch", "link": "https://..."}], "button": "Take all off"}],
 "article": null,
 "now": {"does": "remove_all", "title": "...", "state": "removing", "words": "", "buttons": [{"text": "...", "does": "", "link": "", "busy": true, "step": "..."}]},
 "last": {"does": "...", "title": "...", "words": "...", "notes": [{"title": "...", "items": [{"path": "", "line": 3, "words": "", "link": ""}]}], "buttons": []},
 "pollAfterMs": 3000}
```

- `here` is false when there is no website to leave.
- `does` is `remove_article`, `remove_all` (and stay connected), `disconnect_keep`, `disconnect_take_out`, or `stay` (leave
  it as it is after all, while it isn't out of their code yet). Whoever may publish may take one article off. The rest is
  the owner's.
- `pages` is the number the founder read. When it isn't true any more, nothing is done. The sentence says "Up to" when an article
  from before this app is among them: its address was worked out from the code, and nobody has opened it.
- A press begins one job, `remove` or `disconnect`. Pressing twice does it once. What it replaces is ended first: a publish
  of the same article, a removal nobody began with, and with a disconnect all other work.
- The articles page came with the first article and goes with the last one, unless the founder put something of their own on
  it, such as an article or their events. Only their code can tell, so that is said beforehand and known afterwards
  (`result.articles_page`).
- Whoever keeps their articles needs nobody for that. When no worker takes the job in ten minutes, `leaving.sweep`
  disconnects them. The minute sweep `tell.sweep` calls it first.
- A founder may undo something of ours in their own code, and then nobody presses anything here. GitHub's events tell
  (`put_back.py`). When one says that a removal was undone, the articles count as in their code at once, and there is a way to
  take them off again: the button on our pull request, `git revert`, a branch that was set back, or a push that brings back every
  file that the removal had deleted, as Lovable does when somebody goes back to an earlier version. What still waited for the
  pages to go ends as `cancelled` with `undone_on_github`.
- When somebody else touches a file of ours, or sets their branch to something else, a worker looks whether the list of changes
  is still true: a `check` job about `look`, asked `{"look": true}`. It builds nothing and costs nothing. One that nobody has
  begun with sees what comes meanwhile too, and one that failed gets another go then. An article that is gone from their code is
  `taken_back` after it, and one that is there again is `live`. After a disconnect nobody opens their code any more, so only the
  events count.
- `/api/v1/my-startup/leaving/by-hand` is a text for the owner: how to take everything out without us (`by_yourself.py`).
  A founder who left and kept the articles gets it, and one whose GitHub access is gone.

`leaving.py` is the press, `ways_out.py` what the screens show, and `ending.py` the end of a connection. It forgets the keys,
stops the work on this website and pauses the daily research. Articles that are being written go on, because they are kept
here. After it the list of changes is still there, and what we knew about the website is forgotten. The pictures that were kept of its
pages are deleted in the minutes after that (`ending.tidy_up`), a few jobs in each minute's sweep, and not when our access
is only gone. When the same code is connected again under a new connection, because another website came in between say, the
list comes along with the folder and the branch it is in (`ending.follow`). Our GitHub app is never uninstalled by us,
because Security uses it too. The founder is told where to remove it.

### Websites that were connected before this app

They begin here like a new one, and that waits for their owner (`older.begins_here`). The page has one button for it, and
that press, "Try again" in an older app, a trip to GitHub or a repository they choose brings the website over
(`connecting._bring_over`). What the older setup had saved about its code is forgotten (`older.forget_setup`), and their
daily research goes on. What they asked to take off before goes first.

Nobody wrote down what MLAI changed in their code. So a worker finds it in the history of the repository and adds it to the
list, marked `imported`. The `connect` job does that before anything else. Until it has, something of ours may be there
(`older.is_unseen`): no other repository can be chosen, and the only way out is to disconnect and keep the articles.

The owner of one that hasn't begun here takes the same ways out (`older.py`):

- The first `GET` has a worker look, a `check` job about `look_back`. It changes nothing in the code and costs nothing. Until
  it is done, `now` has `"does": "look_back"`, and the only way out is to disconnect and keep the articles. What it found
  counts for an hour. Each removal looks again before it does anything.
- The articles page stays when articles are taken off. It goes when the founder disconnects and takes everything out.
- The lists of articles go by the receipts of removals (`content_factory.article_placements`). After each job `older.follow`
  leaves one for an article that isn't on the website any more, and makes the receipt of one that is there again void.
- Articles that were published the older way may load their pictures from MLAI. Those keep working, and the founder reads
  that before they choose to keep the articles.

## What Content Factory's worker calls

`POST /api/v1/website-adapter/jobs/...`, JSON, with the service key (`X-API-Key`). Every body has `worker`, the name of
the machine that asks. An answer of 409 means: this job is not yours any more, leave it alone.

A protected forward job includes a server-owned `request.directory_v1` binding to a tenant, connection,
generation, repository ID, branch, folder, public address and target revision. Publication also requires the
reviewed revision. The worker reports comparison evidence in `facts.destination` and `facts.comparison`. Only
the server stores `_github_destination`. Private setup, checks and verification cannot obtain write credentials.
Revalidate every forward write, including resumed work, with `target_revision` and `directory_revision`.
Unexpired cached keys alone cannot authorise another change. Consult `website_adapter.github` for opaque
transition identifiers and bounded outcomes. Avoid logging URLs, signed tickets, project names or article text.

Protected publication also includes `request.reviewed_page` containing the listing ID, a digest of its
recorded files and addresses, and `new`. The backend stores `_github_private_page` for the reviewed private
setup and omits that proof from worker input. Both services check the approved row before writing.
Scoped removals and disconnects require a worker advertising `withdrawal_v1` even with forward rollout
paused. The worker rechecks the ledger after repository reconciliation and echoes the reviewed scope as
`withdrawal_revision` on each write-key request. A different echo, current target, page set or authorisation
stops delivery. A removal can account for the exact pages that its own approved change already removed.
The API keeps the founder-facing receipt separately from the worker plan.

| Address | Sends | Gets |
|---|---|---|
| `claim/` | `kinds` | `{"job": {...}}`, or 204 when there is nothing to do |
| `<id>/beat/` | `step`, `saved`, `changes`, `setup` | `{"go_on": true}`, or false when somebody asked it to stop |
| `<id>/contents/` | `ids` | `{"contents": {id: ...}}`, the files of changes that a claim leaves out |
| `<id>/token/` | `write` | `{"token", "seconds", "workflows"}` for this one repository, or `{"problem": "reconnect_github"}`. `workflows`: whether it may change what GitHub runs there, which only a removal from an older website needs |
| `<id>/files/` | `name`, `jpeg` | `{"name", "address"}` of a private picture. `files.to_open(address)` makes a link that a screen can show |
| `<id>/finish/` | `state`, `result`, `problem`, `words`, `link`, `again_in`, `setup`, `changes`, `saved`, `usd` | `{}` |

A claim adds `live` to the request when a job has a newer version of an article that is on the website: that article as it
went there, by its id. With both, the page keeps its address and what the founder changed around it.

It adds `look_back` for an older website, and to every `connect`, because a setup of the older app that never finished may have
been merged and nobody wrote that down: `website` (an id that stays the same), `articles_at`, our `articles` (each with
`article_id`, `title`, `slug`, `address`, `date` and `pull_requests`) and the numbers of all our `pull_requests` in that
repository. The worker reconciles the list with the repository. A private setup only reports unfinished proposals.
An approved disconnect can close unfinished MLAI proposals on GitHub. The receipt flags cleanup it cannot confirm.

`finish` takes the states `done`, `cancelled`, `needs_founder`, `needs_us`, `later` (look again in `again_in` seconds) and
`again` (our side failed). Everything in one answer is saved, or nothing. A change whose `id` is known is updated field by
field, and any other is added with the next number.

## What a founder reads

A worker names a problem by its code. `words.py` has the one sentence and the one button for each, and every app shows
those. They use the same plain words as the apps, which have a list of the ones a founder never reads
(`desktop/scripts/check-founder-copy.mjs` in MLAI Chat). `tell.sweep` (one of the founder journey's minute sweeps) tells
people once: the founder when their website is ready, when an article is live, when they have to do something and when what
they pressed isn't done yet, and our staff when it is ours to do. Under the directory review (below) the founder hears when
their articles page is ready to check, when they have to choose its place, when we couldn't tell whether it is their website
and when we couldn't finish it. For the last two the alert names `articles_page_uncertain` or `articles_page_unfinished`.

## What the rest of MLAI goes by

The daily brief and its search numbers, two badges, what a startup has reached, the reports for our staff and the lists in
older apps ask one older table which articles are live, `WrittenArticle`. The writer makes a row there for each article.
After each turn of a job `registry.follow` makes these rows say the same as the list of changes:

- An article is `live` there, with its address, once we opened its page. When we couldn't, it stays `written`.
- One that came off says what it said before it was published.
- Our pull requests are never named there: what GitHub says about one that is named there moves the article's row
  (`article_publish_status.apply_pull_request_state`), and here the list of changes decides.
- Nothing in this app reads that table. When writing there fails, the founder's article is live all the same, and the minute
  sweep `tell.sweep` tries once more when the job is done.

## How the pictures in articles look

Content Factory orders every picture. `GET org/config/` gives it `article_pictures`: the `plan` of this startup's look, or null for
the standard one, and what the last ten main pictures showed (`earlier`), so that the next one shows something else
(content-factory's `docs/decisions.md`, 2027-01-02-picture-plan). Null instead of both keeps the older orders.

The plan comes from `facts.pictures` of the website: `found` is `style`, `too_few`, `too_different` or `not_seen`. A founder can also
take the standard look, or say or show how their pictures should look. That choice is kept in `pillar_strategy.article_pictures`, wins
over the website, and stays when they connect another one. Articles that are written keep their pictures.

`GET`, `PUT` and `POST vibe-marketing/article-pictures/` are the screen "Make the pictures look like us"
(`content_factory/article_pictures.py`). All its words come from here. Looks and examples are made by Content Factory
(`POST /api/article-changes`, kind `look`), at most ten a day for each startup, and cost the founder nothing.

`ARTICLES_OWN_PICTURES_ORGANIZATIONS` says for whom: organisation ids, `automatic` for everybody, or `disabled`. It is only for the
rollout and goes by 31 March 2027. Install Content Factory's side first, or the jobs wait for a worker that can do them.

## When a job needs us

The alert "Work on a founder's website stopped and needs us" names the job. Its page in the Django admin (Website jobs)
says what happened in `problem words`. "Try again now" there gives it another go. When what we found out about a website is
wrong, choose "Work out this website again, from the start" on its row in Website setups. Never change a `WebsiteChange` by
hand: it says what is in a founder's code.

## Quick Answers pilot

Install claim filtering on every backend before enabling `CONTENT_FACTORY_QUICK_ANSWERS_ENABLED=1` on both
Content Factory website worker pools. Confirm editor support before adding any numeric organisation ID to
`ARTICLES_QUICK_ANSWERS_ORGANIZATIONS`. Both controls default off. See [draft collection and review](founder-articles.md#quick-answers-pilot).
An existing site needs a fresh, successful full setup trial before it can supply a design. A look refresh alone
cannot enrol it. Do not reset existing connections to run a pilot.

- A capable worker advertises `quick-answers-1`. The backend offers `quick_answers` only on an eligible
  full connect. The worker tries a disposable sample through the saved article program and the four existing
  checks. If the sample fails, the ordinary website setup can still succeed.
- Only a successful negotiated connect can save `WebsiteSetup.method.capabilities` and `method.quick_answers`.
  The latter holds a recipe name and a six-digit accent. The answer must include the method digest, evidence
  from both screen widths, a look and matching prepared source. An intermediate update cannot enrol a site.
- The publish request adds an optional `review` to each article version. The backend verifies it on bound
  articles and never forwards it to the website. The optional `mlai-article-2.presentation` covers content,
  method, destination, revision and styled ranges. The worker independently checks these ranges against
  the Markdown. Only the resulting HTML attributes reach the site program.
- Route checks, writes, retries, replay and removal that need enhanced evidence to a capable worker.
  Reject changed scope before a write. Reuse a checked change only with its matching version and rendered
  answer fingerprint. The two visitor views must retain the approved elements and styling. Ordinary articles
  keep their original package, proof and version rules.

For rollback, clear the organisation list first. Keep compatible clients, backend readers and enough capable
workers for saved drafts, jobs, previous live versions and removal. If checks report a changed layout, compare
the connection generation, configuration, destination, method and saved look before retrying. Never strip the
pin or edit the change ledger. Exercise `website_adapter.tests.test_presentation` and
`website_adapter.tests.test_presentation_queue` alongside the existing database-backed job tests before rollout.

## Full article catalogue

This extension is off by default. Install the updated claim filter on every backend first. Enable
`CONTENT_FACTORY_ARTICLE_COMPONENTS_ENABLED=1` on both worker pools and check that each advertises
`quick-answers-1`, `article-components-1` and `article-native-1`. Once editor and worker support is
confirmed, set `ARTICLES_COMPONENTS_ORGANIZATIONS` to `automatic` for all full connections or to the
pilot organisation IDs for a limited rollout. Only this setting accepts the exact word `automatic`.
The separate Quick Answers allowlist still controls the original pilot.

The next full connect negotiates a trial. Enabling this setting never starts a connection, replaces
a saved method, grants writing rights or changes an existing draft. Collection still requires a
matching proof. Install readers for both native design versions before enabling new trials. Version 1
keeps the original table styling. Once version 2 can be issued, keep compatible readers in both pools
and the backend even if enrolment is later disabled.

Both lists use the same release variable names as their backend settings. Use `WebsiteConnection.organization_id`
(`Organization.pk`). Supply comma-separated ASCII decimal IDs from 1 through 9223372036854775807,
without signs or leading zeros. Company UUIDs cannot identify an organisation here. A malformed list
fails release validation and, if already set directly on a host, enrols nobody.
An empty GitHub variable leaves the host setting in place. To stop
enrolling sites, set the relevant variable to `disabled` and verify the next release. This keeps
existing bindings readable.

1. The backend offers `quick_answers: true` and `article_components: true` together only on a full
   connect with all three capabilities and an eligible organisation. An older worker can still connect a
   new website normally, with the Quick Answers trial when separately enabled. A paused session that
   already used the native reader must resume on a compatible worker. A partial setup or look refresh
   cannot enrol a site.
2. A successful native trial returns `method.capabilities` in the order
   `["quick-answers-1", "article-components-1", "article-native-1"]`. The method's
   `quick_answers.native` holds the source fingerprint and bounded measurements of the site's design.
   The backend checks these against [the design contract](../founder_articles/native_design.py) and
   recomputes all 46 entries of [the catalogue](../founder_articles/component_spec.py). Both
   `quick_answers_proof` and `article_components_proof` must identify the entire method and confirm
   phone and computer checks against the prepared site. If the full trial fails the worker can separately
   prove the original Quick Answers method. An incomplete proof leaves the ordinary program available.
3. The existing `article-components-1` presentation schema still permits 1–256 nodes and at most
   65,536 bytes of JSON. The backend checks the saved method, destination and exact reviewed version
   again at delivery. Previously saved one- and two-capability methods keep their existing routing.
   A native program may call `article.styled` or `article.elements` even for a plain article. The backend
   therefore keeps the program's reader requirement in the setup facts independently of its design
   proof. Refreshing a changed look can invalidate a proof while retaining the same program.
4. For a batch, the queue considers every article, previous version, pending change and active program.
   The worker returns the exact version and visitor fingerprint in `check.presentation` and `check.answers`.
   The backend alone records `checked.presentation_schema` and `checked.presentation_native` on the
   existing change. The job remembers its strongest requirement through retries, including after
   removing the last live change. A retired program or an edit that drops every component cannot send
   a previous native version to an incompatible worker. Keeping articles when disconnecting still
   requires no rendering.

To stop new enrolments set the catalogue release variable to `disabled` and deploy. Keep all three capabilities available for existing
reviews, retries, live checks and removals. If an enhanced job stays queued, check the worker capabilities
before investigating the lease. Do not clear evidence or change saved versions.

## Private Articles directory review (v1)

This opt-in contract starts after website selection. The older behaviour above
continues for unenrolled websites. No new model or migration is required.

Enable compatible Content Factory workers first with
`CONTENT_FACTORY_DIRECTORY_V1_ENABLED=1`. Confirm they advertise `directory_v1`
and can still process pre-existing work. Drain legacy publications first. Check
unfinished jobs, outstanding changes, open GitHub proposals and host status.
A setup-only publication already merged on its original branch may still be
waiting for the founder to publish at their host. For this case, deploy workers
with the read-only `there_again` observer before enabling both flags. The queue
requires one matching active setup, a matching sender receipt and public URL,
and saved text to look for. It never replays the original sender or grants a
write token. Leave the original host instructions in place. Once the founder
publishes there, the next hourly check or founder visit can complete the job.
A timeout or incomplete observation keeps the same receipt and instructions.
A changed target or incomplete proof requires staff to check the original
release. Do not requeue delivery. Only a confirmed public sighting updates
the historical timestamp. It grants no design approval or v1 verification.
Further publication requires a fresh private review.
Reconcile any external effects before enrolling that site. For a pilot, leave
global enrolment off and set `ARTICLES_DIRECTORY_ORGANIZATIONS` to the
comma-separated numeric organization IDs. Use `disabled` to stop new pilot
admissions. Legacy leases have no review authority on a protected site.
A job that may have opened a proposal is held for staff, and any confirmed
branch changes remain recorded for reconciliation. There is no automatic
conversion to an accepted design or retry under a different actor.
Turn on `ARTICLES_DIRECTORY_V1_ENABLED`
only after those workers and both clients are ready. An existing connection
without matching evidence needs a fresh private check. A ready method, imported
article or prior branch change cannot grant acceptance. The independent
`ARTICLES_DIRECTORY_EMPTY_ENABLED` permits a new empty page only after its
own preview. Both switches default off. To pause public writes, set
`ARTICLES_DIRECTORY_WRITES_PAUSED=true` on all API instances. This preserves
evidence, drafts, private reads and visitor checks. Turning off enrolment
cannot downgrade an enrolled website. Reconcile open changes before resuming.

### Interrupted releases and changed access

The server checks the accepting manager, the manager who confirmed an
uncertain destination, and the current publisher before authorising new
writes. If a manager leaves, another current manager can review the same
private evidence. Reconnects and transfers require a fresh destination check.
A reconnect may replace a publication that is already merged and only waits
for its host to show the page. One that is not in the branch yet comes first.
Existing drafts and the branch ledger stay intact. Withdrawal of the reviewed
page or article retires that release. Historical observations alone cannot
promote the current destination to verified.

An interrupted delivery can leave a submitted change at GitHub. If writing
is paused or access to publish has changed, a compatible worker can receive
the same sealed release with top-level `reconcileOnly: true` and its saved
provider checkpoint. This requires the same connected repository and target.
The lease remains read-only even when the pause ends. An open request keeps
its GitHub link, and records already merged can be reconciled on the original
rows. No other branch record or website configuration can change on this
lease. If the installation itself is unavailable, restore access and review
the old request before proceeding. A visitor-only retry never edits branch
records or repeats delivery. A feed or sitemap must advertise the real
article for an article release, or the listing for an empty launch.

### Client contract

For jointly enrolled sites, request `website/?github=1&directory=1` with
the selected company. `githubDestination` holds the GitHub comparison and
`githubAccess.targetRevision` identifies the selected destination. A versioned
`directory` holds the design and publication review. Use its `revision`,
also returned as `directoryRevision`, when approving that design. The two
reviews are independent. Check website management and directory publication
permissions separately. A publisher may have no management access.

Under `/api/v1/my-startup/`, request `?directory=1` on `website/`,
`publishing/` and `journey/`. Old reads retain their original shape. A
directory appears only for a selected, protected website. A journey returns
its unsigned summary and a distinct ETag. Website and Publishing include
the current selection, comparison, candidate IDs, status, changes, review,
private previews, public observations and a list of allowed actions.
Publishing's existing article filter scopes its real previews. Fetch again
on account changes, return from background, refusals and completed actions.

Website and Publishing include `directory.access`. The role flags
`canManage` and `canPublish` reflect the current user's grants even when
work is paused. The optional explanation in `blocker` is an empty string,
`preparing`, `needs_us`, `disconnecting`, `removing`, `disconnected`, `publishing`, `verification`,
`paused` or `checking`. For example, `checking` can prevent another
article preview while a publisher can still publish a different approved
version. Use these fields to explain missing actions. Only `actions` can
offer an operation. A missing action alone never proves a lack of permission.
When `progress.phase=needs_founder`, show the website question and available
choices even if the design is still being prepared.
`disconnected` also covers a GitHub sign-in that ended and that GitHub doesn't
renew. Offer the sign-in then. Nobody at MLAI can help.
Show `progress.words` when it is there. It is one sentence for the founder.

A page that the worker couldn't finish reads as `review.state=superseded` with
`recheck` and its sentence in `progress.words`. With two or more lists to choose
from it reads as `decision_needed` with `select`. `githubAccess` says the same:
its action is `recheck` for an unfinished page, and for a choice
`githubDestination.comparison` passes on a match of the two websites. Apps from
before the sentence open the articles page only after a comparison, and would
have nothing to press. `select` can also be offered
beside a finished page, for a founder who wants another of their lists. It is
absent while an article of ours is in their code, because that one would stay
at its older address. Every state has an action, except while MLAI works.
The unsigned journey summary includes no role flags, preview links or titles.

Use the server's offered action. `correct_source` is navigation only.
`preview_article` uses the existing article built-page POST. The
`current`, `sample`, `empty` and `real` variants each have their own
`previewId`, `revision`, `expiresAt` and per-target views at 390 and 1280.
Each available view can supply a signed image `url`, a built `page`, or
both. A link is good for two hours. For the first hour every read gives the
same links and the same `expiresAt`, so a screen that reads again keeps the
page that it shows and the place where its reader is. The next read renews
them, and those from before stay good for another hour. To load a page again
after it failed, mount it anew with the link that it has. An expired, revoked
or superseded link returns 410. Use only a real preview for the saved version
and date when publishing an article.

The private viewer sends `{source: "mlai-built", v: 1, ready: true}` to
the parent frame or the native `mlaiBuilt` handler when the page script
runs. A load event by itself can also indicate an expired link. If HTML is
unavailable, use the successfully loaded image of the same page and width.

Real preview and release `articles[]` include a `title` and, when available,
an author name in `byline` when the retained package matches the article ID,
version and day. A newer draft cannot rename an earlier release. Keep these
fields out of publication requests. The article selected with
`publishing/?directory=1&article=<id>` carries its current private title
in `articles[id].title` for the return to the draft.

When a prior public article has private edits, publication progress returns
`changed` with the proven earlier link. The journey keeps the saved draft as
the primary action (`review_draft`), so the founder can review their edits.
The public version remains separate in `liveVersion`. A partial
release can have an individually proven target with `state=verified`.
An unsupported positive observation is shown as `unknown`. Check the
matching role, address and article version before labelling that page
public. The complete release still requires every expected target.

When removing or disconnecting, show the server's current choices and
affected pages, including the title from the published version when known.
Keeping public pages stops future updates, while removal without disconnect
keeps the website connected. Both leave saved writing in MLAI. Send the
affected page count back with the chosen action so a change can be caught
before it takes effect.

Every decision and release requires `company_id`, `directoryRevision`
and `requestId`. Reuse the exact body after a transport failure. A saved
private decision returns 200, queued work returns 202, and conflicts return
409 with a fresh read and explanation. Access checks precede receipt replay.

* Website managers POST `website/directory/` with `action` set to
  `select` and an offered `candidateId`, `feedback` and a `note` up to
  1,000 characters, `retry_preview`, `recheck`, `confirm_destination`, or
  `accept` and the current sample `previewId`. A different site requires
  correction. An unknown site requires a recheck and exact deployment
  evidence before a manager can confirm it. Every newly connected design,
  including reuse, needs a private acceptance. This never publishes.
* Publishers POST `publishing/` with `intent`, `previewId` and `articles`.
  Use `with_article` plus `articlesPage` for pending setup and one article,
  `article` without a page ID for an established list, or explicit `empty`
  plus `articlesPage` and an empty article array for a new page alone.
  Include article ID, version, separate editor review where applicable,
  and the real preview's top-level `day`. A different request cannot add
  to or replace an existing release.
* A current publisher can POST `website/directory/` with `action=verify`
  and the offered `releaseId` to check already landed pages. A missing or
  partial observation is never a public success. Verification alone does
  not request a repository token or repeat publication.

### Queue and evidence

Joint jobs require a worker advertising both `github_v1` and `directory_v1`.
The shared `request.directory_v1` plan has `githubV1` and `directoryV1` set to
true. On publication, `githubRevision` binds the comparison and `revision`
binds the approved design. The worker echoes `targetRevision` and `revision`
as `target_revision` and `directory_revision` when requesting write access.
Grant validity, publication authority, both reviews and the saved article
version are rechecked before issuing write access.

The private `WebsiteSetup.facts._directory_v1` key belongs to the server.
It stores proposal and release references, bounded receipts and the private
decision. Worker submissions and claims exclude it. The queue binds
`request.directory_v1` to the connection generation, exact selection and
server design revision. Any changed authority, scope or unsupported lease
fails closed. The worker returns `result.directory` on connect and check,
and `result.directory.release` with visitor observations on publication.
A `recheck` or `retry_preview` with a saved page carries its
`proposal.setupId`. The worker then makes its pictures once more, without a
model, and prepares from the start only when that page no longer fits.
The release carries its exact intent and target evidence. The server
checks both ordinary and cache-bypassed views, the list, the article
version or empty state, and promised navigation and discovery before
promoting visitor evidence to the article registry. Branch presence alone
remains the removal ledger's separate `live` state.

Run `website_adapter.tests.test_directory`, `website_adapter.tests.test_directory_recovery`, the website adapter suite,
and `content_factory.tests_founder_journey_api` against an approved
disposable PostgreSQL database before rollout. These checks use simulated
provider and worker replies and do not prove a real host deployment.
