# A founder's website: the record, the list of changes and the queue

`website_adapter` holds the truth about every website that MLAI looks after. Content Factory does the work and holds
nothing that matters: it asks here for a job, does it, and says how it went. The agreement behind it is Content Factory's
decision log, `docs/decisions.md`, 23 December 2026.

A website is looked after here when it has a `WebsiteSetup` row, and nothing else decides that. Older code asks
`website_adapter.on_new_path(connection)` and leaves the website alone when the answer is yes.
`WEBSITE_ADAPTER_NEW_CONNECTIONS` (`off`, `staff`, `on`) says which newly connected websites get a row. It is for the
rollout only and goes when every website is on this path.

| Table | One row for |
|---|---|
| `WebsiteSetup` | each website: its host, how it is built, and the saved steps that put an article on it |
| `WebsiteChange` | each change we made or are about to make to a founder's code, with every file before and after. Rows are never deleted: disconnecting takes off exactly what is listed |
| `WebsiteJob` | each piece of work: `connect`, `check`, `publish`, `remove`, `disconnect` |

`website_adapter.state_of(connection)` works out where a website stands from these facts each time somebody asks. It is
never stored.

## The queue

- `queue.ask(connection, kind, request=, about=, user=)` puts work in. When everything it is `about` is on its way
  already, the job that is there is the answer, so asking twice does it once.
- One job at a time is worked on for each website. The database holds that rule (`website_one_working_job`).
- A worker holds a job for three minutes and says every little while that it is still there. When it goes quiet, the next
  one carries on from what the job saved.
- A disconnect ends all other work on that website first, and nothing new starts there.
- A job that waits for a review, a host or the founder looks again by itself when `not_before` comes.
  `queue.look_now(jobs)` makes it look at once.
- When our side fails, a job is tried again after 1, 5, 15 and 60 minutes. After the fifth time it is `needs_us`.

- A press that arrives while a job only looks whether its problem is gone still counts: the job starts again right after.
- `queue.founder_is_back` and `queue.heard_from_github` make a job look again when a founder has the screen open or GitHub
  sends an event. Only for problems where looking costs nothing (`SEEN_AT_ONCE`).
- When work waits for twenty minutes and no worker takes it, our staff gets an alert with the problem `nobody_came`.

What a job is `about` has one spelling for everybody: `<article id>:<version>` for an article that is checked or published
(`queue.of_article`), `setup:<change id>` for the articles page (`queue.of_setup`), and `article:<article id>` for one that
is taken off (`queue.of_leaving`). Taking off all of them is about `setup` too. A disconnect is about `keep` or `take_out`.

## Publishing

`/api/v1/my-startup/publishing`, for the web app, the desktop app and the phone. `GET` says where the articles of a startup
stand on its website, all of them or only `?article=<id>`. `POST` is the press on Publish and gives the same answer.
Reading needs the right to read the startup, and the press needs the right to publish.

```json
{"company_id": "...", "articles": [{"id": "...", "version": "..."}], "articlesPage": "<the id below, or empty>"}
```

```json
{"website": {"state": "ready", "words": "", "action": null, "host": "vercel"}, "canPublish": true,
 "articlesPage": {"id": "...", "state": "ready", "...": "as an article"},
 "articles": {"<id>": {"version": "...", "liveVersion": "", "state": "ready", "label": "Not published", "words": "",
                       "button": {"text": "Publish", "does": "publish", "link": "", "busy": false}, "other": null}}}
```

- `version` comes from the article itself, so a press publishes exactly what the founder saw. One that changed since then
  gives 409 with `detail`, the sentence to show, and nothing is published. The same goes for the articles page.
- `state` is one of `not_connected`, `getting_ready`, `needs_you`, `on_us`, `cannot`, `leaving`, `not_ready`, `ready`,
  `publishing`, `removing`, `live`, `changed`. A screen needs it for its colours only: `words`, `button`, `other` and
  `label` (for a list) say everything.
- `button.does` is `publish`, `connect`, `link`, `reconnect_github`, `choose_website`, `address`, or empty when it can't be
  pressed. `busy` means: show a spinner with this text.
- A new version replaces an older one that isn't in their code yet, and follows one that is. Presses that no worker began
  with go together. A check makes way for a press.

`publishing.py` is the press, and `shown.py` has every state, sentence and button.

## Taking things off, and disconnecting

`/api/v1/my-startup/leaving`, for the same apps. `GET` gives each way out with the pages it takes away, how far the last
press is and how the one before ended. `?article=<id>` adds the way out for that article. `POST` is the press: it answers
202 with the same, and 409 or 403 with `detail`, the sentence to show, and the same.

```json
{"company_id": "...", "does": "remove_article", "pages": 2, "article": "<id, for one article>"}
```

```json
{"website": {"state": "ready", "words": "", "action": null, "host": "vercel"},
 "ways": [{"does": "remove_all", "title": "Take all articles off", "words": "3 pages will stop working: ...", "pages": 3,
           "list": [{"title": "How to pitch", "link": "https://..."}], "button": "Take all off"}],
 "article": null,
 "now": {"does": "remove_all", "title": "...", "state": "removing", "words": "", "buttons": [{"text": "...", "does": "", "link": "", "busy": true}]},
 "last": {"does": "...", "title": "...", "words": "...", "notes": [{"title": "...", "items": [{"path": "", "line": 3, "words": ""}]}], "buttons": []}}
```

- `does` is `remove_article`, `remove_all` (and stay connected), `disconnect_keep`, `disconnect_take_out`, or `stay` (leave
  it as it is after all, while it isn't out of their code yet). Whoever may publish may take one article off. The rest is
  the owner's.
- `pages` is the number the founder read. When it isn't true any more, nothing is done.
- A press begins one job, `remove` or `disconnect`. Pressing twice does it once. What it replaces is ended first: a publish
  of the same article, a removal nobody began with, and with a disconnect all other work.
- The articles page came with the first article and goes with the last one, unless the founder wrote articles of their own
  there. Only their code can tell, so that is said beforehand and known afterwards (`result.articles_page`).
- Whoever keeps their articles needs nobody for that. When no worker takes the job in ten minutes, `leaving.sweep`
  disconnects them.
- `/api/v1/my-startup/leaving/by-hand` is a text for the owner: how to take everything out without us (`by_yourself.py`).
  A founder who left and kept the articles gets it, and one whose GitHub access is gone.

`leaving.py` is the press, `ways_out.py` what the screens show, and `ending.py` the end of a connection. That end is the
older code's `start_disconnect`: it forgets the keys, stops what runs on this website and gives the points back. After it
the list of changes is still there, and what we knew about the website is forgotten. When the same code is connected again
under a new connection, the list comes along (`ending.follow`). Our GitHub app is never uninstalled by us, because Security
uses it too. The founder is told where to remove it.

## What Content Factory's worker calls

`POST /api/v1/website-adapter/jobs/...`, JSON, with the service key (`X-API-Key`). Every body has `worker`, the name of
the machine that asks. An answer of 409 means: this job is not yours any more, leave it alone.

| Address | Sends | Gets |
|---|---|---|
| `claim/` | `kinds` | `{"job": {...}}`, or 204 when there is nothing to do |
| `<id>/beat/` | `step`, `saved`, `changes` | `{"go_on": true}`, or false when somebody asked it to stop |
| `<id>/contents/` | `ids` | `{"contents": {id: ...}}`, the files of changes that a claim leaves out |
| `<id>/token/` | `write` | `{"token", "seconds"}` for this one repository, or `{"problem": "reconnect_github"}` |
| `<id>/files/` | `name`, `jpeg` | `{"name", "address"}` of a private picture. `files.to_open(address)` makes a link that a screen can show |
| `<id>/finish/` | `state`, `result`, `problem`, `words`, `link`, `again_in`, `setup`, `changes`, `saved`, `usd` | `{}` |

`finish` takes the states `done`, `cancelled`, `needs_founder`, `needs_us`, `later` (look again in `again_in` seconds) and
`again` (our side failed). Everything in one answer is saved, or nothing. A change whose `id` is known is updated field by
field, and any other is added with the next number.

## What a founder reads

A worker names a problem by its code. `words.py` has the one sentence and the one button for each, and every app shows
those. `tell.sweep` (one of the founder journey's minute sweeps) tells people once: the founder when it is live, when they
have to do something and when what they pressed isn't done yet, and our staff when it is ours to do.

## When a job needs us

The alert "Work on a founder's website stopped and needs us" names the job. Its page in the Django admin (Website jobs)
says what happened in `problem words`. "Try again now" there gives it another go. Never change a `WebsiteChange` by hand:
it says what is in a founder's code.
