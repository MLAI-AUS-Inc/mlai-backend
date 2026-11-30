"""Pure training policy tests; no Django imports, DB runner or migrations."""
from dataclasses import replace
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from community_chat.volunteer.training.catalogue import ETHICS_DRAFT, EVENTS_DRAFT
from community_chat.volunteer.training.contracts import (Course, TrainingError, availability_payload,
    completion_ready, idempotency_key, revision_from_header, score_ethics, score_step, validate_course)


class TrainingContractsTests(unittest.TestCase):
    def correct_ethics(self):
        return {question.id:question.correct_option for step in ETHICS_DRAFT.steps for question in step.questions}

    def test_ethics_requires_all_five_in_one_attempt(self):
        correct=self.correct_ethics()
        self.assertTrue(score_ethics(ETHICS_DRAFT,correct)["passed"])
        first=ETHICS_DRAFT.steps[0].questions[0]
        correct[first.id]=next(option.id for option in first.options if option.id != first.correct_option)
        outcome=score_ethics(ETHICS_DRAFT,correct)
        self.assertEqual(outcome["score"],4);self.assertFalse(outcome["passed"])
        self.assertEqual(len(outcome["feedback"]),5)

    def test_partial_unknown_or_forged_scores_refused(self):
        correct=self.correct_ethics()
        for responses in [{}, {**correct,"score":5}, {**correct,"respect":True}, {**correct,"respect":"not-an-option"}]:
            with self.subTest(responses=responses),self.assertRaises(TrainingError):score_ethics(ETHICS_DRAFT,responses)

    def test_no_answer_keys_in_public_questions(self):
        for course in [ETHICS_DRAFT,EVENTS_DRAFT]:
            payload=json.dumps([step.public() for step in course.steps])
            self.assertNotIn('correct_option',payload)
            self.assertNotIn('"grading"',payload)
            self.assertNotIn('"feedback"',payload)

    def test_empty_or_tech_cannot_certify(self):
        for course in [replace(EVENTS_DRAFT,steps=()),replace(EVENTS_DRAFT,track="tech")]:
            with self.assertRaises(TrainingError):completion_ready(course,[])

    def test_optional_events_chapter_refused(self):
        course=replace(EVENTS_DRAFT,steps=(replace(EVENTS_DRAFT.steps[0],required=False),*EVENTS_DRAFT.steps[1:]))
        with self.assertRaises(TrainingError):validate_course(course)

    def test_all_seven_required_and_no_unknown_step(self):
        ids=[step.id for step in EVENTS_DRAFT.steps]
        self.assertFalse(completion_ready(EVENTS_DRAFT,ids[:-1]))
        self.assertTrue(completion_ready(EVENTS_DRAFT,ids))
        with self.assertRaises(TrainingError):completion_ready(EVENTS_DRAFT,ids+["forged"])

    def test_server_scores_checks_and_final_acknowledgement(self):
        for step in EVENTS_DRAFT.steps:
            responses={q.id:q.correct_option for q in step.questions}
            result=score_step(step,{"responses":responses,"acknowledged":True})
            self.assertTrue(result["passed"])
        final=EVENTS_DRAFT.steps[-1]
        self.assertFalse(score_step(final,{"responses":{q.id:q.correct_option for q in final.questions}})["passed"])
        with self.assertRaises(TrainingError):score_step(final,{"responses":{},"completed":True})

    def test_versions_digest_and_definitions_immutable(self):
        self.assertEqual(ETHICS_DRAFT.digest,ETHICS_DRAFT.digest)
        self.assertNotEqual(ETHICS_DRAFT.digest,replace(ETHICS_DRAFT,summary="New draft").digest)
        with self.assertRaises(Exception):ETHICS_DRAFT.steps[0].title="Edited"
        with self.assertRaises(TrainingError):validate_course(replace(ETHICS_DRAFT,steps=ETHICS_DRAFT.steps[:4]))

    def test_revision_and_idempotency_validation(self):
        self.assertEqual(revision_from_header('"0"',creating=True),0)
        self.assertEqual(revision_from_header('"2"'),2)
        for value in [None,'2','*','W/"2"','"-1"']:
            with self.assertRaises(TrainingError):revision_from_header(value)
        with self.assertRaises(TrainingError):revision_from_header('"1"',creating=True)
        self.assertEqual(idempotency_key('synthetic-training-1'),'synthetic-training-1')
        with self.assertRaises(TrainingError):idempotency_key('short')

    def test_availability_optional_states_and_real_timezone(self):
        for state in ['not_provided','unavailable']:
            self.assertEqual(availability_payload({'status':state,'timezone':'Australia/Sydney','windows':[]})['status'],state)
        value=availability_payload({'status':'provided','timezone':'Australia/Melbourne','windows':[{'weekday':0,'start':'09:00','end':'12:00'}]})
        self.assertEqual(value['windows'][0]['start'],'09:00')
        for payload in [dict(status='provided',timezone='Invented/City'),dict(status='unavailable',timezone='UTC',windows=[{'weekday':0}]),
                        dict(status='provided',timezone='UTC',windows=[{'weekday':True}]),
                        dict(status='provided',timezone='UTC',windows=[{'weekday':0,'start':'12:00','end':'09:00'}]),
                        dict(status='provided',timezone='UTC',windows=[{'weekday':0},{'weekday':0,'start':'09:00','end':'10:00'}])]:
            with self.subTest(payload=payload),self.assertRaises(TrainingError):availability_payload(payload)


if __name__=='__main__':unittest.main()
