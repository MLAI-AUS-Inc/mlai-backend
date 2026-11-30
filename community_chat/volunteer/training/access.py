"""Volunteer operational capabilities are explicit grants on its training programme."""
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from training import access as shared
from training.contracts import TrainingError
from .policy import VolunteerPolicy

PERMISSIONS={"can_view_training_roster":"view_roster","can_view_training_contacts":"view_contacts",
    "can_manage_volunteer_briefings":"manage_briefings","can_revoke_certifications":"revoke_certifications","can_publish_training":"publish_courses"}

def enabled():return shared.enabled() and VolunteerPolicy.enabled()

def scope(user,*,feature=True):
    if feature and not enabled():raise TrainingError("volunteer_training_disabled",404)
    return shared.scope(user,feature=feature)

def capabilities(user):
    flags={key:False for key in PERMISSIONS}
    if not enabled():return {"can_train":False,**flags}
    programme=shared.programme_for(user,"volunteer")
    return {"can_train":True,**{key:shared.granted(user,programme,value) for key,value in PERMISSIONS.items()}}

def require_capability(user,key):
    scope(user)
    if not capabilities(user).get(key):raise TrainingError("not_authorised",403)

def restricted_user_ids(community):
    from .models import Restriction
    return Restriction.objects.filter(community=community,active=True).filter(Q(ends_at__isnull=True)|Q(ends_at__gt=timezone.now())).values_list("user_id",flat=True)
