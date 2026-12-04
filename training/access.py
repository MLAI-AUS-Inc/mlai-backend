"""Canonical membership and programme-scoped authority, independent of Volunteer."""
from urllib.parse import urlparse
from django.conf import settings
from django.contrib.auth import get_user_model
from community_chat.onboarding import require_community_access
from .contracts import TrainingError

CAPABILITIES=("view_roster","publish_courses","revoke_certifications")

def enabled():return getattr(settings,"COMMUNITY_CHAT_TRAINING_ENABLED",False) is True

def scope(user,*,feature=True):
    if feature and not enabled():raise TrainingError("training_disabled",404)
    if not getattr(user,"is_authenticated",False) or not user.is_active:raise TrainingError("not_authorised",403)
    require_community_access(user)
    community=getattr(settings,"COMMUNITY_CHAT_TRAINING_COMMUNITY","") or urlparse(settings.COMMUNITY_CHAT_RELAY_URL).hostname
    if not community:raise TrainingError("community_unavailable",503)
    return community

def granted(user,programme,capability):
    from .models import ProgrammeCapabilityGrant
    # Explicit programme grant only; global staff/rank/Django permissions never imply a programme role.
    return ProgrammeCapabilityGrant.objects.filter(programme=programme,user_id=user.pk,user__is_active=True,
        capability=capability,revoked_at__isnull=True).exists()

def programme_for(user,slug,*,include_disabled=False):
    from .models import Programme
    from .policies import policy_for
    community=scope(user)
    try:programme=Programme.objects.get(community=community,slug=slug)
    except Programme.DoesNotExist:raise TrainingError("programme_unavailable",404) from None
    policy=policy_for(programme)
    if not programme.enabled or not policy.enabled():
        if not include_disabled:raise TrainingError("programme_unavailable",404)
    if not programme.listed and not any(granted(user,programme,key) for key in CAPABILITIES):
        raise TrainingError("programme_unavailable",404)
    return programme

def capabilities(user,programme):
    from .policies import policy_for
    current=get_user_model().objects.filter(pk=user.pk,is_active=True).first()
    return {"can_train":bool(current and enabled() and programme.enabled and policy_for(programme).enabled()),
        **{"can_"+key:bool(current and granted(current,programme,key)) for key in CAPABILITIES}}

def require_capability(user,programme,key):
    scope(user)
    if programme.community!=scope(user) or not granted(user,programme,key):raise TrainingError("not_authorised",403)
