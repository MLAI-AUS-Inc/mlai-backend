"""What a founder's screens show about leaving: each way out with the pages it takes away, how far a press is, and what
is left for them to do afterwards.

A page stops working when it is ours. The articles page came with the first article, so it goes with the last one. When
the founder put something of their own on it, it stays, and only their code can tell. The words are part of the answer, so
that the web app, the desktop app and the phone say the same.
"""
from __future__ import annotations

from datetime import timedelta
import re
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, TYPE_CHECKING, Tuple

from django.utils import timezone

from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation

from . import authority, older, queue, withdrawal
from .models import WebsiteChange, WebsiteJob
from .shown import LATER, LONGER, ON_US, SOON, STAY, TAKE_OFF, WHILE, busy, button, is_out, leads, on_its_way
from .state import NEEDS_YOU
from .words import FOUNDER, after_leaving, not_seen, said

if TYPE_CHECKING:
    from .publishing import Website

REMOVE_ARTICLE, REMOVE_ALL, KEEP, TAKE_OUT = WAYS = TAKE_OFF, "remove_all", "disconnect_keep", "disconnect_take_out"
BY_HAND = "by_hand"             # Opens what ``by_yourself.py`` says.
_LONG, _SHORT = timedelta(days=14), timedelta(hours=1)      # For how long the last one is shown: with something left to do, and without.
_OWN = "The articles page stays if there is something of your own on it."
_PICTURES = "Pictures in older articles still come from MLAI, and keep working."
_ORGANIZATION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")          # A name on GitHub.
#: What the founder may want to look at, by its name in the result of a job.
_AFTERWARDS = {"still_named": "Your own pages still speak of something that is gone", "by_hand": "Good to know",
               "went": "These files went too, because they were there for nothing else. The history on GitHub still has them.",
               "edited": "You had changed what MLAI had added here, and that went too. The history on GitHub still has it."}
CLOSED = "This was closed on GitHub, so nothing changed on your website."
PUT_BACK = "Taking out what MLAI had added was undone, so it is in your code again."


class Going(NamedTuple):
    """What stops working."""

    articles: List[WebsiteChange]           # As they are on the website now.
    page: Optional[WebsiteChange]           # The articles page, when it goes too.

    @property
    def pages(self) -> int:
        return sum(max(1, len(row.made.get("addresses") or ())) for row in (*self.articles, *([self.page] if self.page else [])))


def articles_of(on: Iterable[WebsiteChange]) -> Dict[str, WebsiteChange]:
    """The articles that visitors find there, by id, each as it is there now. One from before this app has no address any more
    when the founder deleted its page."""
    there = {row.article_id: row for row in on if row.article_id}
    return {each: row for each, row in there.items() if row.made.get("addresses") or not row.imported}


def going(website: "Website", article_id: str = "", *, disconnects: bool = False) -> Going:
    """With this article, or with all of them. One that is on its way off doesn't count as one that stays. The articles page
    of an older website is looked after by the older code, so it only goes when its owner disconnects. One that listed articles
    before ours is theirs, and always stays. What we made on the older path is ours, and those articles are ours too."""
    there = articles_of(website.on)
    leaving = {queue.id_in(name) for job in website.jobs if job.kind == WebsiteJob.REMOVE and not queue.is_ending(job) for name in job.about}
    chosen = [row for each, row in there.items() if not article_id or each == article_id]
    stays = there.keys() - {row.article_id for row in chosen} - leaving
    page = next((row for row in website.on if row.kind == WebsiteChange.SETUP and row.made.get("files") and row.made.get("addresses")
                 and (row.imported or not website.lists_its_own)), None)
    return Going(chosen, None if stays or website.older and not disconnects else page)


# --- before the press ----------------------------------------------------------------------------------------------

def article(website: "Website", article_id: str, titles: Mapping[str, str]) -> Optional[Dict[str, Any]]:
    """How to take this one off. None when it isn't on the website, or when that is disconnected."""
    what = going(website, article_id)
    if website.left or not what.articles:
        return None
    words = f"{_so_many(what)}: this article and your articles page. The page comes back with your next article. {_OWN}" if what.page else \
        f"{_so_many(what)}: this article. Everything else on your website stays as it is."
    return _way(website, REMOVE_ARTICLE, "Take this article off your website", words, "Take it off", what, titles)


def everything(website: "Website", titles: Mapping[str, str]) -> List[Dict[str, Any]]:
    """What a founder can choose for the whole website."""
    if website.connection is None or website.connection.state == WebsiteConnection.State.DISCONNECTED or not (website.known or website.older):
        return []
    what, nothing = going(website, disconnects=True), Going([], None)
    if website.older and not older.is_known(website):
        return [_way(website, KEEP, "Disconnect and keep your articles", "No page stops working. What MLAI added to your website stays there, and MLAI can't "
                     f"change it any more. {_PICTURES}", "Disconnect", nothing, titles)]
    if not what.pages and any(row.made.get("files") for row in website.on):
        return [_way(website, KEEP, "Disconnect your website", "No page stops working. What MLAI added to your code stays there.", "Disconnect", nothing, titles),
                _way(website, TAKE_OUT, "Disconnect and take everything out", "No page stops working. All that MLAI added to your code goes, and the rest of it "
                     "stays as it is.", "Disconnect and take out", nothing, titles)]
    if not what.pages:
        return [_way(website, KEEP, "Disconnect your website", "Nothing from MLAI is on your website, so nothing changes there.", "Disconnect", nothing, titles)]
    ours, own, one = named(what), f" {_OWN}" if what.page else "", what.pages == 1
    off = going(website)
    remove_all = _way(website, REMOVE_ALL, "Take all articles off", f"{_so_many(off)}: {named(off)}. {_kept(off)}"
                      f"{own if off.page else ' Your articles page stays too.' if what.page else ''}", "Take all off", off, titles) if off.articles else \
        _way(website, REMOVE_ALL, "Take your articles page off", f"{_so_many(off)}: {named(off)}. Your website stays connected, and the page comes back with your "
             f"next article.{own}", "Take it off", off, titles)
    pictures = f" {_PICTURES}" if any(row.imported for row in what.articles) else ""
    return [
        *([remove_all] if off.pages else []),
        _way(website, KEEP, "Disconnect and keep your articles", f"No page stops working: {ours} {'stays' if one else 'stay'} on your website, in your own code. "
             f"MLAI can't change {'it' if one else 'them'} any more.{pictures}", "Disconnect", nothing, titles),
        _way(website, TAKE_OUT, "Disconnect and take everything out", f"{_so_many(what)}: {ours}. All that MLAI added to your code goes, and the rest of it stays "
             f"as it is.{own}", "Disconnect and take out", what, titles)]


def _way(website: "Website", does: str, title: str, words: str, text: str, what: Going, titles: Mapping[str, str]) -> Dict[str, Any]:
    from .directory_jobs import protected

    rows = [{"title": titles.get(row.article_id) or _named_by(website.address(row)), "link": website.to_open(row)} for row in what.articles]
    if what.page:
        rows.append({"title": titles.get("") or "Your articles page", "link": website.to_open(what.page)})
    if protected(website.record):
        title, words, text = _directory_choice(website, does, what)
    way = {"does": does, "title": title, "words": words, "pages": what.pages, "list": rows, "button": text}
    if authority.protected(website.connection):
        article_id = what.articles[0].article_id if does == REMOVE_ARTICLE else ""
        return withdrawal.describe(website, way, what, titles, article=article_id)
    return way


def _directory_choice(website: "Website", does: str, what: Going) -> Tuple[str, str, str]:
    """Explain the public effect separately from saved writing and future updates."""
    if does == KEEP:
        kept = going(website, disconnects=True)
        title = "Disconnect and keep pages" if kept.pages else "Disconnect website"
        words = "Your website stays as it is. MLAI will stop updating it. Your saved writing stays in MLAI."
        if any(row.imported for row in kept.articles):
            words += " " + _PICTURES
        return title, words, title
    if not what.pages:
        return ("Disconnect and remove the setup", "No pages will disappear. MLAI will remove its setup and stop updating your website. "
                "Your saved writing stays in MLAI.", "Remove setup and disconnect")
    count = len(what.articles)
    subject = "article" if count == 1 else f"{count} articles"
    if what.page:
        subject = f"{subject} and page" if count else "articles page"
    title = f"Remove {subject}"
    effect = f"{_so_many(what)}."
    if what.page:
        effect += " We'll keep your articles page if it contains your own content."
    elif does == REMOVE_ARTICLE:
        effect += " Other pages stay on your website."
    elif website.lists_its_own:
        effect += " Your existing articles page and other posts stay on your website."
    if does == TAKE_OUT:
        title = f"Remove {subject} and disconnect"
        effect += " MLAI will remove its setup and stop updating your website."
    else:
        effect += " Your website stays connected."
    effect += " Your saved writing stays in MLAI."
    if any(row.imported for row in what.articles):
        effect += " Older articles are kept in GitHub history."
    return title, effect, title


def _named_by(address: str) -> str:
    """For an article that isn't here any more, what its address says."""
    words = re.sub(r"[\W_]+", " ", address.rstrip("/").split("/")[-1].partition(".")[0]).strip()
    return words[:1].upper() + words[1:] or "An article"


def _kept(what: Going) -> str:
    """Where a founder finds these afterwards. One from before this app has no page of its own here."""
    before = sum(row.imported for row in what.articles)
    if not before:
        return "Your website stays connected, and you still have your articles here."
    if before < len(what.articles):
        return "Your website stays connected. Your newer articles stay here, and the older ones stay in the history of your code on GitHub."
    return f"Your website stays connected. The {'article stays' if before == 1 else 'articles stay'} in the history of your code on GitHub."


def _so_many(what: Going) -> str:
    """The address of an article from before this app was worked out from its code, and nobody ever opened it. Their website may
    have stopped showing it since, so with one of those among them this is only the most that it can be."""
    if what.pages == 1:
        return "1 page will stop working"
    return f"{'Up to ' if any(row.imported for row in what.articles) else ''}{what.pages} pages will stop working"


def named(what: Going) -> str:
    """What it is, for the middle of a sentence."""
    count, one = len(what.articles), len(what.articles) == 1
    if not what.page:                       # They had a blog before us, with articles of their own.
        return "the article from MLAI" if one else f"the {count} articles from MLAI"
    return f"{'1 article' if one else f'{count} articles'} and your articles page" if count else "your articles page"


# --- after it --------------------------------------------------------------------------------------------------------

def leaving_job(website: "Website", article_id: str = "") -> Optional[WebsiteJob]:
    """The newest one that is on its way: for the whole website, or for this article."""
    jobs = [job for job in reversed(website.jobs) if not queue.is_ending(job)]
    return next((job for job in jobs if job.kind == WebsiteJob.DISCONNECT), None) or next(
        (job for job in jobs if job.kind == WebsiteJob.REMOVE and (queue.of_leaving(article_id) in job.about if article_id else does(job) == REMOVE_ALL)), None)


def can_choose(website: "Website", article_id: str = "") -> bool:
    """Not while one of these is on its way: that has its own buttons. Whoever waits with a removal can still disconnect."""
    job = leaving_job(website, article_id)
    return job is None or job.kind == WebsiteJob.REMOVE and bool(job.problem) and not article_id


def does(job: WebsiteJob) -> str:
    """Which press this was."""
    if job.kind == WebsiteJob.DISCONNECT:
        return KEEP if queue.KEEP in job.about else TAKE_OUT
    return REMOVE_ALL if "setup" in job.about else REMOVE_ARTICLE


def is_page_alone(job: WebsiteJob) -> bool:
    """A founder may have an articles page and no article, and take it off."""
    return does(job) == REMOVE_ALL and not job.request.get("articles")


def now(website: "Website", article_id: str = "") -> Optional[Dict[str, Any]]:
    """The one that is on its way: how far it is, or what stops it and what to press."""
    job = leaving_job(website, article_id)
    if job is None:
        return None
    which = does(job)
    state, words, *pressed = on_its_way(website, job)
    buttons = [{**each, "does": which} if each["does"] == TAKE_OFF else each for each in pressed if each and each["does"] != STAY]
    if job.problem and which == TAKE_OUT and not is_out(job):
        buttons.append(button("Disconnect and keep your articles", KEEP))
    if job.problem == "reconnect_github":
        buttons.append(button("Take it out yourself", BY_HAND))
    if job.problem and not is_out(job):
        buttons.append(button("Stay connected" if job.kind == WebsiteJob.DISCONNECT else "Leave them there" if which == REMOVE_ALL else "Leave it there", STAY))
    what = {REMOVE_ARTICLE: "an article", REMOVE_ALL: "your articles page" if is_page_alone(job) else "all articles"}.get(which)
    return {"does": which, "title": f"Taking {what} off your website" if what else "Disconnecting your website", "state": state, "words": words, "buttons": buttons}


def ask_again_in(now: Optional[Mapping[str, Any]]) -> int:
    """How long a screen that shows this can wait before it asks how it is."""
    return LATER if now is None else SOON if any(each["busy"] for each in now["buttons"]) else WHILE


def looking(website: "Website", job: WebsiteJob) -> Dict[str, Any]:
    """The same for the job that finds out what of ours is in the code of an older website. Until then nobody can say which
    pages would stop working."""
    if job.problem:
        found = said(job.problem, host=website.host, link=job.link, off=True)
        return {"does": queue.LOOK_BACK, "title": "We can't see yet what MLAI added to your website", "state": NEEDS_YOU if job.problem in FOUNDER else ON_US,
                "words": found["words"], "buttons": [leads(found["action"])] if found["action"] else []}
    return {"does": queue.LOOK_BACK, "title": "Finding what MLAI added to your website", "state": "looking",
            "words": LONGER if job.attempts > 1 else "This takes about a minute. Then you can take it off.", "buttons": [busy("Looking", job.step)]}


def last(website: "Website") -> Optional[Dict[str, Any]]:
    """How the last one ended, for as long as that says something."""
    if website.connection is None or not (website.known or website.older):
        return None
    job = WebsiteJob.objects.filter(connection=website.connection, kind__in=(WebsiteJob.REMOVE, WebsiteJob.DISCONNECT), state__in=queue.ENDED).defer(
        "saved").order_by("-ended_at").first()
    if job is None or job.state == WebsiteJob.CANCELLED and not job.result.keys() & {"closed_on_github", "undone_on_github", "scope_changed"}:
        return None
    notes = [{"title": title, "items": [_line(each) for each in job.result[name]]} for name, title in _AFTERWARDS.items() if job.result.get(name)]
    gone = job.kind == WebsiteJob.DISCONNECT and website.connection.state == WebsiteConnection.State.DISCONNECTED
    if job.kind == WebsiteJob.DISCONNECT and job.state == WebsiteJob.DONE and not gone:
        return None                     # They have connected it again since.
    removed = job.result.get("removed") or []
    off = [each for each in removed if not website.newest(str(each.get("article_id")))]         # The others are published again, or put back on GitHub.
    back = removed and not off or not removed and job.result.get("articles_page") == "gone" and any(row.kind == WebsiteChange.SETUP for row in website.on)
    if not gone and (back or not job.request.get(withdrawal.CAPABILITY) and job.ended_at < timezone.now() - (_LONG if notes else _SHORT)):
        return None
    if not gone:
        job.result = {**job.result, "removed": off}
    subject, words = ended(job, website.facts)
    if gone and len(off) < len(removed):
        words, notes = PUT_BACK, []
    buttons = [button("See the change on GitHub", "link", link=job.result["pull_request"])] if job.result.get("pull_request") else []
    if gone and any(row.imported or row.made.get("files") for row in website.on):
        words += " To take them out later, connect your website again, or do it yourself."
        buttons.append(button("How to take them out", BY_HAND))
    if gone and (access := _access(website.connection)):
        words += " MLAI no longer opens your code. Its app stays on your GitHub account, because Security uses it too. You can remove it there."
        buttons.append(button("Open GitHub", "link", link=access))
    answer = {"does": does(job), "title": subject, "words": words, "notes": notes, "buttons": buttons}
    if job.request.get(withdrawal.CAPABILITY) and not (gone and len(off) < len(removed)):
        return withdrawal.receipt(job, answer)
    return answer


def ended(job: WebsiteJob, facts: Mapping[str, Any]) -> Tuple[str, str]:
    """``(title, sentence)`` for a removal or a disconnect that ended. ``facts`` are the ones about their website."""
    at, alone = where(job, facts), is_page_alone(job)
    if job.state == WebsiteJob.CANCELLED:
        return still_there(job), PUT_BACK if job.result.get("undone_on_github") else CLOSED
    removed, result = job.result.get("removed") or [], job.result
    if job.kind == WebsiteJob.DISCONNECT:
        kept = int(result.get("kept") or 0)
        words = "All that MLAI had added is out of your code." if "removed" in result else \
            f"Your {'article stays' if kept == 1 else f'{kept} articles stay'} on {at}, in your own code." if kept else f"Nothing changed on {at}."
        return "Your website is disconnected", _with(words, result)
    if alone and result.get("articles_page") == "theirs":
        return "Your articles page stays on your website", "There is something of your own on it."
    if not removed and not alone:                   # The founder had taken them out already.
        return "Your articles are off your website", f"None of them was on {at} any more."
    whose, what = ("Your articles page is", "It is") if alone else ("Your article is", f"{str(removed[0].get('title') or 'It')[:180]} is") if len(removed) == 1 else (
        "Your articles are", f"{len(removed)} articles are")
    again = ", and comes back with your next article" if alone else ""
    if result.get("pull_request") and not result.get("opened", True):       # Out of the code, and that is all we know.
        return f"{whose} out of your website's code", _with(f"{what} no longer in your website's code{again}. {not_seen(facts, at)}", result)
    return f"{whose} off your website", _with(f"{what} no longer on {at}{again}.", result)


def still_there(job: WebsiteJob) -> str:
    """The title for one that took nothing off, or not yet."""
    all_of_it = "Your articles page is still on your website" if is_page_alone(job) else "Your articles are still on your website"
    return {REMOVE_ARTICLE: "Your article is still on your website", REMOVE_ALL: all_of_it}.get(does(job), "Your website isn't disconnected")


def where(job: WebsiteJob, facts: Mapping[str, Any]) -> str:
    """What to call their website in a sentence: the address that visitors use, or what we were told before we knew that one."""
    connection = job.connection
    return str(facts.get("address") or connection.site_url or connection.organization.domain or "your website").split("://")[-1].strip("/")


def is_left(job: WebsiteJob) -> bool:
    """Something of their own that we leave to them."""
    return bool(job.result.get("by_hand") or job.result.get("still_named"))


def _with(words: str, result: Mapping[str, Any]) -> str:
    if result.get("articles_page") == "theirs":
        words += " Your articles page stays, because there is something of your own on it."
    if still := result.get("still_shown"):
        words += f" {after_leaving(still, host=str(result.get('host') or ''))}"
    return words


def _line(each: Mapping[str, Any]) -> Dict[str, Any]:
    return {"path": str(each.get("path") or ""), "line": each.get("line"), "words": str(each.get("words") or ""), "link": str(each.get("link") or "")}


def _access(connection: WebsiteConnection) -> Optional[str]:
    """Where a founder decides on GitHub what our app may open."""
    number = connection.installation_id
    known = GitHubInstallation.objects.filter(installation_id=number).order_by("-updated_at").first() if number.isdigit() else None
    if known is None:
        return None
    of_it = f"organizations/{known.account_login}/" if known.account_type.lower() == "organization" and _ORGANIZATION.fullmatch(known.account_login) else ""
    return f"https://github.com/{of_it}settings/installations/{number}"
