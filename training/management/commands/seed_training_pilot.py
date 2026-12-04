"""Explicit synthetic local authoring; never run by startup or migrations."""
from contextlib import contextmanager
from dataclasses import replace
import json
import re
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand,CommandError
from django.db import connection,transaction
from django.db.migrations.recorder import MigrationRecorder
from training.contracts import Course as Content,Step,Question,Option

DESCRIPTION="Synthetic local acceptance pilot; not an approved public training programme."

@contextmanager
def temporary_local_publisher(actor,programme):
    from training.models import ProgrammeCapabilityGrant
    grant=ProgrammeCapabilityGrant.objects.filter(user=actor,programme=programme,capability="publish_courses").first()
    old=grant.revoked_at if grant else None
    created=grant is None
    if created:grant=ProgrammeCapabilityGrant.objects.create(user=actor,programme=programme,capability="publish_courses",granted_by=actor)
    elif old is not None:grant.revoked_at=None;grant.save(update_fields=["revoked_at","updated_at"])
    try:yield actor
    finally:
        if created:grant.delete()
        elif old is not None:grant.revoked_at=old;grant.save(update_fields=["revoked_at","updated_at"])


def orientation_content():
    questions=tuple(Question(f"practice-{i}",f"Synthetic practice check {i}",(Option("check","Check the authorised source"),Option("guess","Guess without checking")),"check","Check the authorised source before acting.") for i in range(1,4))
    assessment=Content("orientation-check","synthetic-orientation-1","Synthetic orientation assessment",DESCRIPTION,5,
        tuple(Step(f"check-{i}",f"Practice check {i}","Fictional local practice only.",(q,)) for i,q in enumerate(questions,1)),passing_score=2)
    course=Content("orientation","synthetic-orientation-1","Synthetic member orientation",DESCRIPTION,5,(
        Step("review","Review information","Use the authorised programme information.",(questions[0],)),
        Step("acknowledge","Acknowledge scope","This exercise grants no staff authority.",(),requires_acknowledgement=True)))
    no_prerequisite=Content("welcome","synthetic-welcome-1","Synthetic welcome practice",DESCRIPTION,1,(
        Step("welcome","Welcome","Read this synthetic practice introduction.",(),requires_acknowledgement=True),))
    return assessment,course,no_prerequisite

class Command(BaseCommand):
    help="Propose or explicitly author labelled local Volunteer and independent orientation pilots; no learner records."
    def add_arguments(self,parser):
        parser.add_argument("--execute",action="store_true")
        parser.add_argument("--actor-email")
        parser.add_argument("--programme",choices=("all","volunteer","orientation"),default="all")
    def handle(self,*args,**options):
        proposal={"executed":False,"programme_selection":options["programme"],"scope":"synthetic authoring, no progress/certificates/attendance/points/messages",
            "volunteer":"ethics5/5 + Events7 required chapters; Tech unpublished",
            "member-orientation":"assessment2/3 + two-step course + one-step no-prerequisite welcome; no Volunteer flag required",
            "temporary_fixture":"programme-scoped publish grant restored finally"}
        if not options["execute"]:self.stdout.write(json.dumps(proposal,sort_keys=True));return
        if (getattr(settings,"APP_ENV",None)!="local" or getattr(settings,"ACCEPTANCE_STACK",False) is not True
            or connection.settings_dict["HOST"]!="backend-postgres" or connection.settings_dict["NAME"]!="mlai_acceptance"
            or getattr(settings,"COMMUNITY_CHAT_TRAINING_ENABLED",False) is not True):raise CommandError("Exact approved local training stack required")
        required={("training","0001_initial"),("community_chat","0016_volunteer_training_adapter")}
        if not required<=set(MigrationRecorder.Migration.objects.filter(app__in=["training","community_chat"]).values_list("app","name")):
            raise CommandError("Both specifically approved migrations must already be applied; this command never migrates")
        email=options["actor_email"] or ""
        if not re.fullmatch(r"orbstack-suite-[a-z0-9-]+@example\.test",email):raise CommandError("Existing synthetic actor required")
        from training.models import Programme,Course
        from training.services import create_draft_course,publish_course
        actor=get_user_model().objects.get(email=email,is_active=True)
        from training.access import scope
        community=scope(actor)
        with transaction.atomic():
            for slug,title,policy in [("volunteer","Volunteer","volunteer_v1"),("member-orientation","Member orientation","standard_v1")]:
                if options["programme"]!="all" and options["programme"]!=("orientation" if slug=="member-orientation" else slug):continue
                programme,created=Programme.objects.get_or_create(community=community,slug=slug,defaults={"title":title,"description":DESCRIPTION,"policy":policy,"enabled":True,"listed":True})
                if programme.description!=DESCRIPTION or programme.policy!=policy or not programme.enabled or not programme.listed:
                    raise CommandError("Refusing to overwrite an existing non-pilot programme or its exposure policy")
                with temporary_local_publisher(actor,programme):
                    if slug=="volunteer":
                        from community_chat.volunteer.training.catalogue import ETHICS_DRAFT,EVENTS_DRAFT
                        ethics=create_draft_course(actor,programme,replace(ETHICS_DRAFT,version="synthetic-ethics-1",title="Synthetic local ethics practice",summary=DESCRIPTION),kind="assessment")
                        ethics=publish_course(actor,programme,ethics.pk)
                        events=create_draft_course(actor,programme,replace(EVENTS_DRAFT,version="synthetic-events-1",title="Synthetic local Events101 practice",summary=DESCRIPTION),prerequisites=[ethics])
                        publish_course(actor,programme,events.pk)
                        tech,_=Course.objects.get_or_create(programme=programme,key="tech",defaults={"title":"Tech","kind":"course"})
                        if tech.active_version_id is not None:raise CommandError("Tech must remain unpublished")
                    else:
                        assessment,course,welcome=orientation_content()
                        version=create_draft_course(actor,programme,assessment,kind="assessment");version=publish_course(actor,programme,version.pk)
                        for content,prerequisites in [(course,[version]),(welcome,[])]:
                            draft=create_draft_course(actor,programme,content,prerequisites=prerequisites);publish_course(actor,programme,draft.pk)
        proposal["executed"]=True;self.stdout.write(json.dumps(proposal,sort_keys=True))
