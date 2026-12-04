"""Volunteer DTO/policy and operational adapters over shared training authority."""
from copy import deepcopy
from urllib.parse import urlsplit
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from training import services as core
from training.models import Programme,Course,CourseVersion,Certification,Enrollment
from . import access
from .contracts import TrainingError,availability_payload
from .models import Availability,Restriction,EventBriefing,BriefingAccess

SLUG="volunteer"
iso=core.iso
etag=core.etag
check_body=core.check_body


def programme(community):
    try:return Programme.objects.get(community=community,slug=SLUG)
    except Programme.DoesNotExist:raise TrainingError("programme_unavailable",404) from None


def audit(user,community,*args,**kwargs):return core.audit(user,programme(community),*args,**kwargs)


def mutation(user,operation,scope,key,expected,data,perform,*,authorize=None,creating=False):
    community=access.scope(user);p=core.access.programme_for(user,SLUG)
    replay=None
    if operation=="briefing":replay=lambda actor:get_briefing(actor,scope,manage=True)
    elif operation=="briefing_access":replay=lambda actor:briefing_access(actor,scope)
    return core.mutation(user,p,operation,scope,key,expected,data,lambda actor,revision:perform(actor,community,revision),
        authorize=authorize,creating=creating,replay=replay)


def active_certificates(community):return core.active_certificates(programme(community),public=True)


def certificate_dto(record):
    result=core.certificate_dto(record)
    result["track"]=result["course_key"]
    first=record.course_version.prerequisites.select_related("required_version").first()
    result["ethics_version"]=first.required_version.version if first else None
    return result


def legacy_enrollment(value):
    result=deepcopy(value);result["track"]=result["course_key"]
    if result.get("certification"):result["certification"]["track"]=result["certification"]["course_key"]
    return result


def enrollment_for(user,identifier,community,*,lock=False):return core.enrollment_for(user,identifier,programme(community),lock=lock)
def enrollment_dto(record):return legacy_enrollment(core.enrollment_dto(record))


def summary(user):
    community=access.scope(user,feature=False)
    base={"enabled":False,"account_id":str(user.pk),"member_id":str(user.community_chat_profile_id),"community_id":community,"relay_url":settings.COMMUNITY_CHAT_RELAY_URL}
    if not access.enabled():return {**base,"ethics":None,"tracks":[],"certifications":[],"restrictions":[],"capabilities":{"can_train":False,**{k:False for k in access.PERMISSIONS}}}
    result=core.summary(user,SLUG)
    courses=result["courses"]
    events=next((row for row in courses if row["key"]=="events"),None)
    prerequisite=events["prerequisites"][0]["course_version_id"] if events and events["prerequisites"] else None
    ethics=next((a for a in result["assessments"] if a["version_id"]==prerequisite),None) if prerequisite else next(iter(result["assessments"]),None)
    tracks=[row for row in courses if row["key"]=="events"]
    if not tracks:tracks=[{"key":"events","title":"Events","status":"unpublished","version_id":None,"version":None,"estimated_minutes":None,"enrollment_id":None,"revision":0,"completed_steps":0,"total_steps":0,"can_enroll":False}]
    tracks.append({"key":"tech","title":"Tech","status":"coming_soon","version_id":None,"version":None,"estimated_minutes":None,"enrollment_id":None,"revision":0,"completed_steps":0,"total_steps":0,"can_enroll":False})
    restricted=Restriction.objects.filter(community=community,user=user,active=True).filter(Q(ends_at__isnull=True)|Q(ends_at__gt=timezone.now())).exists()
    return {**base,"enabled":True,"ethics":ethics,"tracks":tracks,"certifications":[{**c,"track":c["course_key"]} for c in result["certifications"]],
        "restrictions":["training_invitation_restricted"] if restricted else [],"capabilities":access.capabilities(user)}


def ethics_attempt(user,data,key,expected):
    result=core.assessment_attempt(user,SLUG,data,key,expected)
    return {**result,"ethics_version_id":result["assessment_version_id"]}


def enroll(user,data,key,expected):
    check_body(data,{"track","version_id"})
    if data.get("track")!="events":raise TrainingError("track_unpublished",409)
    return legacy_enrollment(core.enroll(user,SLUG,{"course_key":data["track"],"version_id":data.get("version_id")},key,expected))


def submit_step(user,identifier,step_key,data,key,expected):return legacy_enrollment(core.submit_step(user,SLUG,identifier,step_key,data,key,expected))


def complete(user,identifier,data,key,expected):
    result=core.complete(user,SLUG,identifier,data,key,expected)
    return {**result,"enrollment":legacy_enrollment(result["enrollment"]),"certification":{**result["certification"],"track":result["certification"]["course_key"]}}


def revoke(user,identifier,data,key,expected):
    result=core.revoke(user,SLUG,identifier,data,key,expected)
    return {**result,"certification":{**result["certification"],"track":result["certification"]["course_key"]}}


def create_draft_course(user,course,*,ethics_version=None):
    p=core.access.programme_for(user,SLUG)
    return core.create_draft_course(user,p,course,kind="assessment" if course.track=="ethics" else "course",prerequisites=[ethics_version] if ethics_version else [])


def publish_course(user,identifier):return core.publish_course(user,core.access.programme_for(user,SLUG),identifier)


def availability_dto(record=None):
    return {"status":record.status if record else "not_provided","timezone":record.timezone if record else "UTC","windows":record.windows if record else [],"revision":record.revision if record else 0,"etag":etag(record.revision if record else 0)}


def get_availability(user):
    community=access.scope(user)
    return availability_dto(Availability.objects.filter(user=user,community=community).first())


def put_availability(user,data,key,expected):
    clean=availability_payload(data)
    def perform(actor,community,revision):
        record=Availability.objects.select_for_update().filter(user=actor,community=community).first()
        if (record.revision if record else 0)!=revision:raise TrainingError("revision_conflict",409)
        if record is None:record=Availability(user=actor,community=community,revision=0)
        for field,value in clean.items():setattr(record,field,value)
        record.revision+=1;record.save()
        return availability_dto(record)
    return mutation(user,"availability","self",key,expected,data,perform)


def badges(user,member_ids=None,public_keys=None):
    import uuid,re
    community=access.scope(user,feature=False)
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
    result={identifier:{field:identifier,"certifications":[]} for identifier in normalized}
    if not access.enabled():return {"results":list(result.values())}
    certificates=active_certificates(community)
    if public_keys is None:
        pairs=[(str(record.user.community_chat_profile_id),record) for record in certificates.filter(user__community_chat_profile_id__in=normalized)]
    else:
        from community_chat.models import CommunityChatDevice
        bindings={key:set() for key in normalized}
        for key,member in CommunityChatDevice.objects.filter(public_key__in=normalized,status="verified",revoked_at__isnull=True,
            verified_at__isnull=False,user__is_active=True,user__community_member_profile__status="approved",user__email_verified_at__isnull=False).values_list("public_key","user_id"):
            bindings[key.lower()].add(member)
        exact={key:next(iter(members)) for key,members in bindings.items() if len(members)==1}
        by_member={}
        for record in certificates.filter(user_id__in=set(exact.values())).order_by("user_id","course__key","-issued_at"):
            by_member.setdefault(record.user_id,[]).append(record)
        pairs=[(key,record) for key,member in exact.items() for record in by_member.get(member,[])]
    for identifier,record in pairs:
        certificate=certificate_dto(record)
        result[identifier]["certifications"].append({key:certificate[key] for key in (
            "id","track","label","course_version","issued_at","expires_at","status","revision")})
    return {"results":list(result.values())}


def roster(user,*,track="events",availability=None,offset=0,limit=20):
    access.require_capability(user,"can_view_training_roster");community=access.scope(user)
    if track not in {"events","tech","both"} or availability not in {None,"provided","not_provided","unavailable"}:
        raise TrainingError("invalid_roster_filter")
    if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=50:
        raise TrainingError("invalid_pagination")
    certs=active_certificates(community)
    users=get_user_model().objects.filter(is_active=True,community_member_profile__status="approved",email_verified_at__isnull=False).exclude(pk__in=access.restricted_user_ids(community))
    if track=="both":
        for key in ("events","tech"):users=users.filter(pk__in=certs.filter(course__key=key).values("user_id"))
    else:users=users.filter(pk__in=certs.filter(course__key=track).values("user_id"))
    if availability in {"provided","unavailable"}:
        users=users.filter(pk__in=Availability.objects.filter(community=community,status=availability).values("user_id"))
    elif availability=="not_provided":
        users=users.exclude(pk__in=Availability.objects.filter(community=community).exclude(status="not_provided").values("user_id"))
    selected=list(users.order_by("id")[offset:offset+limit+1]);more=len(selected)>limit;selected=selected[:limit]
    contacts=access.capabilities(user)["can_view_training_contacts"]
    result=[]
    for member in selected:
        row={"member_id":str(member.community_chat_profile_id),"account_id":str(member.pk),"display_name":member.full_name,
            "certifications":[certificate_dto(record) for record in certs.filter(user=member)],
            "availability":availability_dto(Availability.objects.filter(community=community,user=member).first())}
        if contacts:row["contact"]={"email":member.email,"phone":member.phone}
        result.append(row)
    from urllib.parse import urlencode
    query={"track":track,"offset":offset+limit,"limit":limit}
    if availability:query["availability"]=availability
    return {"results":result,"next":"?"+urlencode(query) if more else None}


BRIEFING_FIELDS={"owner_id","venue","access_notes","arrival_checkin","supplies","run_sheet_url","task_sheet_url",
                 "lead_and_backups","incident_route","instructions","reviewed_at","published"}
BRIEFING_REQUIRED=("venue","access_notes","arrival_checkin","supplies","run_sheet_url","task_sheet_url",
                   "lead_and_backups","incident_route","owner_id","reviewed_at")


def briefing_ready(record):
    missing=[field for field in BRIEFING_REQUIRED if not getattr(record,field,None)]
    return {"ready":not missing,"missing":missing}


def briefing_dto(record,user):
    caps=access.capabilities(user)
    result={"event_id":record.event_id,"revision":record.revision,"etag":etag(record.revision),"owner_id":str(record.owner_id),
        "venue":record.venue,"access_notes":record.access_notes,"arrival_checkin":record.arrival_checkin,"supplies":record.supplies,
        "run_sheet_url":record.run_sheet_url,"task_sheet_url":record.task_sheet_url,"incident_route":record.incident_route,
        "instructions":record.instructions,"reviewed_at":iso(record.reviewed_at),"published":record.published,
        "readiness":briefing_ready(record),"can_edit":caps["can_manage_volunteer_briefings"],"can_view_contacts":caps["can_view_training_contacts"]}
    if caps["can_view_training_contacts"]:result["lead_and_backups"]=record.lead_and_backups
    return result


def existing_event(event_id,community):
    from ..models import VolunteerOpportunity
    if not isinstance(event_id,str) or not 1<=len(event_id)<=200 or not VolunteerOpportunity.objects.filter(
        community=community,kind="event",event_id=event_id).exists():raise TrainingError("event_not_found",404)


def get_briefing(user,event_id,*,manage=False):
    community=access.scope(user)
    if manage:access.require_capability(user,"can_manage_volunteer_briefings")
    existing_event(event_id,community)
    record=EventBriefing.objects.filter(community=community,event_id=event_id).first()
    if record is None:
        if manage:
            return {"event_id":event_id,"revision":0,"etag":etag(0),"owner_id":str(user.pk),"venue":"","access_notes":"","arrival_checkin":"",
                "supplies":"","run_sheet_url":"","task_sheet_url":"","incident_route":"","instructions":"","reviewed_at":None,
                "published":False,"readiness":{"ready":False,"missing":list(BRIEFING_REQUIRED)},"can_edit":True,
                "can_view_contacts":access.capabilities(user)["can_view_training_contacts"]}
        raise TrainingError("briefing_not_found",404)
    manager=access.capabilities(user)["can_manage_volunteer_briefings"]
    if not manager and (not record.published or not BriefingAccess.objects.filter(briefing=record,user=user,revoked_at__isnull=True).exists()):
        raise TrainingError("briefing_not_found",404)
    return briefing_dto(record,user)


def validated_briefing(data,user):
    check_body(data,BRIEFING_FIELDS)
    clean={}
    for field in BRIEFING_FIELDS-{"owner_id","lead_and_backups","reviewed_at","published"}:
        if field not in data:continue
        if not isinstance(data[field],str) or len(data[field])>(2000 if field.endswith("_url") else 8000):raise TrainingError("invalid_briefing")
        value=data[field].strip()
        if field.endswith("_url") and value:
            try:url=urlsplit(value)
            except ValueError:raise TrainingError("invalid_briefing_url") from None
            if url.scheme!="https" or not url.hostname or url.username or url.password:raise TrainingError("invalid_briefing_url")
        clean[field]=value
    if "published" in data:
        if type(data["published"]) is not bool:raise TrainingError("invalid_briefing")
        clean["published"]=data["published"]
    if "reviewed_at" in data:
        try:value=parse_datetime(data["reviewed_at"]) if isinstance(data["reviewed_at"],str) else None
        except ValueError:value=None
        if value is None or timezone.is_naive(value) or value>timezone.now():raise TrainingError("invalid_review_date")
        clean["reviewed_at"]=value
    if "lead_and_backups" in data:
        access.require_capability(user,"can_view_training_contacts")
        contacts=data["lead_and_backups"]
        if not isinstance(contacts,list) or len(contacts)>12:raise TrainingError("invalid_briefing_contacts")
        for entry in contacts:
            if not isinstance(entry,dict) or set(entry)!={"role","name","primary","backup"} or any(
                not isinstance(value,str) or not value.strip() or len(value)>500 for value in entry.values()):
                raise TrainingError("invalid_briefing_contacts")
        clean["lead_and_backups"]=deepcopy(contacts)
    if "owner_id" in data:
        if not str(data["owner_id"]).isdigit() or not 1<=int(data["owner_id"])<=9223372036854775807:raise TrainingError("invalid_briefing_owner")
        owner=get_user_model().objects.filter(pk=data["owner_id"],is_active=True).first()
        if not owner:raise TrainingError("briefing_owner_not_found",404)
        clean["owner"]=owner
    return clean


def put_briefing(user,event_id,data,key,expected):
    access.require_capability(user,"can_manage_volunteer_briefings")
    clean=validated_briefing(data,user)
    def authorize(actor):
        access.require_capability(actor,"can_manage_volunteer_briefings")
        if "lead_and_backups" in data:access.require_capability(actor,"can_view_training_contacts")
    def perform(actor,community,revision):
        existing_event(event_id,community)
        record=EventBriefing.objects.select_for_update().filter(event_id=event_id,community=community).first()
        if (record.revision if record else 0)!=revision:raise TrainingError("revision_conflict",409)
        before=record.revision if record else None
        if record is None:record=EventBriefing(community=community,event_id=event_id,owner=actor,updated_by=actor,revision=0)
        for field,value in clean.items():setattr(record,field,value)
        if record.published and not briefing_ready(record)["ready"]:raise TrainingError("briefing_not_ready",409)
        record.updated_by=actor;record.revision+=1;record.save()
        audit(actor,community,"briefing_update",record,before=before,details={"published":record.published})
        return briefing_dto(record,actor)
    return mutation(user,"briefing",event_id,key,expected,data,perform,authorize=authorize)


def briefing_access(user,event_id):
    access.require_capability(user,"can_manage_volunteer_briefings");community=access.scope(user)
    record=EventBriefing.objects.filter(event_id=event_id,community=community).first()
    if record is None:raise TrainingError("briefing_not_found",404)
    return {"revision":record.revision,"etag":etag(record.revision),"results":[{"account_id":str(grant.user_id),
        "display_name":grant.user.full_name,"active":grant.revoked_at is None} for grant in record.reader_access.select_related("user").order_by("user_id")[:100]]}


def set_briefing_access(user,event_id,data,key,expected):
    access.require_capability(user,"can_manage_volunteer_briefings")
    check_body(data,{"member_id","active","reason"})
    if type(data.get("active")) is not bool:raise TrainingError("invalid_briefing_access")
    if not str(data.get("member_id","")).isdigit() or not 1<=int(data["member_id"])<=9223372036854775807:raise TrainingError("invalid_member_id")
    reason=str(data.get("reason") or "").strip()
    if not reason or len(reason)>2000:raise TrainingError("reason_required")
    def perform(actor,community,revision):
        record=EventBriefing.objects.select_for_update().filter(event_id=event_id,community=community).first()
        if record is None:raise TrainingError("briefing_not_found",404)
        if record.revision!=revision:raise TrainingError("revision_conflict",409)
        member=get_user_model().objects.filter(pk=data.get("member_id"),is_active=True).first()
        if member is None:raise TrainingError("member_not_found",404)
        access.scope(member)
        now=timezone.now()
        grant=BriefingAccess.objects.select_for_update().filter(briefing=record,user=member).first()
        if grant is None:grant=BriefingAccess(briefing=record,user=member,granted_by=actor,granted_at=now)
        grant.revoked_at=None if data["active"] else now;grant.revoked_by=None if data["active"] else actor;grant.reason=reason
        if data["active"]:grant.granted_by=actor;grant.granted_at=now
        grant.save()
        before=record.revision;record.revision+=1;record.updated_by=actor;record.save(update_fields=["revision","updated_by","updated_at"])
        audit(actor,community,"briefing_access",record,subject=member,before=before,reason=reason,details={"active":data["active"]})
        return briefing_access(actor,event_id)
    return mutation(user,"briefing_access",event_id,key,expected,data,perform,
                    authorize=lambda actor:access.require_capability(actor,"can_manage_volunteer_briefings"))


def set_restriction(user,member_id,data,key,expected):
    access.require_capability(user,"can_revoke_certifications")
    check_body(data,{"active","reason","ends_at"})
    if type(data.get("active")) is not bool:raise TrainingError("invalid_restriction")
    reason=str(data.get("reason") or "").strip()
    if not reason or len(reason)>2000:raise TrainingError("reason_required")
    ends_at=None
    if data.get("ends_at"):
        try:ends_at=parse_datetime(data["ends_at"])
        except (TypeError,ValueError):raise TrainingError("invalid_restriction_expiry") from None
        if ends_at is None or timezone.is_naive(ends_at) or ends_at<=timezone.now():raise TrainingError("invalid_restriction_expiry")
    def perform(actor,community,revision):
        member=get_user_model().objects.select_for_update().filter(pk=member_id,is_active=True).first()
        if member is None:raise TrainingError("member_not_found",404)
        record=Restriction.objects.select_for_update().filter(community=community,user=member,active=True).first()
        if (record.revision if record else 0)!=revision:raise TrainingError("revision_conflict",409)
        previous=record.revision if record else None
        if record is None:
            if not data["active"]:raise TrainingError("restriction_not_found",404)
            record=Restriction(user=member,community=community,decided_by=actor,decided_at=timezone.now(),revision=0)
        record.reason=reason;record.ends_at=ends_at;record.revision+=1
        if not data["active"]:record.active=False;record.lifted_by=actor;record.lifted_at=timezone.now()
        record.save()
        audit(actor,community,"restrict" if record.active else "lift_restriction",record,subject=member,before=previous,reason=reason)
        return {"account_id":str(member.pk),"active":record.active,"reason":record.reason,"revision":record.revision,"etag":etag(record.revision)}
    return mutation(user,"restriction",str(member_id),key,expected,data,perform,
        authorize=lambda actor:access.require_capability(actor,"can_revoke_certifications"))
