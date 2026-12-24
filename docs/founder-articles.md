# A founder's article: written once, kept here, edited on its own page

`founder_articles` holds every article written on the new path, from the moment its draft is ready. Reading and changing it
needs nothing of the founder's website. A website that is broken, slow or not connected only means that the article shows on
a plain page. Publishing belongs to `website_adapter`, which asks `founder_articles.publishing` for the finished article.

| Table | One row for |
|---|---|
| `Article` | each run that wrote a draft: the article as it is now, as typed parts, and what is being made for it |
| `ArticleEdit` | each saved change, with the parts before and after. Rows are never altered: undo and redo are rows too |

## From a request to a draft

- A startup is on this path when its website has a `WebsiteSetup` row. Without a website, or with one whose older setup never
  got ready, it is when `WEBSITE_ADAPTER_NEW_CONNECTIONS` is open for the person who asks (`website_adapter.comes_here`).
  `founder_articles.website.writes_on_new_path` decides.
- Such a run carries `run_request["saved_article"]` and never names a website. Content Factory writes it, and once it has a
  draft no later failure takes the draft away.
- `ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE` asks a founder to connect a website before the first article. A website
  on the new path counts from the moment it is connected: the article is written while the website is prepared
  (`website.connected`).
- `runs.collect` runs every minute. It fetches each finished draft once, keeps it, and brings in changes that founders asked
  for before they left. A kept draft counts as delivered everywhere: for refunds, for the free first article and for retries.
- The founder gets one notice, by email and as a chat message, once the article can be opened
  (`founder_notification_outbox`). `ARTICLES_DRAFT_READY_NOTIFICATIONS_ENABLED` is only about drafts of the older path:
  these notices go out without it.
- Screens that are too old for the article's page get 409 with `code: "article_moved"` and the article's id.

### An article that can't be written

`unwritten.py` alone decides what becomes of a run that stopped. The older ways of giving points back leave these runs to it,
except the ones that were denied or cancelled.

- A stopped run counts as being written as long as MLAI may try it again by itself: until the engine of
  `failure_policy_engine` gives it up, or until an hour after the last planned try. For founders whose runs are never tried
  again it is ten minutes.
- Then content-factory is asked once more. Only its `no_draft` closes the run. Half a draft is kept like a whole one.
- Closing is for good and happens in the minute sweep, never while somebody looks. The points or the free article go back,
  the topic is free again, and the founder gets one letter that names the article. The status of the run stays as it is.
- An article that its founder stopped takes the older way of settling the points and sends no letter. Its page says that
  they stopped it and what became of the points (`after_their_stop`), and the home page goes on with their next step.

### Drafts from before

A startup whose website moves to the new path may have drafts of the older way, which can put nothing on such a website.
`older.py` gives each a page of its own, in the minute sweep: at once when one of the startup's runs has ended, and otherwise
within the hour.

- What moves is what the older lists show as a draft, each article once: the newest version whose words are there. A change
  that was asked for the older way is a run of its own, so an article is known by its first run, not by its topic.
- A draft waits while a change to it is being written, for a day at most. What is live, in an open pull request, deleted, or
  put online by the founder stays as it is.
- The run gets the mark of this path, so everything that leads to an article finds it: lists, letters, links and older apps.
  Its row in the older table (`WrittenArticle`) names the same run. Nobody is told again that the draft is ready.
- A draft that Content Factory has thrown away stays on the older page, where its words can still be copied.

## The page

The server draws every part, at first and after each change, so what a founder sees is what is stored. The page is a
document of its own in a sealed frame: it runs our one script (`page.js`), can call nothing, and talks to the app around it
through messages. The app passes each request on with the founder's own sign-in.

| Address, below `/api/v1/my-startup/` | |
|---|---|
| `GET articles` | every article of the startup, newest first, and `canDelete` |
| `GET articles/<id>` | one article: `page` (`url`, a path on this server that works for 15 minutes, and `key`), `notice` (why the page doesn't look like their website, or nothing), `notes`, `number`, `undo`, `redo`, `working`, `failed`, `version`, `notReady`, `canDelete` |
| `GET articles/<id>/copy` | the article for the clipboard: `html`, and `text` as Markdown |
| `DELETE articles/<id>` | 204, or 409 with `detail` while the website has it. Only the owner may |
| `POST articles/<id>/page/<verb>` | what the page asks for: `edits`, `undo`, `redo`, `latest`, `change`, `picture` (made for them, or their own) |
| `POST articles/<id>/prepare` | the founder stopped typing: a connected website starts to build and check the real page |
| `GET article-page/<token>/` | the page itself. Its address is the permission |

A run on this path gives `article: {id, title}`, or `null` while its draft is on its way. Until then it shows as being
written, and `writing` holds six lines on how far that is (`progress.py`), each `Done`, `Now` or `Up next`. In a founder's
journey the same lines are `article.progress`, and `url` of the step to review the draft is the address of the article in
the apps.

For a website on the new path, `websiteStatus` says that no older setup step is left (`website.no_older_steps`). Without it
the apps put "Check your website" before the founder's article.

**From the page to the app:** `{source: "mlai-article", v: 1, key, type}`, with `type`

- `ready`
- `state`: `number, saved, saving, trouble ("" or "waiting"), undo, redo, title, working, notes, version, notReady`
- `ask`: `id, verb, body`. The app posts `body` to `page/<verb>` and answers.

**From the app to the page:** `{source: "mlai-app", key, type}`, with `type`

- `answer`: `id, status, body`. `status` is 0 when nothing came back, and the page tries again. So it does after a 401.
- `undo`, `redo`, `save` (send what is typed now), `check` (go to the next place that needs a look)
- `show`: `part`, the part to go to. `look`: `appearance`, `"kindness"` for square corners

A frame checks `event.source` and `key`. The phone app receives the same messages through the handler `mlaiArticle`.

**A picture that could not be made** keeps its place in the article: its `url` is empty and `asked` says what belongs there.
The page shows a grey box, and the founder makes the picture at no cost, uses one of their own, or leaves it out. Until then
it is one of the `notes`. Only the founder sees that place: it is left out of what is copied, published or given to an agent.

**A picture the founder has** (`own_picture.py`) comes with the verb `picture`: `{press, number, part, own: {name, data}}`, and
`add` when it gets a new place after `part`. `data` is a data address. "Use your own" stands beside "Make the picture", and a
picture can be pasted or dropped. It costs no points. The page makes it smaller before it is sent, and smaller again when the
connection is slow. The server reads it once more and writes it anew, without where and when a photo was taken: at most 1,600
pixels wide and 400 KB. All pictures of an article together weigh 4.5 MB at most, because they travel to the founder's
repository in one change of their website, and that holds 6 MB. What doesn't fit is refused with 409 and a sentence.

**A change asked for in words** is made in content-factory (`POST /api/article-changes`). It gets the part, a few parts around
it, the title and the description, and nothing about the website. `result.parts` is what goes in the place of that part, in the
format of the document but without ids: another kind of part, several, or none. The first of the same kind keeps the id, so its
notes stay with it. The title and the description come back as one line. When nothing can be changed, `reason` tells the founder
which fact is missing, or which button does what they asked for.

**A save** names what it changes and carries a `press` of its own, so sending it twice saves it once. It is refused only when
somebody else changed the same parts since `number`. The answer then holds the article as it is, and nothing typed is lost.
Saves, undo and redo go to the server one after the other, in the order in which the founder made them. What is typed without a
pause is one save, however slow the server is, so that one Undo takes it back. Whoever never pauses is saved every ten seconds.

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
- A plain page names no `look`. It stays plain until it is opened again, because the app around it says why it is plain.

## A founder's own AI agent

The article tools of the MLAI connector (`content_factory.mcp_operations`) work on these articles too, through `agents.py`:

- `list_articles` has each article once, with the title it has now. `publishing` says where it stands on the website.
- `get_article_draft` gives the whole article as Markdown and every text of it as a field. A field's `id` is the part, and
  the place in it when it has more than one: `p1a2b3c4d5e.items.2`. Paragraphs, headings, lines and cells are Markdown. Titles,
  picture descriptions, buttons, sources and code are plain.
- `revise_article_draft` saves its edits, all or none, as one change that the founder can undo. A field whose text is no
  longer `originalValue` refuses the request. `expectedRevision` is not needed for that, so an edit of another field is no
  reason to refuse. A blank line makes a new paragraph, and an empty value takes a line or a paragraph out.
- `generate_article` needs no `websiteConnection` for a startup on this path.
- `prepare_article_publication` and `publish_article` say that the founder publishes it. An agent can't.

A connection for private drafts only never reaches an article that has been published.

## Tests

- `founder_articles.tests.test_words`, `test_document` and `test_page` need no database.
- `founder_articles.tests.test_store`, `test_runs`, `test_older`, `test_unwritten` and `test_agents` need PostgreSQL.
  `test_unwritten` runs with the switch values that founders have today.
