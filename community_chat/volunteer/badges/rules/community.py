"""Community rules (``community.*``). First wave: the approved introduction."""

from .base import Hit, Reversal, Rule, earlier_holders, first_rows, keyset, page, reason_for

INTRO_ACTION = "introduce_yourself"


class IntroApproved(Rule):
    """``hello.intro``: the member's first approved ``introduce_yourself`` recognition.

    The recognition has no review timestamp, so the cursor is ``updated_at``
    (an approval saves the row) and the badge is dated by the introduction's
    ``occurred_at``. A row updated again later is seen again; the held check
    and the "first" check make that a no-op.
    """

    id = "community.intro_approved"
    version = 1
    badge_ids = ("hello.intro",)

    def source_model(self):
        from ...models import VolunteerRecognition

        return VolunteerRecognition

    def qualifying(self):
        from ...access import community_id

        return self.source_model().objects.filter(
            community=community_id(), action_key=INTRO_ACTION, status="approved",
        )

    def scan(self, *, after, until, limit):
        base = self.qualifying()
        rows = list(keyset(base, "updated_at", after, until)
                    .values("pk", "updated_at", "occurred_at", "user_id")[:limit + 1])
        rows, cursor, more = page(rows, limit, "updated_at")
        earlier = earlier_holders(base, "user_id", "occurred_at", rows, "user_id", "occurred_at")
        hits = [
            Hit(row["user_id"], "hello.intro", None, min(row["occurred_at"], row["updated_at"]),
                f"volunteer.recognition:{row['pk']}", reason_for("hello.intro"))
            for row in first_rows(rows, "user_id", earlier)
        ]
        return hits, cursor, more

    def reversals(self, *, holders):
        """The introduction was reversed: no approved introduction is left."""
        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        still = set(self.qualifying().filter(user_id__in=sorted(user_ids)).values_list("user_id", flat=True))
        return [Reversal(user_id, badge_id, tier, "reversed")
                for user_id, badge_id, tier in holders if user_id not in still]


RULES = (IntroApproved(),)
