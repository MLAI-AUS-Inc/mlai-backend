"""How far the writing of an article is, in lines that a founder can follow while they wait.

The writer's steps are our business. A founder sees the few things that happen to their article, and which one it is at.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

# What happens to an article, in order, and the steps of the writer behind it.
LINES = (
    ("reading", "Reading what others wrote about this topic", ("fetch_org_config", "load_context", "discover_research_landscape")),
    ("facts", "Collecting facts and sources", ("collect_research_bundle",)),
    ("plan", "Planning the article", ("plan_article",)),
    ("words", "Writing it and checking the facts", ("assemble_article",)),
    ("pictures", "Making the pictures", ("plan_resource_asset", "generate_resource_pdf", "generate_content_images")),
    ("ready", "Getting it ready for you to read", ("package_content_delivery", "finalize")),
)
_WAITING = ("queued", "pending")
_STOPPED = ("failed", "blocked", "cancelled", "denied")
# An article is finished without these when they fail. Any other step that failed is tried again.
_EXTRAS = ("plan_resource_asset", "generate_resource_pdf", "generate_content_images")
# What a founder reads in place of the line that an article stands at. Our search service being out says nothing about a topic.
_HELD_UP = {"DATAFORSEO_UNAVAILABLE": "Waiting for our search service. We keep trying by ourselves"}
_ENDED = {"DATAFORSEO_UNAVAILABLE": "Our search service didn't answer, so there was nothing to write from",
          "INSUFFICIENT_SOURCE_SUPPORT": "There were too few good sources about this topic"}
_SEARCHING = ("reading", "facts")


def lines(run) -> List[Dict[str, Any]]:
    """The lines and where each stands, as the progress page of the apps reads them."""
    steps, stopped = dict(run.steps.values_list("step_key", "status")), run.status in _STOPPED
    at = -1 if run.status in _WAITING else len(LINES) if run.status == "completed" else _stopped_at(steps) if stopped else _at(steps)
    now, later = (("failed", "Stopped here"), ("pending", None)) if stopped else (("running", "Now"), ("pending", "Up next"))
    why = _why(run, _ENDED) if stopped else getattr(run, "held_up", "")
    shown = []
    for index, (name, words, _) in enumerate(LINES):
        status, standing = ("completed", "Done") if index < at else now if index == at else later
        words = why if why and index == at and name in _SEARCHING else words
        shown.append({"id": name, "status": status, "copy": {"headline": words, "body": standing, "button": None}})
    return shown


def held_up(run) -> str:
    """Why an article stands still that is tried again, when that isn't its own fault. Empty for all others."""
    return _why(run, _HELD_UP)


def _why(run, words: Mapping[str, str]) -> str:
    return words.get(str((run.result or {}).get("error_code") or ""), "") if run.status in ("failed", "blocked") else ""


def doing(run) -> str:
    """What is happening to the article at this moment. Empty while it waits for its turn."""
    return next((line["copy"]["headline"] for line in lines(run) if line["status"] == "running"), "")


def _at(steps: Mapping[str, str]) -> int:
    """The furthest line that was begun, or the one after it when nothing in it is left to do. The last one stays until
    the article can be opened."""
    begun = [index for index, (_, _, names) in enumerate(LINES) if any(steps.get(name, "pending") != "pending" for name in names)]
    if not begun:
        return 0
    done = all(steps.get(name, "completed") in ("completed", "skipped", *(("failed",) if name in _EXTRAS else ()))
               for name in LINES[begun[-1]][2])
    return min(begun[-1] + done, len(LINES) - 1)


def _stopped_at(steps: Mapping[str, str]) -> int:
    held = [index for index, (_, _, names) in enumerate(LINES) if any(steps.get(name) in ("failed", "blocked", "cancelled") for name in names)]
    return held[0] if held else _at(steps)
