"""Freeze the reviewed destinations and distinguish the actual outcome from the original request."""


def snapshot(choice, listing):
    """The reviewed list ends with the proposed listing's routes. Keep its extent outside the worker plan."""
    count = max(1, len(listing.made.get("addresses") or ())) if listing else 0
    return {"list": choice["list"], "retained": choice["retained"], "listingCount": count}


def completed(answer, review, result, *, disconnect, keep):
    """A listing with the founder's own content can be discovered only during repository reconciliation."""
    pages, retained = review.get("list") or [], review.get("retained") or []
    count = review.get("listingCount") or 0
    if count and result.get("articles_page") == "theirs":
        retained = [*retained, *pages[-count:]]
        pages = pages[:-count]
    if keep:
        title = "Website disconnected. Pages kept in your code." if retained else "Website disconnected"
        words = "You can reconnect to publish again."
    elif retained and not pages and result.get("articles_page") == "theirs":
        title = "Website disconnected. Articles page kept." if disconnect else "Your articles page stayed"
        words = "Your own content is still in your code."
    elif result.get("still_shown"):
        title = "Website disconnected. Your site is updating." if disconnect else "Files removed. Your site is updating."
        words = "Visitors may still see the previous version. Open the listed pages once your host finishes updating. If the content remains, ask your website manager to check the update."
    elif result.get("opened") is True and pages and all(row["link"] and row["link"] in (result.get("verified_removed") or ()) for row in pages):
        title = "Website disconnected. Removal verified." if disconnect else "Removal verified"
        words = "We checked the listed public addresses and confirmed the content was removed."
    else:
        title = "Website disconnected. Check the public pages." if disconnect else "Check the public pages"
        words = "The request finished. We couldn’t verify every public address. Open each listed page. If removed content still appears, ask your website manager to check the update."
    if result.get("articles_page") == "theirs" and pages:
        words += " Your articles page stayed because it contains your own content."
    if result.get("daily_stopped"):
        words += " Daily topic discovery stopped."
    if result.get("research_paused"):
        words += " Active research schedules were paused."
    words += " Your private drafts stay in MLAI."
    if disconnect:
        words += " Your GitHub app permissions are separate. Reconnect to manage your site again."
        if result.get("cleanup_unconfirmed"):
            words += " Check GitHub for unfinished MLAI requests."
    else:
        words += " Your website is still connected."
    return {**answer, "title": title, "words": words, "list": pages, "retained": retained}
