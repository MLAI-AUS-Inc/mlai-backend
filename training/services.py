"""Programme-isolated atomic learning, no providers, attendance or awards."""
from copy import deepcopy
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from . import access
from .contracts import (Course as Content,Option,Question,Step,TrainingError,digest,idempotency_key,
    revision_from_header,validate_course,score_assessment,score_step,completion_ready)
from .models import (Programme,Course,CourseVersion,CourseStep,CoursePrerequisite,AssessmentAttempt,Enrollment,
    EnrollmentPrerequisite,StepProgress,MutationReceipt,Certification,AuditEntry)
from .policies import policy_for


def iso(value):return value.isoformat() if value else None
def etag(revision):return f'"{revision}"'
def check_body(data,allowed):
    if not isinstance(data,dict) or set(data)-set(allowed):raise TrainingError("invalid_training_request")


def load_course(version):
    steps=[]
    for row in version.steps.order_by("position"):
        questions=[]
        for question in row.questions:
            rule=row.grading.get(question["id"],{})
            questions.append(Question(question["id"],question["prompt"],tuple(Option(item["id"],item["label"]) for item in question["options"]),rule.get("correct_option",""),rule.get("feedback","")))
        steps.append(Step(row.key,row.title,row.body,tuple(questions),row.required,row.requires_acknowledgement))
    return validate_course(Content(version.course.key,version.version,version.title,version.summary,version.estimated_minutes,tuple(steps),version.passing_score))


def version_graph(version,programme):
    if version.programme_id!=programme.pk or version.course.programme_id!=programme.pk:
        raise TrainingError("programme_mismatch",409)


def published_version(identifier,programme,*,active=False):
    try:version=CourseVersion.objects.select_related("course","programme").get(pk=identifier,programme=programme)
    except (CourseVersion.DoesNotExist,ValueError,TypeError,DjangoValidationError):raise TrainingError("course_unavailable",404) from None
    version_graph(version,programme)
    if (version.published_at is None or version.status not in ({"published"} if active else {"published","retired"})
        or active and version.course.active_version_id!=version.pk):raise TrainingError("course_unavailable",409)
    content=load_course(version)
    if version.content_digest!=content.digest or version.required_step_count!=sum(s.required for s in content.steps):raise TrainingError("course_integrity_error",409)
    prerequisites=list(version.prerequisites.select_related("required_version__course"))
    for item in prerequisites:
        if (item.programme_id!=programme.pk or item.required_version.programme_id!=programme.pk or item.required_version.course.programme_id!=programme.pk
            or item.required_version.course.kind!="assessment" or item.required_version.published_at is None):
            raise TrainingError("programme_mismatch",409)
    policy_for(programme).validate(content,[item.required_version for item in prerequisites])
    return version,content


def audit(user,programme,action,record,*,subject=None,before=None,reason="",details=None):
    AuditEntry.objects.create(programme=programme,actor=user,subject_user=subject,action=action,resource_type=record._meta.model_name,
        resource_id=record.pk,from_revision=before,to_revision=getattr(record,"revision",None),reason=reason,details=details or {})


def mutation(user,programme,operation,scope,key,expected,data,perform,*,authorize=None,creating=False,replay=None):
    key=idempotency_key(key);revision=revision_from_header(expected,creating=creating)
    request_digest=digest({"body":data,"revision":revision})
    with transaction.atomic():
        current=get_user_model().objects.select_for_update().get(pk=user.pk,is_active=True)
        if current.auth_version!=user.auth_version:raise TrainingError("session_changed",401)
        fresh=access.programme_for(current,programme.slug)
        if fresh.pk!=programme.pk:raise TrainingError("programme_mismatch",409)
        if authorize:authorize(current)
        prior=MutationReceipt.objects.filter(programme=programme,user=current,operation=operation,scope=scope,idempotency_key=key).first()
        if prior:
            if prior.request_digest!=request_digest:raise TrainingError("idempotency_conflict",409)
            return replay(current) if replay else deepcopy(prior.result)
        result=perform(current,revision)
        MutationReceipt.objects.create(programme=programme,user=current,operation=operation,scope=scope,idempotency_key=key,request_digest=request_digest,result=result)
        return result


def active_certificates(programme,*,public=False):
    query=Certification.objects.select_related("course","course_version","programme","enrollment").filter(programme=programme,status="active",
        user__is_active=True,user__community_member_profile__status="approved",user__email_verified_at__isnull=False).filter(Q(expires_at__isnull=True)|Q(expires_at__gt=timezone.now()))
    if public:query=query.filter(programme__listed=True,programme__enabled=True)
    return query


def certificate_dto(record):
    p=record.programme_id
    if (record.enrollment.programme_id!=p or record.course_version.programme_id!=p or record.course.programme_id!=p
        or record.enrollment.user_id!=record.user_id or record.enrollment.course_version_id!=record.course_version_id
        or record.course_version.course_id!=record.course_id):raise TrainingError("certificate_integrity_error",409)
    return {"id":str(record.pk),"programme_slug":record.programme.slug,"course_key":record.course.key,"label":f"{record.course.title} verified",
        "status":"expired" if record.status=="active" and record.expires_at is not None and record.expires_at<=timezone.now() else record.status,
        "course_version_id":str(record.course_version_id),"course_version":record.course_version.version,"issued_at":iso(record.issued_at),
        "expires_at":iso(record.expires_at),"revision":record.revision,"etag":etag(record.revision)}


def enrollment_for(user,identifier,programme,*,lock=False):
    query=Enrollment.objects.select_related("course_version__course","programme")
    if lock:query=query.select_for_update()
    try:record=query.get(pk=identifier,user=user,programme=programme)
    except (Enrollment.DoesNotExist,ValueError,TypeError,DjangoValidationError):raise TrainingError("enrollment_not_found",404) from None
    version_graph(record.course_version,programme)
    return record


def enrollment_dto(record):
    version,content=published_version(record.course_version_id,record.programme)
    progress=list(record.progress.select_related("step").order_by("step__position"))
    if any(item.step.course_version_id!=version.pk for item in progress):raise TrainingError("course_integrity_error",409)
    certificate=Certification.objects.select_related("course","course_version","programme","enrollment").filter(enrollment=record,programme=record.programme).first()
    return {"id":str(record.pk),"programme_slug":record.programme.slug,"course_key":version.course.key,
        "revision":record.revision,"etag":etag(record.revision),"status":record.status,"course_version_id":str(version.pk),"course_version":version.version,"title":content.title,
        "steps":[s.public() for s in content.steps],"progress":[{"step_id":i.step.key,"accepted":i.accepted,"feedback":i.feedback,"revision":i.revision} for i in progress],
        "can_complete":record.status=="active" and completion_ready(content,[i.step.key for i in progress if i.accepted]),
        "certification":certificate_dto(certificate) if certificate else None}


def prerequisite_rows(version,user):
    rows=[]
    for prerequisite in version.prerequisites.select_related("required_version__course"):
        required,_=published_version(prerequisite.required_version_id,version.programme)
        passed=AssessmentAttempt.objects.filter(programme=version.programme,user=user,course_version=required,passed=True).exists()
        rows.append({"course_version_id":str(required.pk),"title":required.title,"passed":passed})
    return rows


def programme_dto(p):return {"slug":p.slug,"title":p.title,"description":p.description,"enabled":p.enabled}


def list_programmes(user):
    community=access.scope(user,feature=False)
    if not access.enabled():return {"results":[]}
    rows=Programme.objects.filter(community=community,enabled=True,listed=True).order_by("slug")[:50]
    return {"results":[programme_dto(p) for p in rows if policy_for(p).enabled()]}


def summary(user,slug):
    community=access.scope(user,feature=False)
    base={"enabled":False,"programme":None,"account_id":str(user.pk),"member_id":str(user.community_chat_profile_id),"community_id":community,"relay_url":settings.COMMUNITY_CHAT_RELAY_URL}
    if not access.enabled():return {**base,"assessments":[],"courses":[],"certifications":[],"capabilities":{"can_train":False,**{"can_"+key:False for key in access.CAPABILITIES}}}
    programme=access.programme_for(user,slug)
    certs=list(active_certificates(programme).filter(user=user))
    courses=[];assessment_ids=set()
    for course in Course.objects.filter(programme=programme).select_related("active_version").order_by("key"):
        enrollment=Enrollment.objects.filter(programme=programme,user=user,course_version__course=course).select_related("course_version").order_by("-started_at").first()
        intake=course.active_version is not None and course.active_version.status=="published"
        if intake and (course.active_version.course_id!=course.pk or course.active_version.programme_id!=programme.pk):raise TrainingError("programme_mismatch",409)
        selected=enrollment.course_version_id if enrollment else course.active_version_id if intake else None
        row={"key":course.key,"title":course.title,"status":"unpublished","version_id":None,"version":None,"estimated_minutes":None,
            "enrollment_id":None,"revision":0,"completed_steps":0,"total_steps":0,"can_enroll":False,"prerequisites":[]}
        if course.kind=="assessment":
            if selected:assessment_ids.add(selected)
            continue
        if selected:
            version,content=published_version(selected,programme,active=enrollment is None)
            prerequisites=prerequisite_rows(version,user)
            assessment_ids.update(i.required_version_id for i in version.prerequisites.all())
            row.update(status="published",learning_status="verified" if any(c.course_id==course.pk for c in certs) else "in_progress" if enrollment else "available",
                version_id=str(version.pk),version=version.version,estimated_minutes=version.estimated_minutes,enrollment_id=str(enrollment.pk) if enrollment else None,
                revision=enrollment.revision if enrollment else 0,completed_steps=enrollment.progress.filter(accepted=True,step__required=True).count() if enrollment else 0,
                total_steps=sum(s.required for s in content.steps),can_enroll=not enrollment and intake and all(p["passed"] for p in prerequisites),prerequisites=prerequisites)
        courses.append(row)
    assessments=[]
    for identifier in sorted(assessment_ids,key=str):
        version,content=published_version(identifier,programme)
        passed=AssessmentAttempt.objects.filter(programme=programme,user=user,course_version=version,passed=True).order_by("-passed_at").first()
        questions=[q.public() for s in content.steps for q in s.questions]
        assessments.append({"version_id":str(version.pk),"version":version.version,"title":version.title,"questions":questions,
            "policy_summary":f"Pass with {content.passing_score or len(questions)} of {len(questions)} correct in one attempt.",
            "passed":passed is not None,"passed_at":iso(passed.passed_at) if passed else None})
    return {**base,"enabled":True,"programme":programme_dto(programme),"assessments":assessments,"courses":courses,
        "certifications":[certificate_dto(c) for c in certs],"capabilities":access.capabilities(user,programme)}


def assessment_version_allowed(user,version,programme):
    if version.course.kind!="assessment":return False
    if version.status=="published" and version.course.active_version_id==version.pk:return True
    # Retired prerequisites remain available only for active intake or this owner's pinned course.
    for prerequisite in CoursePrerequisite.objects.filter(programme=programme,required_version=version).select_related("course_version__course"):
        source=prerequisite.course_version
        if source.programme_id!=programme.pk or source.course.programme_id!=programme.pk:continue
        if source.status=="published" and source.course.active_version_id==source.pk:return True
        if Enrollment.objects.filter(programme=programme,user=user,course_version=source).exists():return True
    return False


def assessment_attempt(user,slug,data,key,expected):
    check_body(data,{"version_id","responses"});programme=access.programme_for(user,slug)
    def perform(actor,revision):
        version,content=published_version(data.get("version_id"),programme)
        if not assessment_version_allowed(actor,version,programme):raise TrainingError("assessment_version_changed",409)
        result=score_assessment(content,data.get("responses"));now=timezone.now()
        record=AssessmentAttempt.objects.create(programme=programme,user=actor,course_version=version,responses=data["responses"],
            score=result["score"],total=result["total"],required_score=result["required_score"],passed=result["passed"],passed_at=now if result["passed"] else None,
            idempotency_key=key,request_digest=digest(data))
        return {"attempt_id":str(record.pk),"assessment_version_id":str(version.pk),"passed_at":iso(record.passed_at),**result}
    return mutation(user,programme,"assessment",str(data.get("version_id")),key,expected,data,perform,creating=True)


def enroll(user,slug,data,key,expected):
    check_body(data,{"course_key","version_id"});programme=access.programme_for(user,slug)
    def perform(actor,revision):
        version,_=published_version(data.get("version_id"),programme,active=True)
        if version.course.kind!="course" or version.course.key!=data.get("course_key"):raise TrainingError("course_unavailable",409)
        proofs=[]
        for prerequisite in version.prerequisites.select_related("required_version__course"):
            required,_=published_version(prerequisite.required_version_id,programme)
            if prerequisite.programme_id!=programme.pk or required.course.kind!="assessment":raise TrainingError("course_integrity_error",409)
            attempt=AssessmentAttempt.objects.filter(programme=programme,user=actor,course_version=required,passed=True).order_by("-passed_at").first()
            if not attempt:raise TrainingError("prerequisite_required",403)
            proofs.append((prerequisite,attempt))
        if Enrollment.objects.filter(programme=programme,user=actor,course_version=version).exists():raise TrainingError("enrollment_exists",409)
        record=Enrollment.objects.create(programme=programme,user=actor,course_version=version,started_at=timezone.now())
        for prerequisite,attempt in proofs:EnrollmentPrerequisite.objects.create(enrollment=record,prerequisite=prerequisite,attempt=attempt)
        return enrollment_dto(record)
    return mutation(user,programme,"enroll",str(data.get("version_id")),key,expected,data,perform,creating=True,
        replay=lambda actor:enrollment_dto(enrollment_for(actor,Enrollment.objects.get(programme=programme,user=actor,course_version_id=data.get("version_id")).pk,programme)))


def submit_step(user,slug,identifier,step_key,data,key,expected):
    programme=access.programme_for(user,slug);enrollment_for(user,identifier,programme)
    def perform(actor,revision):
        record=enrollment_for(actor,identifier,programme,lock=True)
        if record.revision!=revision:raise TrainingError("revision_conflict",409)
        if record.status!="active":raise TrainingError("enrollment_completed",409)
        version,content=published_version(record.course_version_id,programme)
        step=next((s for s in content.steps if s.id==step_key),None)
        if not step:raise TrainingError("unknown_course_step",404)
        result=score_step(step,data);definition=version.steps.get(key=step_key)
        progress,_=StepProgress.objects.get_or_create(enrollment=record,step=definition)
        progress.responses=deepcopy(data);progress.accepted=result["passed"];progress.feedback=result["feedback"]
        progress.completed_at=timezone.now() if progress.accepted else None;progress.revision+=1;progress.save()
        record.revision+=1;record.save(update_fields=["revision","updated_at"])
        return enrollment_dto(record)
    return mutation(user,programme,"step",f"{identifier}:{step_key}",key,expected,data,perform,
        replay=lambda actor:enrollment_dto(enrollment_for(actor,identifier,programme)))


def prerequisite_proof_valid(record,proof,programme):
    if not (proof.enrollment_id==record.pk and proof.prerequisite.programme_id==programme.pk
        and proof.prerequisite.course_version_id==record.course_version_id and proof.attempt.programme_id==programme.pk
        and proof.attempt.user_id==record.user_id and proof.attempt.course_version_id==proof.prerequisite.required_version_id
        and proof.attempt.passed):return False
    version,content=published_version(proof.prerequisite.required_version_id,programme)
    if version.course.kind!="assessment":return False
    result=score_assessment(content,proof.attempt.responses)
    return result["passed"] and all(getattr(proof.attempt,key)==result[key] for key in ("score","total","required_score"))


def completion_result(actor,identifier,programme):
    record=enrollment_for(actor,identifier,programme)
    cert=Certification.objects.select_related("programme","course","course_version","enrollment").filter(enrollment=record,programme=programme).first()
    if not cert:raise TrainingError("certificate_not_found",409)
    return {"outcome":"existing","enrollment":enrollment_dto(record),"certification":certificate_dto(cert)}


def complete(user,slug,identifier,data,key,expected):
    check_body(data,set());programme=access.programme_for(user,slug);enrollment_for(user,identifier,programme)
    def perform(actor,revision):
        record=enrollment_for(actor,identifier,programme,lock=True)
        if Certification.objects.filter(enrollment=record,programme=programme).exists():return completion_result(actor,identifier,programme)
        if record.revision!=revision:raise TrainingError("revision_conflict",409)
        version,content=published_version(record.course_version_id,programme)
        expected_proofs=set(version.prerequisites.values_list("pk",flat=True));proofs=list(record.prerequisite_results.select_related("prerequisite","attempt"))
        if expected_proofs!={p.prerequisite_id for p in proofs} or any(not prerequisite_proof_valid(record,p,programme) for p in proofs):raise TrainingError("prerequisite_required",403)
        accepted=[]
        for item in record.progress.select_related("step"):
            if item.step.course_version_id!=version.pk:raise TrainingError("course_integrity_error",409)
            step=next(s for s in content.steps if s.id==item.step.key)
            if item.accepted and score_step(step,item.responses)["passed"]:accepted.append(step.id)
        if not completion_ready(content,accepted):raise TrainingError("required_steps_incomplete",409)
        now=timezone.now();cert=Certification.objects.create(programme=programme,user=actor,enrollment=record,course=version.course,course_version=version,issued_at=now)
        record.status="completed";record.completed_at=now;record.revision+=1;record.save(update_fields=["status","completed_at","revision","updated_at"])
        audit(actor,programme,"certify",cert,subject=actor)
        return {"outcome":"issued","enrollment":enrollment_dto(record),"certification":certificate_dto(cert)}
    return mutation(user,programme,"complete",str(identifier),key,expected,data,perform,replay=lambda actor:completion_result(actor,identifier,programme))


def revoke(user,slug,identifier,data,key,expected):
    programme=access.programme_for(user,slug);access.require_capability(user,programme,"revoke_certifications")
    check_body(data,{"reason"});reason=str(data.get("reason") or "").strip()
    if not reason or len(reason)>2000:raise TrainingError("reason_required")
    def perform(actor,revision):
        try:record=Certification.objects.select_for_update().select_related("programme","course","course_version","enrollment").get(pk=identifier,programme=programme)
        except (Certification.DoesNotExist,ValueError,TypeError,DjangoValidationError):raise TrainingError("certificate_not_found",404) from None
        certificate_dto(record)
        if record.revision!=revision:raise TrainingError("revision_conflict",409)
        before=record.revision
        if record.status!="revoked":
            record.status="revoked";record.revoked_at=timezone.now();record.revoked_by=actor;record.revoke_reason=reason;record.revision+=1
            record.save(update_fields=["status","revoked_at","revoked_by","revoke_reason","revision","updated_at"])
            audit(actor,programme,"revoke",record,subject=record.user,before=before,reason=reason)
        return {"outcome":"revoked","certification":certificate_dto(record)}
    def replay(actor):
        record=Certification.objects.select_related("programme","course","course_version","enrollment").get(pk=identifier,programme=programme)
        return {"outcome":"existing","certification":certificate_dto(record)}
    return mutation(user,programme,"revoke",str(identifier),key,expected,data,perform,
        authorize=lambda actor:access.require_capability(actor,programme,"revoke_certifications"),replay=replay)


def create_draft_course(user,programme,content,*,kind="course",prerequisites=()):
    access.require_capability(user,programme,"publish_courses");validate_course(content)
    if kind not in {"course","assessment"}:raise TrainingError("invalid_course_kind")
    if kind=="assessment" and prerequisites:raise TrainingError("assessment_prerequisites_unsupported")
    if kind=="assessment":score_assessment(content,{q.id:q.correct_option for s in content.steps for q in s.questions})
    for version in prerequisites:
        version_graph(version,programme)
        if version.course.kind!="assessment" or version.published_at is None:raise TrainingError("invalid_prerequisite")
    policy_for(programme).validate(content,list(prerequisites))
    with transaction.atomic():
        current=get_user_model().objects.select_for_update().get(pk=user.pk,is_active=True)
        if current.auth_version!=user.auth_version:raise TrainingError("session_changed",401)
        access.require_capability(current,programme,"publish_courses")
        course,_=Course.objects.get_or_create(programme=programme,key=content.track,defaults={"kind":kind,"title":content.title})
        course=Course.objects.select_for_update().get(pk=course.pk)
        if course.kind!=kind:raise TrainingError("course_kind_conflict",409)
        version=CourseVersion.objects.filter(programme=programme,course=course,version=content.version).first()
        if version:
            if load_course(version).digest!=content.digest or set(version.prerequisites.values_list("required_version_id",flat=True))!={p.pk for p in prerequisites}:raise TrainingError("immutable_version_conflict",409)
            return version
        version=CourseVersion.objects.create(programme=programme,course=course,version=content.version,title=content.title,summary=content.summary,estimated_minutes=content.estimated_minutes,passing_score=content.passing_score)
        for position,step in enumerate(content.steps,1):
            CourseStep.objects.create(course_version=version,key=step.id,position=position,title=step.title,body=step.body,required=step.required,
                questions=[q.public() for q in step.questions],grading={q.id:{"correct_option":q.correct_option,"feedback":q.feedback} for q in step.questions},requires_acknowledgement=step.requires_acknowledgement)
        for required in prerequisites:CoursePrerequisite.objects.create(programme=programme,course_version=version,required_version=required)
        return version


def publish_course(user,programme,identifier):
    access.require_capability(user,programme,"publish_courses")
    with transaction.atomic():
        current=get_user_model().objects.select_for_update().get(pk=user.pk,is_active=True)
        if current.auth_version!=user.auth_version:raise TrainingError("session_changed",401)
        access.require_capability(current,programme,"publish_courses")
        version=CourseVersion.objects.select_for_update().select_related("course").get(pk=identifier,programme=programme)
        version_graph(version,programme);course=Course.objects.select_for_update().get(pk=version.course_id,programme=programme)
        content=load_course(version);prerequisites=[]
        for p in version.prerequisites.select_related("required_version__course"):
            if p.programme_id!=programme.pk:raise TrainingError("programme_mismatch",409)
            required,_=published_version(p.required_version_id,programme)
            if required.course.kind!="assessment":raise TrainingError("invalid_prerequisite")
            prerequisites.append(required)
        policy_for(programme).validate(content,prerequisites)
        if version.published_at is not None:published_version(version.pk,programme);return version
        version.required_step_count=sum(s.required for s in content.steps);version.content_digest=content.digest
        version.status="published";version.published_at=timezone.now();version.published_by=user;version.revision+=1;version.save()
        course.active_version=version;course.revision+=1;course.save(update_fields=["active_version","revision","updated_at"])
        audit(user,programme,"publish_course",version)
        return version


def badges(user,slug,member_ids=None,public_keys=None):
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
    programme=access.programme_for(user,slug)
    certificates=active_certificates(programme,public=True)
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
            "id","programme_slug","course_key","label","course_version","issued_at","expires_at","status","revision")})
    return {"results":list(result.values())}


def roster(user,slug,*,offset=0,limit=20):
    programme=access.programme_for(user,slug);access.require_capability(user,programme,"view_roster")
    if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=50:raise TrainingError("invalid_pagination")
    certs=active_certificates(programme)
    users=get_user_model().objects.filter(pk__in=certs.values("user_id")).order_by("id")
    selected=list(users[offset:offset+limit+1]);more=len(selected)>limit
    return {"results":[{"member_id":str(u.community_chat_profile_id),"display_name":u.full_name,
        "certifications":[certificate_dto(c) for c in certs.filter(user=u)]} for u in selected[:limit]],
        "next":f"?offset={offset+limit}&limit={limit}" if more else None}
