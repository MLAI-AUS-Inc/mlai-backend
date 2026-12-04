"""Pure validation and private scoring. No Django, persistence or providers."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import time
import hashlib
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class TrainingError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class Option:
    id: str
    label: str


@dataclass(frozen=True)
class Question:
    id: str
    prompt: str
    options: tuple[Option, ...]
    correct_option: str
    feedback: str

    def public(self):
        return {"id": self.id, "prompt": self.prompt, "options": [asdict(item) for item in self.options]}


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    body: str
    questions: tuple[Question, ...]
    required: bool = True
    requires_acknowledgement: bool = False

    def public(self):
        return {"id": self.id, "title": self.title, "body": self.body,
                "questions": [question.public() for question in self.questions],
                "required": self.required, "requires_acknowledgement": self.requires_acknowledgement}


@dataclass(frozen=True)
class Course:
    track: str
    version: str
    title: str
    summary: str
    estimated_minutes: int
    steps: tuple[Step, ...]
    passing_score: int | None = None

    @property
    def digest(self):
        return digest(asdict(self))


def digest(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (ValueError, TypeError) as error:
        raise TrainingError("invalid_training_request") from error
    return hashlib.sha256(raw.encode()).hexdigest()


def validate_course(course: Course):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}",course.track):raise TrainingError("invalid_course_key")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", course.version) or not course.title.strip():
        raise TrainingError("invalid_course_version")
    if not course.steps or not any(step.required for step in course.steps):
        raise TrainingError("empty_required_course", 409)
    step_ids, questions = set(), set()
    for step in course.steps:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", step.id) or step.id in step_ids or not step.title.strip() or not step.body.strip():
            raise TrainingError("invalid_course_step")
        step_ids.add(step.id)
        if step.required and not step.questions and not step.requires_acknowledgement:
            raise TrainingError("required_checks_missing", 409)
        for question in step.questions:
            options = {option.id for option in question.options}
            if (question.id in questions or not question.id or not question.prompt.strip()
                    or not 2 <= len(options) <= 8 or len(options) != len(question.options)
                    or question.correct_option not in options or not question.feedback.strip()
                    or any(not option.id or not option.label.strip() for option in question.options)):
                raise TrainingError("invalid_course_question")
            questions.add(question.id)
    total=len(questions)
    if course.passing_score is not None and (type(course.passing_score) is not int or not 1<=course.passing_score<=total):
        raise TrainingError("invalid_passing_score")
    return course


def score_questions(questions, responses):
    if not isinstance(responses, dict) or set(responses) != {question.id for question in questions}:
        raise TrainingError("complete_responses_required")
    feedback, score = [], 0
    for question in questions:
        response = responses[question.id]
        if not isinstance(response, str) or response not in {option.id for option in question.options}:
            raise TrainingError("invalid_question_option")
        correct = response == question.correct_option
        score += int(correct)
        feedback.append({"question_id": question.id, "correct": correct, "message": question.feedback})
    return {"score": score, "total": len(questions), "passed": bool(questions) and score == len(questions), "feedback": feedback}


def score_assessment(course,responses):
    validate_course(course)
    questions=tuple(question for step in course.steps for question in step.questions)
    if not questions:raise TrainingError("assessment_checks_required")
    result=score_questions(questions,responses)
    result["required_score"]=course.passing_score if course.passing_score is not None else len(questions)
    result["passed"]=result["score"]>=result["required_score"]
    return result


def score_step(step, data):
    if not isinstance(data, dict) or set(data) - {"responses", "acknowledged"}:
        raise TrainingError("invalid_step_submission")
    if "acknowledged" in data and type(data["acknowledged"]) is not bool:
        raise TrainingError("invalid_acknowledgement")
    result = score_questions(step.questions, data.get("responses"))
    if not step.questions:result["passed"]=True
    if step.requires_acknowledgement and data.get("acknowledged") is not True:
        result["passed"] = False
        result["feedback"].append({"question_id": "acknowledgement", "correct": False,
                                   "message": "Acknowledge this required learning step."})
    return result


def completion_ready(course, accepted_step_ids):
    validate_course(course)
    known = {step.id for step in course.steps}
    accepted = set(accepted_step_ids)
    if accepted - known:
        raise TrainingError("unknown_course_step", 409)
    required = {step.id for step in course.steps if step.required}
    return bool(required) and required <= accepted


def revision_from_header(value, *, creating=False):
    if not isinstance(value, str) or not re.fullmatch(r'"(?:0|[1-9][0-9]{0,9})"', value):
        raise TrainingError("if_match_required", 428)
    revision = int(value[1:-1])
    if creating and revision != 0:
        raise TrainingError("revision_conflict", 409)
    return revision


def idempotency_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", value):
        raise TrainingError("idempotency_key_required")
    return value


