"""What a founder reads when something stops us: one reason, and what happens next.

The worker names a problem by its code. The sentence for it is here and nowhere else, so that the web app, the desktop
app, the phone and our messages all say the same.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, NamedTuple, Optional

HOSTS = {"vercel": "Vercel", "netlify": "Netlify", "cloudflare": "Cloudflare", "github_pages": "GitHub Pages", "render": "Render",
         "lovable": "Lovable", "replit": "Replit", "bolt": "Bolt", "base44": "Base44", "chatgpt": "ChatGPT", "emergent": "Emergent"}

#: Where new articles go on a website that is ready for them: with a page that we made, or beside the ones that are there.
WITH_THE_FIRST = "We made an articles page in the style of your website. It goes on your website together with your first article."
BESIDE = "Your new articles go where your other articles are."

#: What the one button beside a sentence does: open a link, or one of the app's own screens. For ``AGAIN`` there is nothing
#: to open: they do something elsewhere, and then have another go.
LINK, RECONNECT, CHOOSE, ADDRESS, AGAIN = "link", "reconnect_github", "choose_website", "address", "again"


class _Said(NamedTuple):
    words: str
    does: str = ""
    button: str = ""


PROBLEMS: Mapping[str, _Said] = {
    # The founder can do something.
    "reconnect_github": _Said("Your GitHub connection doesn't work any more. Connect GitHub again and we carry on from here.",
                              RECONNECT, "Connect GitHub"),
    "choose_website": _Said("We found more than one website or blog in your code. Choose where your articles belong, and we carry on.",
                            CHOOSE, "Choose your website"),
    "needs_setting": _Said("Your website can't be built without a private key that only you have. Ask whoever built it to let it build without "
                           "that key, then try again.", AGAIN),
    "no_public_site": _Said("Nothing answers at your website's address. Check the address and try again.", ADDRESS, "Check the address"),
    "needs_review_on_github": _Said("GitHub wants a review or a passing check before your website's code may change. "
                                    "Once that is done, we carry on by ourselves.", LINK, "Open on GitHub"),
    "press_publish_at_host": _Said("It is in your code. {host} shows it to visitors once you {publish}.", LINK, "Open {host}"),
    "publish_it_yourself": _Said("It is in your website's code, but the page doesn't show yet. If you usually publish your website yourself, do that now, "
                                 "with the newest code from GitHub. We keep looking and tell you when it is live.", LINK, "Open {host}"),
    "site_does_not_build": _Said("The newest version of your own code doesn't build at {host}, so nothing new can go online. "
                                 "We carry on by ourselves once it does.", LINK, "See what {host} says"),
    "host_refused": _Said("{host} doesn't accept changes from your GitHub account for this website. Allow it there, then press Try again.",
                          LINK, "Open {host}"),
    "host_is_full": _Said("{host} allows a certain number of updates a day, and yours are used up. We put this online by ourselves as soon as it takes more.",
                          LINK, "Open {host}"),
    # Nobody can.
    "outside_system": _Said("Your articles live in another system and not in your website's code, so we can't add them for you."),
    "host_takes_nothing": _Said("Your website is online at {host}, and {host} takes no changes from GitHub. Articles that we add to your code would never "
                                "show there. Once your website goes online from GitHub, try again."),
    # We have to.
    "host_could_not_build": _Said("{host} couldn't build your website with this change, so it isn't on your website. We are looking into it."),
    "not_seen_live": _Said("It is in your website's code, but the page doesn't show yet. We keep looking and tell you when it does."),
    "our_machine": _Said("Something went wrong on our side. Nothing is lost, and we are on it."),
    "needs_a_person": _Said("This needs a person at MLAI. We have been told, and you don't have to do anything."),
}
FOUNDER = frozenset(code for code, said in PROBLEMS.items() if said.does)
#: These end the work on a website. Nothing that we do again would help.
NOBODY = frozenset({"outside_system", "host_takes_nothing"})
#: They may do something about one of these, and needn't. It goes on by itself, so it is not their turn.
GOES_ON = frozenset({"host_is_full"})
#: The same problems while something of ours is taken off a website. The other sentences are right either way.
_OFF: Mapping[str, str] = {
    "reconnect_github": "We can't open your website's code on GitHub any more, so we can't take anything out of it. Connect GitHub again and "
                        "we carry on from here.",
    # Then it is never one of several. The branch has another name, or is gone.
    "choose_website": "We can't find your website's code where it was on GitHub, so we can't take anything out of it. Choose your website once more and "
                      "we carry on from here.",
    "press_publish_at_host": "It is out of your code. {host} shows your website without it once you {publish}.",
    "publish_it_yourself": "It is out of your website's code, but visitors can still open it. If you usually publish your website yourself, do that "
                           "now, with the newest code from GitHub. We keep looking and tell you when it is gone.",
    "site_does_not_build": "It is out of your code. The newest version of your own code doesn't build at {host}, so visitors still see your "
                           "website as it was before.",
    "host_is_full": "{host} allows a certain number of updates a day, and yours are used up. Visitors see your website without it as soon as {host} takes more.",
    "host_could_not_build": "{host} couldn't build your website without it, so it is still there. We are looking into it.",
    "not_seen_live": "It is out of your website's code, but visitors can still open it. We keep looking and tell you when it is gone.",
}
#: The same once more, for a founder who is disconnected by now. Nobody of ours looks there any more.
_AFTER_LEAVING: Mapping[str, str] = {
    "press_publish_at_host": "{host} shows your website without it once you {publish}.",
    "publish_it_yourself": "Visitors can still open the pages until your website is published again. If you usually do that yourself, do it now, with the newest "
                           "code from GitHub.",
    "site_does_not_build": "Your newest code doesn't build at {host}. Until it does, visitors see your website as it was before.",
    "host_refused": "{host} didn't take this change from your GitHub account. Until your next update, visitors see your website as it was before.",
    "not_seen_live": "Visitors can still open the pages until {host} has updated your website.",
}
#: Where a founder finds their website at a host, when the host gave us no link of its own.
_AT_HOST = {"vercel": "https://vercel.com/dashboard", "netlify": "https://app.netlify.com/", "cloudflare": "https://dash.cloudflare.com/?to=/:account/workers-and-pages",
            "lovable": "https://lovable.dev/projects", "render": "https://dashboard.render.com/", "replit": "https://replit.com/", "bolt": "https://bolt.new/",
            "base44": "https://base44.com/", "chatgpt": "https://chatgpt.com/sites"}
#: What a founder does there before visitors see what is in the code. Elsewhere they press Publish, and that is all. ChatGPT has no button
#: that takes anything from GitHub.
_PUBLISH = {"replit": "press Pull in the Git pane and then Publish there", "bolt": "press Publish and then Update there",
            "chatgpt": "ask it to get the newest code from GitHub and publish your website"}
#: These put a website online by themselves whenever its code changes, once they are connected to GitHub. Until then the founder does it by hand.
_CAN_FOLLOW = frozenset({"vercel", "netlify", "cloudflare", "render"})

#: Something of ours is in their code, and no visitor finds it.
NOT_SHOWN = frozenset({"press_publish_at_host", "publish_it_yourself", "not_seen_live"})
#: Their live home page had other words than the one that this code makes. It comes from other code or from another version, and only they know which.
_DIFFERENT = "When we looked, your website at {address} was different from this code."
_CHOOSE_THAT = "If {host} makes it from other code, choose that code instead."
_SAME_VERSION = "Make sure that {host} and GitHub have the same version before you publish"
_CONNECT_THAT = "If {host} makes it from other code, disconnect your website here and connect it with that code."


def host_name(host: str) -> str:
    return HOSTS.get(host, "your host")


def said(problem: str, *, host: str = "", link: str = "", off: bool = False) -> Dict[str, Any]:
    """``{"words", "action"}`` for one problem. ``action`` is the one thing to press, or None. ``off``: it came up while
    something was taken off their website."""
    found = PROBLEMS.get(problem) or PROBLEMS["needs_a_person"]
    words = _OFF.get(problem, found.words) if off else found.words
    if problem == "publish_it_yourself" and host in _CAN_FOLLOW and not link:       # With a link, their host said why it left this out.
        words += " Once {host} follows your code on GitHub, one press here is enough."
    link = link or (_AT_HOST.get(host, "") if "{host}" in found.button else "")
    return {"words": _fill(words, host), "action": action(found.does, _fill(found.button, host), link)}


def after_leaving(problem: str, *, host: str = "") -> str:
    """Why visitors still see what is out of their code."""
    return _fill(_AFTER_LEAVING.get(problem, _AFTER_LEAVING["not_seen_live"]), host)


def not_seen(facts: Mapping[str, Any], where: str = "your website") -> str:
    """For what is in their code, or out of it, when nobody can tell whether visitors see that: their website keeps us out, or the page
    looks the same. Where the founder puts everything online themselves, their host doesn't tell either. ``facts`` are the ones about
    their website."""
    theirs = _fill("{host} shows the change once you {publish}. ", str(facts.get("host") or "")) if facts.get("publishes_by_hand") else ""
    return f"{theirs}We couldn't check it on {where}."


def different(facts: Mapping[str, Any], *, inside: bool) -> str:
    """Visitors saw another website than this code makes. ``inside``: something of ours is in the code, and comes out of it first."""
    if facts.get("publishes_by_hand"):          # Whatever they publish there takes the place of what visitors see now.
        then = _SAME_VERSION + ("." if inside else ", or choose the code it comes from.")
    else:
        then = _CONNECT_THAT if inside else _CHOOSE_THAT
    address = str(facts.get("address") or "").split("://")[-1].removeprefix("www.").strip("/")
    return _fill(f"{_DIFFERENT.format(address=address)} {then}", str(facts.get("host") or "")) if address else ""


def _fill(text: str, host: str) -> str:
    text = text.replace("{host}", host_name(host)).replace("{publish}", _PUBLISH.get(host, "press Publish there"))
    return text[:1].upper() + text[1:]


def action(does: str, text: str, link: str = "") -> Optional[Dict[str, str]]:
    if does in ("", AGAIN) or does == LINK and not link:
        return None
    return {"does": does, "text": text, "link": link}
