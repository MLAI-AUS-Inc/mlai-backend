"""Actual pure shared contracts/projection seams; no Django setup, DB or network."""
import ast
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime,timedelta,timezone as tz
from pathlib import Path
from types import SimpleNamespace as O
import unittest
from unittest.mock import Mock
from training.contracts import (Course,Step,Question,Option,TrainingError,score_assessment,score_step,
    validate_course,completion_ready,digest,idempotency_key,revision_from_header)

ROOT=Path(__file__).resolve().parents[1]
NOW=datetime(2026,11,25,tzinfo=tz.utc)

def load(names,namespace,path="training/services.py"):
    tree=ast.parse((ROOT/path).read_text())
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes}==set(names)
    exec(compile(ast.Module(nodes,type_ignores=[]),str(ROOT/path),"exec"),namespace)
    return namespace

def content():
    questions=tuple(Question(f"q{i}",f"Check {i}",(Option("yes","Check"),Option("no","Guess")),"yes","Check first.") for i in range(3))
    return Course("orientation","v1","Orientation","Practice",3,tuple(Step(f"s{i}","Review","Practice",(q,)) for i,q in enumerate(questions)),2)

def certificate(status="active",expiry=None):
    programme=O(pk="programme-a",slug="orientation")
    course=O(pk="course-a",key="orientation",title="Orientation",programme_id=programme.pk)
    version=O(pk="v1",version="v1",programme_id=programme.pk,course_id=course.pk,course=course)
    enrollment=O(pk="enrollment-a",programme_id=programme.pk,user_id=1,course_version_id=version.pk)
    return O(pk="certificate-a",programme=programme,programme_id=programme.pk,course=course,course_id=course.pk,
        course_version=version,course_version_id=version.pk,enrollment=enrollment,user_id=1,status=status,expires_at=expiry,issued_at=NOW,revision=2)

class SharedTrainingTests(unittest.TestCase):
    def test_generic_nonvolunteer_threshold_two_of_three(self):
        c=content();self.assertIs(validate_course(c),c)
        result=score_assessment(c,{"q0":"yes","q1":"yes","q2":"no"})
        self.assertTrue(result["passed"]);self.assertEqual((result["score"],result["total"],result["required_score"]),(2,3,2))
        self.assertFalse(score_assessment(c,{"q0":"yes","q1":"no","q2":"no"})["passed"])

    def test_threshold_is_private_immutable_version_policy_not_client_input(self):
        for threshold in [True,0,4,-1,"2"]:
            with self.subTest(threshold=threshold),self.assertRaises(TrainingError):validate_course(replace(content(),passing_score=threshold))
        self.assertFalse(score_assessment(replace(content(),passing_score=None),{"q0":"yes","q1":"yes","q2":"no"})["passed"])

    def test_generic_chapter_count_and_acknowledgement(self):
        step=Step("welcome","Welcome","Read this practice.",(),requires_acknowledgement=True)
        course=replace(content(),steps=(step,),passing_score=None)
        self.assertTrue(completion_ready(course,["welcome"]))
        self.assertTrue(score_step(step,{"responses":{},"acknowledged":True})["passed"])
        self.assertFalse(score_step(step,{"responses":{}})["passed"])
        self.assertFalse(score_step(step,{"responses":{},"acknowledged":False})["passed"])
        with self.assertRaises(TrainingError):score_step(step,{"responses":{"foreign":"yes"},"acknowledged":True})
        with self.assertRaises(TrainingError):score_assessment(course,{})

    def test_learner_projection_contains_no_grading_or_digest(self):
        public=[s.public() for s in content().steps]
        self.assertNotIn("correct_option",str(public));self.assertNotIn("digest",str(public))
        self.assertNotIn("Check first.",str(public))

    def test_version_graph_refuses_foreign_programme(self):
        ns=load(["version_graph"],{"TrainingError":TrainingError})
        v=O(programme_id="a",course=O(programme_id="a"))
        ns["version_graph"](v,O(pk="a"))
        for version in [O(programme_id="b",course=O(programme_id="a")),O(programme_id="a",course=O(programme_id="b"))]:
            with self.assertRaises(TrainingError):ns["version_graph"](version,O(pk="a"))

    def dto_namespace(self):return load(["iso","etag","certificate_dto"],{"TrainingError":TrainingError,"timezone":O(now=lambda:NOW)})

    def test_certificate_graph_and_programme_identity(self):
        ns=self.dto_namespace();record=certificate()
        result=ns["certificate_dto"](record)
        self.assertEqual((result["programme_slug"],result["course_key"]),("orientation","orientation"))
        for field,value in [("programme_id","b"),("user_id",2),("course_version_id","foreign"),("course_id","foreign")]:
            record=certificate();setattr(record,field,value)
            with self.subTest(field=field),self.assertRaises(TrainingError):ns["certificate_dto"](record)

    def test_current_expired_and_revoked_badges_not_reactivated(self):
        ns=self.dto_namespace()
        expired=certificate(expiry=NOW-timedelta(seconds=1))
        self.assertEqual(ns["certificate_dto"](expired)["status"],"expired");self.assertEqual(expired.status,"active")
        self.assertEqual(ns["certificate_dto"](certificate(status="revoked"))["status"],"revoked")

    def test_completion_replay_projects_current_owned_programme_certificate(self):
        ns=self.dto_namespace();record=certificate(status="revoked");actor=O(pk=1);p=record.programme
        manager=Mock();manager.select_related.return_value.filter.return_value.first.return_value=record
        ns.update(enrollment_for=Mock(return_value=record.enrollment),Certification=O(objects=manager),enrollment_dto=lambda r:{"id":r.pk})
        load(["completion_result"],ns);result=ns["completion_result"](actor,"enrollment-a",p)
        self.assertEqual(result["certification"]["status"],"revoked")
        ns["enrollment_for"].assert_called_once_with(actor,"enrollment-a",p)
        manager.select_related.return_value.filter.assert_called_once_with(enrollment=record.enrollment,programme=p)
        manager.create.assert_not_called()

    def test_prerequisite_proof_is_exact_owner_programme_version_and_rescored(self):
        p=O(pk="a");record=O(pk="enrol",user_id=1,course_version_id="course-version")
        requirement=O(programme_id="a",course_version_id="course-version",required_version_id="quiz")
        attempt=O(programme_id="a",user_id=1,course_version_id="quiz",passed=True,score=2,total=3,required_score=2,
            responses={"q0":"yes","q1":"yes","q2":"no"})
        proof=O(enrollment_id="enrol",prerequisite=requirement,attempt=attempt)
        ns=load(["prerequisite_proof_valid"],{"published_version":lambda identifier,programme:(O(course=O(kind="assessment")),content()),"score_assessment":score_assessment})
        self.assertTrue(ns["prerequisite_proof_valid"](record,proof,p))
        attempt.responses={"q0":"yes","q1":"no","q2":"no"}
        self.assertFalse(ns["prerequisite_proof_valid"](record,proof,p))
        attempt.responses={"q0":"yes","q1":"yes","q2":"no"}
        for field,value in [("user_id",2),("programme_id","b"),("course_version_id","foreign"),("required_score",1)]:
            old=getattr(attempt,field);setattr(attempt,field,value)
            with self.subTest(field=field):self.assertFalse(ns["prerequisite_proof_valid"](record,proof,p))
            setattr(attempt,field,old)

    def test_retired_prerequisite_only_for_exact_active_intake_or_own_pin(self):
        p=O(pk="a");version=O(pk="quiz-old",status="retired",course=O(kind="assessment",active_version_id="new"))
        source=O(pk="source",programme_id="a",status="retired",course=O(programme_id="a",active_version_id=None))
        prerequisites=Mock();prerequisites.filter.return_value.select_related.return_value=[O(course_version=source)]
        enrollments=Mock();enrollments.filter.return_value.exists.return_value=False
        ns=load(["assessment_version_allowed"],{"CoursePrerequisite":O(objects=prerequisites),"Enrollment":O(objects=enrollments)})
        self.assertFalse(ns["assessment_version_allowed"](O(pk=1),version,p))
        source.status="published";source.course.active_version_id="source"
        self.assertTrue(ns["assessment_version_allowed"](O(pk=1),version,p))
        source.status="retired";enrollments.filter.return_value.exists.return_value=True
        self.assertTrue(ns["assessment_version_allowed"](O(pk=1),version,p))
        source.programme_id="foreign"
        self.assertFalse(ns["assessment_version_allowed"](O(pk=1),version,p))

    def mutation_namespace(self,programme,prior=None):
        actor=O(pk=1,auth_version=1);users=Mock();users.select_for_update.return_value.get.return_value=actor
        receipts=Mock();receipts.filter.return_value.first.return_value=prior
        ns={"TrainingError":TrainingError,"digest":digest,"idempotency_key":idempotency_key,"revision_from_header":revision_from_header,
            "transaction":O(atomic=nullcontext),"get_user_model":lambda:O(objects=users),"access":O(programme_for=lambda u,s:programme),
            "MutationReceipt":O(objects=receipts),"deepcopy":__import__('copy').deepcopy}
        load(["mutation"],ns);return ns,actor,receipts

    def test_receipt_identity_includes_programme_and_never_crosses_scopes(self):
        for identifier in ["a","b"]:
            p=O(pk=identifier,slug=identifier);ns,actor,receipts=self.mutation_namespace(p)
            self.assertEqual(ns["mutation"](actor,p,"enroll","same-version","same-key",'"0"',{},lambda a,r:{"ok":True}),{"ok":True})
            self.assertEqual(receipts.filter.call_args.kwargs["programme"],p)
            self.assertEqual(receipts.create.call_args.kwargs["programme"],p)

    def test_revoked_permission_rechecked_before_cached_receipt(self):
        p=O(pk="a",slug="a");ns,actor,receipts=self.mutation_namespace(p)
        def denied(actor):raise TrainingError("not_authorised",403)
        perform=Mock()
        with self.assertRaises(TrainingError):ns["mutation"](actor,p,"revoke","id","same-key",'"1"',{},perform,authorize=denied)
        receipts.filter.assert_not_called();perform.assert_not_called()

    def test_duplicate_uses_live_replay_without_writes_or_reissue(self):
        p=O(pk="a",slug="a");prior=O(request_digest=digest({"body":{},"revision":1}),result={"status":"active"})
        ns,actor,receipts=self.mutation_namespace(p,prior);perform=Mock();live=Mock(return_value={"status":"revoked"})
        result=ns["mutation"](actor,p,"complete","id","same-key",'"1"',{},perform,replay=live)
        self.assertEqual(result["status"],"revoked");perform.assert_not_called();receipts.create.assert_not_called()
        live.assert_called_once_with(actor)

    def test_same_key_changed_request_conflicts(self):
        p=O(pk="a",slug="a");ns,actor,_=self.mutation_namespace(p,O(request_digest="different",result={}))
        with self.assertRaises(TrainingError):ns["mutation"](actor,p,"enroll","id","same-key",'"0"',{},Mock())

    def test_disabled_summary_and_badges_use_no_training_tables(self):
        actor=O(pk=1,community_chat_profile_id="public")
        ns={"access":O(scope=lambda u,feature=False:"trusted",enabled=lambda:False,CAPABILITIES=("view_roster","publish_courses","revoke_certifications")),"settings":O(COMMUNITY_CHAT_RELAY_URL="wss://local.invalid"),"TrainingError":TrainingError}
        load(["summary","badges"],ns)
        result=ns["summary"](actor,"orientation")
        self.assertFalse(result["enabled"]);self.assertEqual(result["courses"],[])
        self.assertEqual(ns["badges"](actor,"orientation",public_keys=['a'*64]),{"results":[{"public_key":'a'*64,"certifications":[]}]})

    def test_generic_authority_never_uses_volunteer_flag_or_global_permissions(self):
        s=(ROOT/'training/access.py').read_text()
        self.assertNotIn('COMMUNITY_CHAT_VOLUNTEER',s);self.assertNotIn('has_perm(',s)
        self.assertNotIn('is_superuser',s)
        manager=Mock();manager.filter.return_value.exists.return_value=False
        ns={"ProgrammeCapabilityGrant":O(objects=manager)}
        # Executing the real grant helper with its model import removed keeps ORM boundary mocked.
        tree=ast.parse((ROOT/'training/access.py').read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='granted')
        node.body=[n for n in node.body if not isinstance(n,ast.ImportFrom)]
        exec(compile(ast.Module([node],type_ignores=[]),'grant-seam','exec'),ns)
        actor=O(pk=1);p=O(pk="a")
        self.assertFalse(ns['granted'](actor,p,'publish_courses'))
        self.assertEqual(manager.filter.call_args.kwargs['programme'],p)
        self.assertEqual(manager.filter.call_args.kwargs['capability'],'publish_courses')

    def test_public_certificates_require_listed_and_enabled_exact_programme(self):
        manager=Mock();chain=manager.select_related.return_value;chain.filter.return_value=chain
        class Query:
            def __or__(self,other):return self
        ns=load(["active_certificates"],{"Certification":O(objects=manager),"Q":lambda **kwargs:Query(),"timezone":O(now=lambda:NOW)})
        p=O(pk="a");ns['active_certificates'](p,public=True)
        self.assertEqual(chain.filter.call_args_list[0].kwargs['programme'],p)
        self.assertEqual(chain.filter.call_args_list[-1].kwargs,{'programme__listed':True,'programme__enabled':True})

    def test_no_prerequisite_course_enrolls_without_volunteer_assessment(self):
        programme=O(pk="orientation",slug="orientation")
        version=O(pk="welcome-v1",course=O(kind="course",key="welcome"),prerequisites=Mock())
        version.prerequisites.select_related.return_value=[]
        records=Mock();records.filter.return_value.exists.return_value=False
        records.create.return_value=O(pk="enrollment",programme=programme)
        ns=load(["check_body","enroll"],{"TrainingError":TrainingError,"access":O(programme_for=lambda user,slug:programme),
            "published_version":lambda identifier,p,active:(version,content()),"Enrollment":O(objects=records),
            "enrollment_dto":lambda r:{"id":r.pk},"timezone":O(now=lambda:NOW),
            "mutation":lambda user,p,operation,scope,key,expected,data,perform,**kwargs:perform(user,0)})
        result=ns['enroll'](O(pk=1),'orientation',{'course_key':'welcome','version_id':'welcome-v1'},'test-key','"0"')
        self.assertEqual(result,{'id':'enrollment'})
        self.assertEqual(records.create.call_args.kwargs['programme'],programme)
        self.assertNotIn('ethics_attempt',records.create.call_args.kwargs)

    def test_enrollment_and_step_retry_callbacks_project_owned_current_row(self):
        programme=O(pk="a");record=O(pk="owned")
        records=Mock();records.get.return_value=record
        owned=Mock(return_value=record);current=Mock(return_value={'revision':7,'certification':{'status':'revoked'}})
        mutation=Mock(return_value={})
        ns=load(["check_body","enroll","submit_step"],{"TrainingError":TrainingError,"access":O(programme_for=lambda user,slug:programme),
            "Enrollment":O(objects=records),"enrollment_for":owned,"enrollment_dto":current,"mutation":mutation})
        actor=O(pk=1)
        ns['enroll'](actor,'a',{'course_key':'welcome','version_id':'v1'},'test-key','"0"')
        self.assertEqual(mutation.call_args.kwargs['replay'](actor)['revision'],7)
        records.get.assert_called_once_with(programme=programme,user=actor,course_version_id='v1')
        ns['submit_step'](actor,'a','owned','step',{},'next-key','"1"')
        self.assertEqual(mutation.call_args.kwargs['replay'](actor)['certification']['status'],'revoked')
        owned.assert_called_with(actor,'owned',programme)

if __name__=='__main__':unittest.main()
