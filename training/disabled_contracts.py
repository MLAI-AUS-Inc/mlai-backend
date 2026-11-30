"""Model-free disabled projections; importing these cannot register training models."""
import re
import uuid
from .contracts import TrainingError


def summary(user, community, relay_url, *, volunteer=False):
    common={"enabled":False,"account_id":str(user.pk),
        "member_id":str(user.community_chat_profile_id),"community_id":community,"relay_url":relay_url}
    if volunteer:
        return {**common,"ethics":None,"tracks":[],"certifications":[],"restrictions":[],
            "capabilities":{key:False for key in ("can_train","can_view_training_roster","can_view_training_contacts",
                "can_manage_volunteer_briefings","can_revoke_certifications","can_publish_training")}}
    return {**common,"programme":None,"assessments":[],"courses":[],"certifications":[],
        "capabilities":{key:False for key in ("can_train","can_view_roster","can_publish_courses","can_revoke_certifications")}}


def badges(member_ids=None, public_keys=None):
    if (member_ids is None)==(public_keys is None):raise TrainingError("invalid_badge_selector")
    values=public_keys if public_keys is not None else member_ids
    if not isinstance(values,list) or not 1<=len(values)<=50:raise TrainingError("invalid_member_ids")
    normalized=[]
    for value in values:
        if public_keys is not None:
            if not isinstance(value,str) or not re.fullmatch(r"[0-9a-fA-F]{64}",value):raise TrainingError("invalid_public_keys")
            identifier=value.lower()
        else:
            try:
                identifier=str(uuid.UUID(value))
                if identifier!=value.lower():raise ValueError()
            except (ValueError,TypeError,AttributeError):raise TrainingError("invalid_member_ids") from None
        if identifier not in normalized:normalized.append(identifier)
    field="public_key" if public_keys is not None else "member_id"
    return {"results":[{field:identifier,"certifications":[]} for identifier in normalized]}
