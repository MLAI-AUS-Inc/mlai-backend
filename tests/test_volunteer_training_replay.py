"""Volunteer adapter source seams; pure unittest, no Django setup or database."""
import ast
from pathlib import Path
from types import SimpleNamespace as O
from unittest.mock import Mock
import unittest
from training.contracts import TrainingError

ROOT=Path(__file__).resolve().parents[1]

def load(names,namespace):
    source=ast.parse((ROOT/'community_chat/volunteer/training/services.py').read_text())
    nodes=[n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes}==set(names)
    exec(compile(ast.Module(nodes,type_ignores=[]),'volunteer-adapter','exec'),namespace)
    return namespace

class VolunteerAdapterTests(unittest.TestCase):
    def test_disabled_summary_has_no_training_schema_dependency(self):
        ns=load(['summary'],{'access':O(scope=lambda user,feature=False:'trusted',enabled=lambda:False,PERMISSIONS={}),
            'settings':O(COMMUNITY_CHAT_RELAY_URL='wss://local.invalid')})
        result=ns['summary'](O(pk=1,community_chat_profile_id='public'))
        self.assertFalse(result['enabled']);self.assertEqual(result['tracks'],[]);self.assertIsNone(result['ethics'])

    def test_briefing_projection_omits_contacts_without_specific_permission(self):
        ns=load(['briefing_ready','briefing_dto'],{'access':O(capabilities=lambda u:{'can_manage_volunteer_briefings':True,'can_view_training_contacts':False}),
            'BRIEFING_REQUIRED':('venue','owner_id'),'etag':lambda r:f'"{r}"','iso':lambda x:x})
        record=O(event_id='synthetic',revision=2,owner_id=1,venue='Practice',access_notes='Practice',arrival_checkin='Practice',supplies='Practice',
            run_sheet_url='https://run.invalid',task_sheet_url='https://task.invalid',incident_route='Practice',instructions='Practice',reviewed_at=None,published=True,
            lead_and_backups=[{'private':'CONTACT'}])
        result=ns['briefing_dto'](record,object())
        self.assertNotIn('lead_and_backups',result);self.assertFalse(result['can_view_contacts'])

    def test_briefing_receipt_replay_uses_current_projection_callback(self):
        shared=Mock();p=O(pk='volunteer')
        shared.access.programme_for.return_value=p
        ns=load(['mutation'],{'access':O(scope=lambda user:'trusted'),'core':shared,'SLUG':'volunteer',
            'get_briefing':Mock(return_value={'can_view_contacts':False}),'briefing_access':Mock()})
        actor=O(pk=1);perform=Mock()
        ns['mutation'](actor,'briefing','event','test-key','"1"',{},perform)
        replay=shared.mutation.call_args.kwargs['replay']
        self.assertEqual(replay(actor),{'can_view_contacts':False})
        ns['get_briefing'].assert_called_once_with(actor,'event',manage=True)

    def test_legacy_enrollment_is_translation_not_separate_persistence(self):
        ns=load(['legacy_enrollment'],{'deepcopy':__import__('copy').deepcopy})
        original={'programme_slug':'volunteer','course_key':'events','certification':{'programme_slug':'volunteer','course_key':'events','status':'revoked'}}
        result=ns['legacy_enrollment'](original)
        self.assertEqual(result['track'],'events');self.assertEqual(result['certification']['track'],'events')
        self.assertNotIn('track',original)

    def test_volunteer_enroll_only_maps_events_to_generic_owned_programme(self):
        shared=Mock();shared.enroll.return_value={'programme_slug':'volunteer','course_key':'events'}
        ns=load(['enroll'],{'TrainingError':TrainingError,'core':shared,'SLUG':'volunteer',
            'check_body':lambda data,allowed:None,'legacy_enrollment':lambda x:x})
        actor=object();ns['enroll'](actor,{'track':'events','version_id':'v1'},'test-key','"0"')
        shared.enroll.assert_called_once_with(actor,'volunteer',{'course_key':'events','version_id':'v1'},'test-key','"0"')
        with self.assertRaises(TrainingError):ns['enroll'](actor,{'track':'tech','version_id':'v1'},'other-key','"0"')

    def test_public_key_binding_unknown_and_ambiguous_fail_closed_in_shared_projection(self):
        from tests.test_training_programmes import load as core_load
        import sys
        from unittest.mock import patch
        a,b,c='a'*64,'b'*64,'c'*64
        devices=Mock();devices.filter.return_value.values_list.return_value=[(a,1),(a,2),(b,3)]
        certs=Mock();record=O(user_id=3);certs.filter.return_value.order_by.return_value=[record]
        ns={'TrainingError':TrainingError,'access':O(scope=lambda u,feature=False:'trusted',enabled=lambda:True,programme_for=lambda u,s:O(pk='p')),
            'active_certificates':lambda p,public:certs,'certificate_dto':lambda r:{'id':'id','programme_slug':'orientation','course_key':'welcome','label':'Welcome verified','course_version':'v1','issued_at':'now','expires_at':None,'status':'active','revision':1}}
        core_load(['badges'],ns)
        with patch.dict(sys.modules,{'community_chat.models':O(CommunityChatDevice=O(objects=devices))}):result=ns['badges'](object(),'orientation',public_keys=[a,b,c])
        self.assertEqual(result['results'][0]['certifications'],[]);self.assertEqual(result['results'][2]['certifications'],[])
        self.assertEqual(result['results'][1]['certifications'][0]['programme_slug'],'orientation')
        self.assertNotIn('member_id',str(result));self.assertNotIn('account_id',str(result))
        query=devices.filter.call_args.kwargs
        self.assertEqual(query['status'],'verified');self.assertTrue(query['revoked_at__isnull']);self.assertFalse(query['verified_at__isnull'])
        self.assertEqual(query['user__community_member_profile__status'],'approved')

if __name__=='__main__':unittest.main()
