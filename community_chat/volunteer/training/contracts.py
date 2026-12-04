"""Volunteer policy layered over reusable scoring and revision contracts."""
from training.contracts import *
from training.contracts import validate_course as validate_generic_course
from datetime import time
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError

def validate_course(course):
    validate_generic_course(course)
    if course.track not in {"ethics","events"}:raise TrainingError("track_unpublished",409)
    if course.track=="ethics" and (len(course.steps)!=5 or any(not s.required or len(s.questions)!=1 for s in course.steps) or course.passing_score not in (None,5)):
        raise TrainingError("ethics_requires_five_checks",409)
    if course.track=="events" and (len(course.steps)!=7 or any(not s.required or not s.questions for s in course.steps)):
        raise TrainingError("events_requires_seven_chapters",409)
    return course

def score_ethics(course,responses):
    validate_course(course)
    if course.track!="ethics":raise TrainingError("ethics_version_required")
    return score_assessment(course,responses)

def availability_payload(data):
    if not isinstance(data, dict) or set(data) - {"status", "timezone", "windows"}:
        raise TrainingError("invalid_availability")
    state, timezone = data.get("status"), data.get("timezone")
    windows = data.get("windows", [])
    if state not in {"not_provided", "provided", "unavailable"} or not isinstance(timezone, str) or len(timezone) > 64:
        raise TrainingError("invalid_availability")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise TrainingError("invalid_timezone") from None
    if not isinstance(windows, list) or len(windows) > 21 or state != "provided" and windows:
        raise TrainingError("invalid_availability_windows")
    result = []
    for window in windows:
        if not isinstance(window, dict) or set(window) - {"weekday", "start", "end"}:
            raise TrainingError("invalid_availability_windows")
        day = window.get("weekday")
        start, end = window.get("start"), window.get("end")
        if type(day) is not int or not 0 <= day <= 6 or (start is None) != (end is None):
            raise TrainingError("invalid_availability_windows")
        if start is not None:
            if not all(isinstance(value, str) and re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", value) for value in [start, end]):
                raise TrainingError("invalid_availability_windows")
            try:
                if time.fromisoformat(start) >= time.fromisoformat(end):
                    raise ValueError()
            except ValueError:
                raise TrainingError("invalid_availability_windows") from None
        for previous in result:
            if previous["weekday"] == day and (start is None or previous["start"] is None
                    or start < previous["end"] and end > previous["start"]):
                raise TrainingError("overlapping_availability")
        result.append({"weekday": day, "start": start, "end": end})
    return {"status": state, "timezone": timezone, "windows": sorted(result, key=lambda item: (item["weekday"], item["start"] or ""))}

# Volunteer callers retain policy checks; the shared engine is deliberately generic.
from training.contracts import completion_ready as generic_completion_ready

def completion_ready(course,accepted_step_ids):
    validate_course(course)
    return generic_completion_ready(course,accepted_step_ids)
