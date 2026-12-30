# A founder's article: written once, kept here, edited on its own page

`founder_articles` holds every article written on the new path, from the moment its draft is ready. Reading and changing it
needs nothing of the founder's website. A website that is broken, slow or not connected only means that the article shows on
a plain page. Publishing belongs to `website_adapter`, which asks `founder_articles.publishing` for the finished article.

| Table | One row for |
|---|---|
| `Article` | each run that wrote a draft: the article as it is now, as typed parts, and what is being made for it |
| `ArticleEdit` | each saved change, with the parts before and after. Rows are never altered: undo and redo are rows too |

An article outlives the run that wrote it. It goes when its founder deletes it, or with the startup, so that whoever has the
web address next doesn't read it (`founder_tools.services._purge_org_marketing_data`).

## From a request to a draft

- Every startup is on this path, and there is no other one.
- Such a run carries `run_request["saved_article"]` and never names a website. Content Factory writes it, and once it has a
  draft no later failure takes the draft away.
- A press on "Write an article" is one request, also when it says for the first time whom the article is for:
  `firstAudience: {description}`, 3 to 280 characters. The customer is saved and approved, and the article is written for them
  (`content_first_article.with_described_customer`). So nothing is lost when the founder closes the page right after it. With
  400 `invalid_audience` the sentence has to be typed again, and 403 `audience_by_owner` says that only the founder adds a
  customer.
- For a saved customer the press carries the plan, which the apps make by themselves (`editorialBrief`). It can be older than
  the customer: one who was changed since is taken as they are now. A customer from the editor who needs a next step and has
  none for this country may go without one from this press on, because the page said that the article ends without an offer
  (`content_first_article.with_current_plan`). Only a person's press does that. An AI app is refused, as before.
- Every refusal of a press has a `reason`, and `founder_article_errors` has the words for each reason. Everybody on the team
  reads them. A new refusal needs a line there, or people read "Check your saved progress". Phones know only the first
  article's older reasons: `exactly` beside it is a finer one, for the words alone.
- A topic is written about once. `topic_coverage` knows the topics that the startup has an article about, also by the words
  that the article was asked for with, because the writer often gives it other ones. It also knows those of the articles that
  are at work (`runs.being_written`). The pages don't offer them, and a press on one is refused with `topic_written` or
  `topic_at_work`. A topic is free again as soon as the points of its order are back (`unwritten.paid_back`), or its draft was
  deleted. An order that is sent again after a lost answer goes on with its own article.
- What a founder is shown names each topic once (`topic_coverage.each_topic_once`): "kayak hire Sydney" and "kayaks for hire in
  Sydney" are one article. A location, direction or audience in the keyword distinguishes choices even if their generated
  headlines match. The first-article card shows the keywords for those choices. A press is looked up among all eligible
  IDs, so a list from before still works.
- The writer gives two articles the same web address now and then. In `WrittenArticle`, where a startup has each address
  once, the later one takes the next that is free, as it does on the website. This older table never holds up a finished
  article: one that gets no row here is written down when it is published.
- Whoever is on a startup's team may have an article written for it, whoever made the startup. There are two kinds of teams:
  a shared startup, where everybody has the same rights (`founder_tools.membership`), and the older list of invited people,
  who need the right to spend the startup's points (`founder_tools.startup_team`). Everything that asks whether somebody may
  start an article has to ask through both: the press, the outbox that sends it on, and the writer before its first step.
- The first article of a new startup is free (`first_article_entitlement`), and only our own answer counts for that:
  `articleCapabilities.prices.article` and `companyBilling.articlePoints` both say 0 then, and a press for which an app had the
  full price confirmed gets the free one all the same. In a shared startup it is for whoever presses. Who was only invited to
  an older one pays from the startup's points, and the free one stays its founder's. When the free one is gone between the
  look and the press, the press is refused with the price. An article is never started without either: content-factory turns
  such an order down (402).
- `ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE` asks a founder to connect a website before the first article. A website
  on the new path counts from the moment it is connected: the article is written while the website is prepared
  (`website.connected`). A startup without a website can be added all the same (`founder_tools.one_field_start`), and its home
  asks for the website first.
- `ARTICLES_REQUIRE_CONNECTED_WEBSITE` asks the same before every article, also one paid with points (the owner's rule of
  9 November 2026). It is off until the newest apps offer no article then. `start_article_generation` asks
  `content_first_article.require_website` before anything is charged, and answers 409 `website_not_connected` with the words of
  `website_adapter.before_writing`. With both rules enabled, an active, connected website from before the new setup
  counts for the first article as well as later ones. Its owner still has to prepare it before previewing a build or
  publishing. With only the first-article rule enabled, the existing preparation step stays in place.
- For a few websites we find out only while we get them ready that they take no articles. An article that was ordered in that
  time keeps its draft, and its points or the free article go back within a minute (`nowhere.py`). The home says so. That
  holds for the first try at a startup's website: who tries again knows.
- `runs.collect` runs every minute. It fetches each finished draft once, keeps it, and brings in changes that founders asked
  for before they left. A kept draft counts as delivered everywhere: for refunds, for the free first article and for retries.
- The founder gets one notice, by email and as a chat message, once the article can be opened
  (`founder_notification_outbox`). No switch turns it off. An article that was ordered in a letter of the daily research is
  told where that letter went.
- Screens that are too old for the article's page get 409 with `code: "update_app"` and one sentence that asks to update the
  app (`content_factory.older_pages`), until 1 July 2027.

### An article that can't be written

`unwritten.py` alone decides what becomes of a run that stopped by itself. One that was cancelled settles its points in
`reconciliation.py`.

- A stopped run counts as being written as long as MLAI may try it again by itself: until the engine of
  `failure_policy_engine` gives it up, or until an hour after the last planned try. For founders whose runs are never tried
  again it is ten minutes.
- A try ends at once when content-factory says for good that a run can't go on (`FINAL_REFUSALS` there). When it never takes a
  try, the hour begins with the first time it was asked.
- While our search service or the model is away (`DATAFORSEO_UNAVAILABLE`, `OPENAI_UNAVAILABLE`), an article waits and is tried
  again for up to a day. The line that it stands at says so (`progress.py`). The number that the search service answers with is
  in the message to staff (`provider_code`). When our account there has no money left, that message says which one to top up;
  the waiting articles go on by themselves then. A research that failed isn't tried again: its points come back at once, and
  the founder starts a new one.
- Then content-factory is asked once more. Only its `no_draft` closes the run. Half a draft is kept like a whole one.
- Closing is for good and happens in the minute sweep, never while somebody looks. The points or the free article go back,
  the topic is free again, and the founder gets one letter that names the article. The status of the run stays as it is.
- `last_word` is what a founder reads then, in every app, in the letter and in the chat: why there is no article, what became
  of the points, and the way on. The topic is only given up when it was at fault ("Try another topic"), otherwise the same one
  can be ordered again ("Try again"). While `ARTICLES_REQUIRE_CONNECTED_WEBSITE` keeps every article waiting for a website, the
  founder's card leads there instead. A run says it as `lastWord: {headline, body, button, runId}`. In a founder's journey it
  has no `state`, because the phone app writes "Done" above a step that is `done`. `next.runId`, like that `runId`, names the
  article that can be ordered again: without one there is nothing to go back to. What was ordered is in
  `draftArticles[].order` of the bootstrap (topic, reader, author and plan), and the apps fill it in. It is there once the
  article is over, because its topic isn't in `topicCandidates` before that: an app whose list names the article without an
  `order` reads the list anew. Nothing is ordered before the founder presses with the price in sight. The card of a free
  first article leads with the topic of the one that failed, also when it was an idea of the founder's own, and has a topic
  that was at fault last.
- While points are on their way back, `pollAfterMs` is five seconds. That line is what a founder waits for then.
- A start that content-factory turned down (`dispatch_rejected`) ends the same way. The sweep of `reconciliation.py` asks about
  a start that hasn't reported after a minute, because content-factory doesn't say it by itself.
- A founder's Stop counts from the press on. When content-factory confirms it at once, its receipt settles the points the
  older way (`article_cancellation_v1`), and an article that was finished by then keeps them. When it gives no word, because
  it is away or its answer to the order got lost, the server decides alone (`stop_alone`): the points or the free article go
  back within the minute, except a free article that was being written. That holds when content-factory says later that it
  had finished, because the founder never sees that draft.
- Nothing starts a stopped run again: not the late answer to its order, not the worker's first report. The order isn't sent
  again either. `runs.collect` tells content-factory of the stop as soon as it can be reached, because it writes on until then.
- A stop sends no letter. The article's page says that its founder stopped it and what became of the points
  (`after_their_stop`), and the home page goes on with the next step.

### Articles from before

Until 25 December 2026 there was an older way to write and publish an article. Every draft of it was moved here then. An
article that was on a website by that day, or in a pull request, is a row in the older table (`WrittenArticle`) only: the lists
show it, with the way to the page or the pull request, and it can't be changed here. A run without
`run_request["saved_article"]` is history. Nobody asks the writer about it any more (`vibe_marketing_workflows.is_living`).

## The page

The server draws every part, at first and after each change, so what a founder sees is what is stored. The page is a
document of its own in a sealed frame: it runs our one script (`page.js`), can call nothing, and talks to the app around it
through messages. The app passes each request on with the founder's own sign-in.

A website can keep its menu at the top of the screen. When that has no background, because a script of the website would
give it one, it would lie over the words, so it scrolls away with the page (`menus.js`, also on the built pages below).

| Address, below `/api/v1/my-startup/` | |
|---|---|
| `GET articles` | every article of the startup, newest first, and `canDelete` |
| `GET articles/<id>` | one article: `page` (`url`, a path on this server that works for 15 minutes, and `key`), `notice` (why the page doesn't look like their website, or nothing), `notes`, `number`, `undo`, `redo`, `working`, `failed`, `version`, `notReady` (why Publish waits: a change is being made, there is nothing to read in it, or places still need a look), `canDelete`, `canOpenBuilt` (there is a website to see it on) |
| `GET articles/<id>/copy` | the saved article as `html` and Markdown `text`, plus its exact `version` |
| `DELETE articles/<id>` | 204, or 409 with `detail` while the website has it. Only the owner may |
| `POST articles/<id>/page/<verb>` | what the page asks for: `edits`, `undo`, `redo`, `latest`, `change`, `picture` (made for them, or their own) |
| `POST articles/<id>/prepare` | the founder stopped typing: a connected website starts to build and check the real page |
| `GET article-page/<token>/` | the page itself. Its address is the permission |
| `POST articles/<id>/built` | request a private preview of the saved article. Send the editor's `version` to reject a conflicting save with 409 before any work starts. Older clients can omit it |
| `GET articles/<id>/built` | the same, and nothing is started |
| `GET built-page/<token>/` | one page of it. Its address is the permission |

A run on this path gives `article: {id, title}`, or `null` while its draft is on its way. Until then it shows as being
written, and `writing` holds six lines on how far that is (`progress.py`), each `Done`, `Now` or `Up next`. All articles share
a few places at content-factory: when one has waited for a place for two minutes between two steps, the line that it stands
at says so. In a founder's journey the same lines are `article.progress`, and `url` of the step to review the draft is the
address of the article in the apps.

`body` of the journey also says how long an article usually takes in all, and so does `etaSeconds`, which the phone app writes
out itself. It is the time by which three of the newest four could be read (`progress.usual_minutes`: the last 20 articles of
all startups, at least five of them within 30 days, worked out once an hour). One that took three hours or more isn't
counted: something held it up, or it is a draft from before the editor, which has the day of its last change. The number
stays away once an article is over it, and while something holds the article up.

For every website, `websiteStatus` says that no older setup step is left (`website.no_older_steps`), also for one that still
waits for the press that brings it to the new path. Without it the apps put "Check your website" before the founder's article,
and some founders can't start one. `notice` tells them about that press.

**From the page to the app:** `{source: "mlai-article", v: 1, key, type}`, with `type`

- `ready`
- `state`: `number, saved, saving, trouble ("" or "waiting"), undo, redo, title, working, notes, version, notReady`, and
  `notice` when the page knows better than the answer that opened it why it doesn't look like their website
- `ask`: `id, verb, body`. The app posts `body` to `page/<verb>` and answers.

**From the app to the page:** `{source: "mlai-app", key, type}`, with `type`

- `answer`: `id, status, body`. `status` is 0 when nothing came back, and the page tries again. So it does after a 401.
- `undo`, `redo`, `save` (send what is typed now), `check` (go to the next place that needs a look)
- `show`: `part`, the part to go to
- `look`: `appearance`, `"kindness"` for square corners, and `notice`, true from an app that shows the `notice` of `state`

A frame checks `event.source` and `key`. The phone app receives the same messages through the handler `mlaiArticle`.

**What a founder pastes** (`pasting.js`) keeps what it was: headings, lists, quotes and tables become parts of the article, with
bold, italic, code, links and line breaks, and nothing else of its look. That holds for what Google Docs, Word, Notion, Excel,
an e-mail or a website puts on the clipboard, and for plain text with the signs of Markdown, which ChatGPT copies. The first
words go on where the caret stands, and the words behind it follow the last ones. In a list, a quote or an answer every line
becomes one of its lines, and a heading or a cell of a table takes the words alone. So does the title, with only the first line of
a whole article: the others become the beginning of what stands below it. No word is left out: a sign or a number that makes no
list stays in the text, and so does a table with more than 12 columns, row by row. Only pictures in it are, and the page says so
(`picturesAmong`). What is too long for one line, such as a title of more than 300 characters, is refused with a sentence, never cut
(`whole_line`).
A PDF gives every line as it stands on its page, and `goesOn` finds the ones that belong together. A link within the founder's
website has this server's address in front when it is copied here, and loses it again (`withoutThisPage`).

**Several lines can come without a `paste`**, all at once. The keyboard of an Android phone has a clipboard of its own and sends
what it holds as if it was typed. That is read in the same way (`asPasted`). On other devices such lines come from somebody who
speaks, and they stay as the browser puts them in, as lines of one paragraph: an iPhone corrects what it wrote only where it
finds the same text again before the caret. Safari asks for a new paragraph between them, and that is no press on Enter (`several`).

**Several parts at once.** A browser selects words within one place only, and every paragraph is a place of its own. So whoever
draws the mouse on into another part chooses whole parts, and so does Shift with a press, or with the up and down keys at the
edge of a part. Ctrl or Cmd with A selects the words of one place, and pressed again the whole body. Delete takes the chosen
parts out, what is typed or pasted comes in their place, what is copied or cut can be pasted again, and the tools above them
move them together. Taking them out is one step back, and what comes in their place is the next one. On a phone nothing changes.

**An article with nothing in it** keeps one empty paragraph to write in (`leaveRoom`). It is saved once it has words.

**A browser that translates pages** leaves the words alone that can be edited (`translate="no"`). What it changes would be
saved as the founder's own.

**An e-mail address** stays as the founder wrote it. Cloudflare stands before this server and replaces every address in a page
by a piece of its own, unless the answer says `no-transform`. That also stops it from packing the answer, so these pages are
packed here. In what an app sends back, a piece that was replaced before becomes the address again (`inline.with_addresses`).

**A picture that could not be made** keeps its place in the article: its `url` is empty and `asked` says what belongs there.
The page shows a grey box, and the founder makes the picture at no cost, uses one of their own, or leaves it out. Until then
it is one of the `notes`. Only the founder sees that place: it is left out of what is copied, published or given to an agent.

**A picture the founder has** (`own_picture.py`) comes with the verb `picture`: `{press, number, part, own: {name, data}}`, and
`add` when it gets a new place after `part`. `data` is a data address. "Use your own" stands beside "Make the picture", and a
picture can be pasted or dropped. It costs no points. The page makes it smaller before it is sent, and smaller again when the
connection is slow, so the browser has to be able to open it. Photos from an iPhone (HEIC) open only in Safari and in the apps
for Mac and iPhone. Elsewhere the page says how to make a JPG of one. The server reads a picture once more and writes it anew,
without where and when a photo was taken: at most 1,600 pixels wide and 400 KB. All pictures of an article together weigh 4.5 MB
at most, because they travel to the founder's repository in one change of their website, and that holds 6 MB. What doesn't fit
is refused with 409 and a sentence.

**A new picture** is fetched before the page shows it, and what the founder reads or types stays where it is on the screen. The
page holds that place itself (`stayPut`), because Safari, and with it the Mac and iPhone apps, does nothing of that kind.

**A change asked for in words** is made in content-factory (`POST /api/article-changes`). It gets the part, a few parts around
it, the title and the description, and nothing about the website. `result.parts` is what goes in the place of that part, in the
format of the document but without ids: another kind of part, several, or none. The first of the same kind keeps the id, so its
notes stay with it. The title and the description come back as one line. When nothing can be changed, `reason` tells the founder
which fact is missing, or which button does what they asked for.

**A save** names what it changes and carries a `press` of its own, so sending it twice saves it once. It is refused only when
somebody else changed the same parts since `number`. The answer then holds the article as it is, and nothing typed is lost.
Saves, undo and redo go to the server one after the other, in the order in which the founder made them. What is typed without a
pause is one save, however slow the server is, so that one Undo takes it back. Whoever never pauses is saved every ten seconds.
After an outage many changes travel together. When one of them can't be kept, such as a title that is too long, the page says so
and sends them again, those of each moment by themselves. So only what was typed or pasted with that one is lost. The words of
a place are taken the moment the caret leaves it, so two places never share a moment.

**Undo and redo** show at once: the page remembers every state it has seen on this visit, and the server follows. What the
founder did before this visit is known to the server only, so the page says "Undoing…" until the answer is there. The page
draws only what differs, in its place, and never moves the words the founder is reading, unless the change is out of sight.
`around` in what the page starts with, and in every answer, holds what stands outside the text (title, main picture, author).

**The day** that an article carries on its website is `day` in what the page starts with (`website.live_since`). An article
that isn't online shows today, because that is what it would get.

## The look of a website

`WebsiteSetup.look` is a finished test article on the founder's website: gzip JSON
`{"v": 1, "page": html, "blocks": {name: example}}`, at most 8 MB. Words are swapped for markers (`%%MLAI:TITLE%%`), and
`blocks` has one example for each kind of part. `look.py` lists the names and the markers each needs. An example that can't
be used is left out and the plain tag takes its place. A missing or damaged look gives the plain page. content-factory makes
it, in `backend/page_look`, when a website is connected and again when its design has changed.

In `page`, `%%MLAI:BODY%%` stands once, and these as often as the website shows them:

- `TITLE`, `DESCRIPTION`, `MAIN-PICTURE`, `MAIN-PICTURE-ALT`, `AUTHOR-NAME`, `AUTHOR-ROLE`, `AUTHOR-BIO`, `AUTHOR-PICTURE`,
  `AUTHOR-INITIALS`, `TOPIC` (the first one)
- `MINUTES-200`: how long the article takes to read at 200 words a minute, which is the pace of that website

What only some articles have stands between `<!--mlai:if NAME-->` and `<!--mlai:end-->`, also inside each other: `main-picture`,
`author`, `author-role`, `author-bio`, `author-picture`, `description`, `topic`. Two of them repeat:

- `topics` once for each topic. `topics-more` inside it is what the website puts between two of them.
- `contents` once for each heading, with `ANCHOR`, `WORDS` and `COUNT`. `contents-list` inside it holds the smaller headings
  below that one, and `contents-small` in there is one of them. The page draws the lists again after each change.

A tag with `data-mlai-date` shows the day of reading, written the way the website writes a date.

**Another design.** A founder may change how their website looks at any time, and nobody tells us. So `website.renew_look` has
a worker see whether they did: when an article is asked for, when its draft is kept, and when somebody opens its page or comes
back to it, from another tab, app or window. The next page that is opened has the new design. One that is open changes in its
place:

- What a page starts with and every answer name the `look` that they are drawn in. `renewing` is true while nobody knows yet
  whether there is another one. For that long the page asks again every eight seconds, for about five minutes.
- `latest` always says which `look` the page has on, and with `dress` that it can change now. When the website has another one,
  the answer is `page`, all of it in the new design, and `fresh`, an empty part of each kind. The page can change when nobody is
  typing, choosing or scrolling. The words, undo and the place where the founder is reading stay as they are.
- Until then the page draws nothing in the other design. What changed meanwhile is there once it has put that on.
- A plain page can become their website too. It names an empty `look`, and `renewing` is true for as long as the website is
  being prepared. That can take half an hour, so the page asks every twenty seconds after the first five minutes, for about an
  hour. `notice` in the answer is what the app says above the page now, and it is empty once the page looks like their website.
- An app that never takes back why the page is plain doesn't say `notice` in `look`. There a plain page stays as it is until it
  is opened again.

## The built website

Both built responses identify the current saved `version` and the displayed
`builtVersion` (empty when no pages are available). Require `newest` and a
match to the editor's saved version before using a preview to review a change.
If the version returned by Copy differs from the editor's version, refresh
the saved article before copying.

The page above is quick and can be edited, but it is a drawing. What a visitor will find is the founder's own website with
the article on it, and their website builds that. A worker does it for each finished article, checks the result, and saves
the pages while they are open: the article, and the articles page that lists it, on a computer and on a phone. They are kept
in our private storage, for the people of that startup only (`built.py`). Nothing of it is online anywhere.

- Every article is built once when it is finished, also when places in it still need a look. After that when its founder
  stops typing or leaves (`prepare`), and when somebody opens the preview (`POST built`). A version that was built isn't
  built again. A press on Publish keeps the pages that it puts online as well, also when a check before it had stopped.
- The answer: `state` is `building`, `waiting` (something is in the way), `ready`, or `none`. `words` is one sentence to
  show, and `step` is what is happening. `pages` has one row for each page: `name` (`article`, `articles` or `home`), `text`,
  `place` (its path on the website), and the addresses `computer` and `phone`. `builtAt` says when, and `link` where a
  visitor found the article.
- `words` says about how many minutes a preview still waits behind other websites, or how many hours when today's money for
  websites is spent (`WEBSITE_ADAPTER_DAILY_USD`). After a press on Publish it says that the article goes online, and
  `newest` stays true: the pages are the article as it is.
- While a newer version is being built, `pages` holds the one from before, and `newest` is false. Ask again after
  `pollAfterMs`, and not at all when that is 0. An address stays the same for three hours, so a screen that asks again
  doesn't load the page again.
- An address works for six hours, and only while the person may see the startup. After that the answer is 410.
- Such a page runs nothing of the website. Its one script is ours (`built.js`). It tells the app `{source: "mlai-built", v: 1}`
  with `show`, the `place` of another of these pages, or with `open`, an address for the browser. The phone app hears it
  through the handler `mlaiBuilt`.
- A page for a computer is 1,280 pixels wide, and says so to a phone, which then shows all of it smaller.

## A founder's own AI agent

The article tools of the MLAI connector (`content_factory.mcp_operations`) work on these articles too, through `agents.py`:

- `list_articles` has each article once, with the title it has now. `publishing` says where it stands on the website.
- `get_article_draft` gives the whole article as Markdown and every text of it as a field. A field's `id` is the part, and
  the place in it when it has more than one: `p1a2b3c4d5e.items.2`. Paragraphs, headings, lines and cells are Markdown. Titles,
  picture descriptions, buttons, sources and code are plain.
- `revise_article_draft` saves its edits, all or none, as one change that the founder can undo. A field whose text is no
  longer `originalValue` refuses the request. `expectedRevision` is not needed for that, so an edit of another field is no
  reason to refuse. A blank line makes a new paragraph, and an empty value takes a line or a paragraph out.
- `prepare_article_publication` says where an article stands on the website. Publishing is the founder's own press: there is
  no tool for it.

A connection for private drafts only never reaches an article that has been published.

## Tests

- `founder_articles.tests.test_words`, `test_document` and `test_page` need no database.
- `founder_articles.tests.test_store`, `test_runs`, `test_unwritten`, `test_agents` and `test_built` need PostgreSQL.
  `test_unwritten` runs with the switch values that founders have today.

## Quick Answers pilot

`ARTICLES_QUICK_ANSWERS_ORGANIZATIONS` is a comma-separated list of numeric organisation IDs. The default is empty.
Only enrolled collectors ask the writer for `?composition=article-roles-1`. The optional `composition` points
at the opening H2, two to four distinct H3 questions and one to six paragraphs per answer by final part ID.
The heading text and the FAQ do not trigger a match. The writer still owns all the words.

On the first save, `quick_answers.for_draft` checks the current organisation, [website method](website-adapter.md#quick-answers-pilot),
saved look, editable tags, part order and Markdown spans. It stores a server-owned `_quick_answers` binding in
`Article.document` together with the article. Old drafts and repeat collections keep their first document.
A missing hint, unsupported site, wrapper holding the edit handle or failed lookup leaves an ordinary draft.
The website and draft both use existing JSON fields. No schema change or backfill is needed.

The editor and publication package resolve the same parts. Ordinary text edits keep their layout. Breaking
the group removes the treatment, and an exact Undo restores it. Copy and Markdown still come from the parts.
A private pin survives an invalid group so a layout change still requires review. A compatible editor frame
returns `layout`, `variant`, `treatment` and a signed `review` reference. The client forwards the reference
only after the matching saved frame has painted. A new layout invalidates a pending press even if Undo returns
to the first layout. A reference binds organisation, article, user, edit number, layout and delivery version
for 15 minutes. Existing notes, image readiness and publication permissions still apply.

A stale reference needs a fresh editor view. A changed destination, method or saved design blocks enhanced
publication even after reopening. Editing and copying remain available. There is no automatic rebind in this
pilot. Turning off enrolment does not make already bound drafts publishable by older clients or workers.
See `founder_articles.tests.test_quick_answers` for the first-save, editor, version and approval checks.

## Full article catalogue

`ARTICLES_COMPONENTS_ORGANIZATIONS` defaults to off. Set it to `automatic` for new full connections or use a [list of numeric organisation IDs](website-adapter.md#full-article-catalogue) to limit enrolment. A current proved method
is required before collection can request `article-roles-2`. A site with only the Quick Answers proof gets
the v1 contract. Missing proof or a failed lookup uses ordinary collection. Existing articles keep their
first saved document. The full method stores a 46-entry `article_components` catalogue in `WebsiteSetup.method`.

With the additional `article-native-1` capability the proved method also stores a source fingerprint,
paper and ink colours, and bounded measurements from the application's styles and built page. A role
uses its closest site example (for instance, an existing FAQ or callout). Only normalised data crosses
the boundary. Both services derive the same longhand styles, including list items, cells and nested
links. The proof binds these choices to the saved program. A changed design requires a new proof.
Source files, class names, arbitrary declarations and scripts never enter the article binding.

The catalogue has 34 styled body roles, 11 site-owned slots and one inline citation role. Older saved
methods and drafts still use their original renderer. The native capability is required for jobs that
carry the new design, including removal. Existing enrolment and publication rules still apply. There
is no migration, automatic rewrite of old articles or automatic enrolment of connected sites.

The new hint partitions the writer's final part IDs in order. The backend checks the partition and uses
the existing private binding field with schema `article-components-1`. It contains no copied article text.
Header, byline, metadata, navigation, hero and footer stay in established site slots. Inline citations stay
with their words. Captions retain their picture handle. No extra markup is generated for unavailable slots.
Each styled block is tied to an exact Markdown range. Multiple elements of the same part, such as the
question and paragraphs of an FAQ, have independent occurrence indices in the editor.

A captured scrolling container keeps its editing handle while the table within it receives the table style.
A combined figure and caption keep one editing handle. Their styles apply to the figure and its editable
figcaption independently. Ambiguous or incomplete examples keep their original rendering. These mappings
affect the editor only. The Markdown and matching delivery ranges stay unchanged. Before returning a review,
the editor checks the actual visible reading elements, including any styled list items or table cells.

Moved, incomplete or incompatible groups revert to their original parts. A changed claim, quotation or
source loses the corresponding evidence-dependent treatment. A missing answer or missing visual alternative
also drops only the affected treatment. Exact Undo restores the original mapping. Signed review is required
even when an edited binding now renders as ordinary prose. Recheck the [website agreement](website-adapter.md)
before enabling publication. Keep the two copies of `component_spec.py` in sync. Version incompatible changes
and retain readers for all live and pinned versions.

Tests in `founder_articles.tests.test_components` cover the negotiation, canonical copy, article fields,
role eligibility, edit and Undo, evidence changes, ordinary output, approval and missing assets.
