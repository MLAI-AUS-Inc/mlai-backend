"""What a founder reads when something stops us: one reason, and what happens next.

The worker names a problem by its code. The sentence for it is here and nowhere else, so that the web app, the desktop
app, the phone and our messages all say the same.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, NamedTuple, Optional

HOSTS = {"vercel": "Vercel", "netlify": "Netlify", "cloudflare": "Cloudflare", "github_pages": "GitHub Pages", "render": "Render",
         "lovable": "Lovable"}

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
    "press_publish_at_host": _Said("It is in your code. {host} shows it to visitors once you press Publish there.", LINK, "Open {host}"),
    "site_does_not_build": _Said("The newest version of your own code doesn't build at {host}, so we changed nothing. "
                                 "We try again by ourselves once it does.", LINK, "See what {host} says"),
    "host_refused": _Said("{host} doesn't accept changes from your GitHub account for this website. Allow it there, and we carry on by ourselves.",
                          LINK, "Open {host}"),
    # Nobody can.
    "outside_system": _Said("Your articles live in another system and not in your website's code, so we can't add them for you."),
    # We have to.
    "host_could_not_build": _Said("{host} couldn't build your website with this change, so it isn't on your website. We are looking into it."),
    "not_seen_live": _Said("It is in your website's code, but the page doesn't show yet. We keep looking and tell you when it does."),
    "our_machine": _Said("Something went wrong on our side. Nothing is lost, and we are on it."),
    "needs_a_person": _Said("This needs a person at MLAI. We have been told, and you don't have to do anything."),
}
FOUNDER = frozenset(code for code, said in PROBLEMS.items() if said.does)
#: Where a founder finds their website at a host, when the host gave us no link of its own.
_AT_HOST = {"vercel": "https://vercel.com/dashboard", "netlify": "https://app.netlify.com/", "cloudflare": "https://dash.cloudflare.com/",
            "lovable": "https://lovable.dev/projects", "render": "https://dashboard.render.com/"}


def host_name(host: str) -> str:
    return HOSTS.get(host, "your host")


def said(problem: str, *, host: str = "", link: str = "") -> Dict[str, Any]:
    """``{"words", "action"}`` for one problem. ``action`` is the one thing to press, or None."""
    found = PROBLEMS.get(problem) or PROBLEMS["needs_a_person"]
    link = link or (_AT_HOST.get(host, "") if "{host}" in found.button else "")

    def fill(text: str) -> str:
        text = text.replace("{host}", host_name(host))
        return text[:1].upper() + text[1:]

    return {"words": fill(found.words), "action": action(found.does, fill(found.button), link)}


def action(does: str, text: str, link: str = "") -> Optional[Dict[str, str]]:
    if does in ("", AGAIN) or does == LINK and not link:
        return None
    return {"does": does, "text": text, "link": link}
