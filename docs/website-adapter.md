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
is taken off.

## Publishing

`/api/v1/my-startup/publishing`, for the web app, the desktop app and the phone. `GET` says where the articles of a startup
stand on its website: all of them, only `?article=<id>`, or with `?article=` none, for a screen that shows the articles page
alone. `POST` is the press on Publish and gives the same answer.
Reading needs the right to read the startup, and the press needs the right to publish.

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
- `state` is one of `not_connected`, `getting_ready`, `needs_you`, `on_us`, `cannot`, `leaving`, `not_ready`, `ready`,
  `publishing`, `removing`, `live`, `changed`. A screen needs it for its colours only: `words`, `button`, `other` and
  `label` (for a list) say everything.
- `button.does` is `publish`, `link` (open `link`), or what the website screen opens with: `connect`, `reconnect_github`,
  `choose_website`, `address`, or `articles_page`, to look at the page a first article brings along. It is empty when the
  button can't be pressed. `busy` means: show a spinner with this text. It is a word or two, so that a button never gets
  wider than it was, and `step` has all of it for a screen reader.
- `pollAfterMs` is how long a screen can wait before it asks again: seconds while something is on its way, a minute when
  nothing is. A screen also asks when the founder comes back to it, and then we look at once whether they did their part.
- A new version replaces an older one that isn't in their code yet, and follows one that is. Presses that no worker began
  with go together. A check makes way for a press.
- An article that can't go in with the others never holds them up. It gets a job of its own (`left_out` in the result says
  which), and there it can be mended. One that was alone already needs a person.
- When the articles page had to change to fit the founder's newest code, nothing is published. The job ends as `cancelled`
  with `look_again`, the new page waits in the list of changes with its pictures, and the founder looks at it and presses
  once more.
- `publishing.holds(organization, article_id)` says whether an article is on the website or on its way there or out of
  there. One that is can't be deleted here before it is taken off.
- `publishing.progress(organization, article)` says how far one article is, for the startup's home: `publishing`, `live`,
  `needs_you` or `on_us` with the sentence and the link, and nothing while there is only a draft.

`publishing.py` is the press, and `shown.py` has every state, sentence and button.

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

A claim adds `live` to the request when a job has a newer version of an article that is on the website: that article as it
went there, by its id. With both, the page keeps its address and what the founder changed around it.

`finish` takes the states `done`, `cancelled`, `needs_founder`, `needs_us`, `later` (look again in `again_in` seconds) and
`again` (our side failed). Everything in one answer is saved, or nothing. A change whose `id` is known is updated field by
field, and any other is added with the next number.

## What a founder reads

A worker names a problem by its code. `words.py` has the one sentence and the one button for each, and every app shows
those. They use the same plain words as the apps, which have a list of the ones a founder never reads
(`desktop/scripts/check-founder-copy.mjs` in MLAI Chat). `tell.sweep` (one of the founder journey's minute sweeps) tells
people once: the founder when it is live, when they have to do something and when what they pressed isn't done yet, and our
staff when it is ours to do. With `WEBSITE_ADAPTER_SHADOW_ENABLED` it only counts them, and work from before
`ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE` is never told. A release can set both `WEBSITE_ADAPTER_` switches.

## When a job needs us

The alert "Work on a founder's website stopped and needs us" names the job. Its page in the Django admin (Website jobs)
says what happened in `problem words`. "Try again now" there gives it another go. Never change a `WebsiteChange` by hand:
it says what is in a founder's code.
