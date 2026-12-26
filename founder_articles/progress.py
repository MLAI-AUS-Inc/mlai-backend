"""How far the writing of an article is, in lines that a founder can follow while they wait.

The writer's steps are our business. A founder sees the few things that happen to their article, and which one it is at.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Iterable, List, Mapping

from django.utils import timezone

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
# What a founder reads in place of the line that an article stands at. A service of ours being out says nothing about a topic.
_HELD_UP = {"DATAFORSEO_UNAVAILABLE": "Waiting for our search service. We keep trying by ourselves",
            "OPENAI_UNAVAILABLE": "Waiting for our writing service. We keep trying by ourselves"}
_IN_LINE = "Waiting for its turn. Other articles are being written right now"
_A_MOMENT = timedelta(minutes=2)        # Between two steps, before we say so.


def lines(run) -> List[Dict[str, Any]]:
    """The lines and where each stands, as the progress page of the apps reads them."""
    rows, stopped = list(run.steps.values_list("step_key", "status", "completed_at")), run.status in _STOPPED
    steps = {name: status for name, status, _ in rows}
    at = -1 if run.status in _WAITING else len(LINES) if run.status == "completed" else _stopped_at(steps) if stopped else _at(steps)
    now, later = (("failed", "Stopped here"), ("pending", None)) if stopped else (("running", "Now"), ("pending", "Up next"))
    why, in_line = "" if stopped else getattr(run, "held_up", ""), _in_line(run, rows)
    shown = []
    for index, (name, words, _) in enumerate(LINES):
        status, standing = ("completed", "Done") if index < at else now if index == at else later
        words = words if index != at else _IN_LINE if in_line else why or words
        shown.append({"id": name, "status": status, "copy": {"headline": words, "body": standing, "button": None}})
    return shown


def held_up(run) -> str:
    """Why an article stands still that is tried again, when that isn't its own fault. Empty for all others."""
    from content_factory.founder_journey_alerts import run_stop_code

    return _HELD_UP.get(run_stop_code(run.result), "") if run.status in ("failed", "blocked") else ""


def doing(run) -> str:
    """What is happening to the article at this moment. Empty while it waits for its turn to begin."""
    return next((line["copy"]["headline"] for line in lines(run) if line["status"] == "running"), "")


def _in_line(run, rows: Iterable[tuple]) -> bool:
    """Between two steps an article waits until one of the few places is free that all articles share."""
    ended, states = [at for _, _, at in rows if at], {status for _, status, _ in rows}
    return (run.status == "running" and "pending" in states and states <= {"completed", "skipped", "pending"} and bool(ended)
            and max(ended) < timezone.now() - _A_MOMENT and type(run).objects.filter(status="running").exclude(pk=run.pk).exists())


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
