"""Volunteer work rules (``work.*``): human-reviewed work only (01 §4.1, §5; 02 §4.5).

Three kinds of work count, and nothing else (never boosts, intros, answers,
merch or first events):

- an approved, non-automatic ``VolunteerRecognition`` for one of the seven
  approval-linked actions. A recognition has no review time, so its cursor is
  ``updated_at`` (an approval saves the row) and its month is the month of
  ``occurred_at``;
- approved manual volunteer time (``PointsRequest.manual_time``), for the
  request's ``native_recipient``, dated by ``approved_at``;
- an approved ``TaskAssignment``, dated by ``approved_at``, with its task
  award ledger row in place.

Self-approval fails closed: ``roo/manual_time.py:approve`` stores only the
approver's Slack id, so a request with no approver Slack id, or with the
recipient's own, is skipped; so is a task approved by its assignee. A refunded
ledger row undoes the work.
"""

from django.db.models import CharField, Exists, F, OuterRef, Q
from django.db.models.functions import Cast, TruncMonth

from ..approval_links import APPROVAL_LINKS
from .base import MELBOURNE, ReversibleCountRule, ReversibleFirstRule, ReversibleProgressRule, Source, threshold_crossings

AUTOMATIC_MARK = '"automatic": true'
RECOGNITION_TAG = "volunteer.recognition"
TIME_TAG = "roo.pointsrequest"
TASK_TAG = "roo.taskassignment"


def _recognition_model():
    from ...models import VolunteerRecognition

    return VolunteerRecognition


def _request_model():
    from roo.models import PointsRequest

    return PointsRequest


def _assignment_model():
    from roo.models import TaskAssignment

    return TaskAssignment


def reviewed_recognitions():
    from ...access import community_id

    return (_recognition_model().objects.filter(
        community=community_id(), status="approved", action_key__in=sorted(APPROVAL_LINKS),
    ).exclude(review_history__icontains=AUTOMATIC_MARK)
        .annotate(work_month=TruncMonth("occurred_at", tzinfo=MELBOURNE)))


def approved_time():
    """Approved manual time, not self-approved, whose ledger row was not refunded."""
    return (_request_model().objects.filter(
        status="approved", manual_time__isnull=False, approved_at__isnull=False, native_recipient__isnull=False,
        ledger_entry__isnull=False, ledger_entry__service_refunds__isnull=True,
    ).exclude(Q(approved_by_slack_id__isnull=True) | Q(approved_by_slack_id=""))
        .exclude(approved_by_slack_id=F("native_recipient__slack_id"))
        .annotate(work_month=TruncMonth("approved_at", tzinfo=MELBOURNE)))


def approved_tasks():
    """Approved task assignments, not approved by the assignee, with an unrefunded task award."""
    from roo.models import Ledger

    award = Ledger.objects.filter(
        reference_type="TASK_ASSIGNMENT", kind="EARN", reference_id=Cast(OuterRef("pk"), CharField()),
        service_refunds__isnull=True,
    )
    return (_assignment_model().objects.filter(assigned_user__isnull=False, approved_at__isnull=False)
            .exclude(approved_by_slack_id=F("assigned_user__slack_id"))
            .exclude(approved_by_slack_id=F("assigned_to_slack_id"))
            .filter(Exists(award))
            .annotate(work_month=TruncMonth("approved_at", tzinfo=MELBOURNE)))


def work_sources(unit=None):
    return (
        Source(RECOGNITION_TAG, _recognition_model, reviewed_recognitions, ts="updated_at", user="user_id", unit=unit),
        Source(TIME_TAG, _request_model, approved_time, ts="approved_at", user="native_recipient_id", unit=unit),
        Source(TASK_TAG, _assignment_model, approved_tasks, ts="approved_at", user="assigned_user_id", unit=unit),
    )


class HumanWorkFirst(ReversibleFirstRule):
    """``hello.deliver``: the member's first human-reviewed work outcome."""

    id = "work.human_work_first"
    badge = "hello.deliver"
    reason_code = "work_reversed"

    def sources(self):
        return work_sources()


class HumanWorkSixMonths(ReversibleCountRule):
    """``hello.steady``: human-reviewed work in six distinct calendar months (Melbourne)."""

    id = "work.human_work_six_months"
    single = (("hello.steady", 6),)
    reason_code = "work_reversed"

    def sources(self):
        return work_sources(unit="work_month")


class VolunteerTimeHours(ReversibleProgressRule):
    """``volunteer.time`` tiers 1, 10 and 50: hours of approved volunteer time (minutes summed)."""

    id = "work.volunteer_time_hours"
    badge_ids = ("volunteer.time",)
    reason_code = "refunded"

    def sources(self):
        return (Source(TIME_TAG, _request_model, approved_time, ts="approved_at", user="native_recipient_id",
                       extra=("manual_time__volunteer_minutes",)),)

    def crossings(self, rows):
        from ..catalogue import tiers

        minutes = []
        for row in rows:
            value = row["manual_time__volunteer_minutes"]
            minutes.append(value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0)
        return threshold_crossings(minutes, [("volunteer.time", hours * 60, hours) for hours in tiers("volunteer.time")])


class RooTasksApproved(ReversibleCountRule):
    """``roo.task`` tiers 1, 5 and 20: distinct tasks completed and approved."""

    id = "work.roo_tasks_approved"
    tiered_badge = "roo.task"
    reason_code = "refunded"

    def sources(self):
        return (Source(TASK_TAG, _assignment_model, approved_tasks, ts="approved_at", user="assigned_user_id",
                       unit="task_id"),)


RULES = (HumanWorkFirst(), HumanWorkSixMonths(), VolunteerTimeHours(), RooTasksApproved())
