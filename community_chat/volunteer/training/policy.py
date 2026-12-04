"""Volunteer-specific admission/content policy; reusable training has no fixed quiz counts."""
from django.conf import settings
from .contracts import validate_course,TrainingError

class VolunteerPolicy:
    @staticmethod
    def enabled():
        return getattr(settings,"COMMUNITY_CHAT_VOLUNTEER_ENABLED",False) is True and getattr(settings,"COMMUNITY_CHAT_VOLUNTEER_TRAINING_ENABLED",False) is True
    @staticmethod
    def validate(course,prerequisites):
        validate_course(course)
        if course.track=="events" and (len(prerequisites)!=1 or prerequisites[0].course.key!="ethics"):
            raise TrainingError("ethics_version_required",409)
        if course.track=="ethics" and prerequisites:raise TrainingError("invalid_ethics_prerequisite")
        return course
