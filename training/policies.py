"""Small code-owned policy seam, not an arbitrary rules engine."""
from django.conf import settings
from django.utils.module_loading import import_string
from .contracts import validate_course,TrainingError

class StandardPolicy:
    @staticmethod
    def enabled():return True
    @staticmethod
    def validate(course,prerequisites):return validate_course(course)


def policy_for(programme):
    if programme.policy=="standard_v1":return StandardPolicy
    path=getattr(settings,"TRAINING_PROGRAMME_POLICIES",{}).get(programme.policy)
    if not path:raise TrainingError("programme_policy_unavailable",409)
    return import_string(path)
