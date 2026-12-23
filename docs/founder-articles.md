# A founder's article: written once, kept here, edited on its own page

`founder_articles` holds every article written on the new path, from the moment its draft is ready. Reading and changing it
needs nothing of the founder's website. A website that is broken, slow or not connected only means that the article shows on
a plain page. Publishing belongs to `website_adapter`, which asks `founder_articles.publishing` for the finished article.

| Table | One row for |
|---|---|
| `Article` | each run that wrote a draft: the article as it is now, as typed parts, and what is being made for it |
| `ArticleEdit` | each saved change, with the parts before and after. Rows are never altered: undo and redo are rows too |

## From a request to a draft

- A startup is on this path when its website has a `WebsiteSetup` row, or, without a website, when
  `WEBSITE_ADAPTER_NEW_CONNECTIONS` is open for the person who asks. `founder_articles.website.writes_on_new_path` decides.
- Such a run carries `run_request["saved_article"]` and never names a website. Content Factory writes it, and once it has a
  draft no later failure takes the draft away.
- `runs.collect` runs every minute. It fetches each finished draft once, keeps it, and brings in changes that founders asked
  for before they left. A kept draft counts as delivered everywhere: for refunds, for the free first article and for retries.
- The founder gets one notice, through `founder_notification_outbox`, once the article can be opened. It needs
  `ARTICLES_DRAFT_READY_NOTIFICATIONS_ENABLED`.
- Screens that are too old for the article's page get 409 with `code: "article_moved"` and the article's id.

## The page

The server draws every part, at first and after each change, so what a founder sees is what is stored. The page is a
document of its own in a sealed frame: it runs our one script (`page.js`), can call nothing, and talks to the app around it
through messages. The app passes each request on with the founder's own sign-in.

| Address, below `/api/v1/my-startup/` | |
|---|---|
| `GET articles` | every article of the startup, newest first, and `canDelete` |
| `GET articles/<id>` | one article: `page` (`url` for 15 minutes, `key`), `showsWebsite`, `notes`, `number`, `undo`, `redo`, `working`, `failed`, `version`, `notReady`, `canDelete` |
| `DELETE articles/<id>` | 204, or 409 with `detail` while the website has it. Only the owner may |
| `POST articles/<id>/page/<verb>` | what the page asks for: `edits`, `undo`, `redo`, `latest`, `change`, `picture` |
| `POST articles/<id>/prepare` | the founder stopped typing: a connected website starts to build and check the real page |
| `GET article-page/<token>/` | the page itself. Its address is the permission |

A run on this path gives `article: {id, title}`, or `null` while its draft is on its way.

**From the page to the app:** `{source: "mlai-article", v: 1, key, type}`, with `type`

- `ready`
- `state`: `number, saved, saving, trouble ("" or "waiting"), undo, redo, title, working, notes, version, notReady`
- `ask`: `id, verb, body`. The app posts `body` to `page/<verb>` and answers.

**From the app to the page:** `{source: "mlai-app", key, type}`, with `type`

- `answer`: `id, status, body`. `status` is 0 when nothing came back, and the page tries again.
- `undo`, `redo`, `save` (send what is typed now), `check` (go to the next place that needs a look)
- `show`: `part`, the part to go to. `look`: `appearance`, `"kindness"` for square corners

A frame checks `event.source` and `key`. The phone app receives the same messages through the handler `mlaiArticle`.

**A save** names what it changes and carries a `press` of its own, so sending it twice saves it once. It is refused only when
somebody else changed the same parts since `number`. The answer then holds the article as it is, and nothing typed is lost.

## The look of a website

`WebsiteSetup.look` is a finished test article on the founder's website, saved once: gzip JSON
`{"v": 1, "page": html, "blocks": {name: example}}`, at most 8 MB. Words are swapped for markers (`%%MLAI:TITLE%%`), and
`blocks` has one example for each kind of part. `look.py` lists the names and the markers each needs. An example that can't
be used is left out and the plain tag takes its place. A missing or damaged look gives the plain page. content-factory makes
it, in `backend/page_look`.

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

## Tests

- `founder_articles.tests.test_words`, `test_document` and `test_page` need no database.
- `founder_articles.tests.test_store` and `test_runs` need PostgreSQL.
