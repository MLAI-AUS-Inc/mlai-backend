"""Database-free rollout registration/import regression tests; no Django setup."""
import ast
import builtins
import importlib.util
from pathlib import Path
from types import ModuleType,SimpleNamespace as O
import sys
import unittest
from unittest.mock import patch
from training import disabled_contracts
from training.contracts import TrainingError

ROOT=Path(__file__).resolve().parents[1]

class TrainingRegistrationTests(unittest.TestCase):
    def test_disabled_app_not_in_installed_apps_and_enabled_app_is_explicit(self):
        tree=ast.parse((ROOT/'mlai/settings.py').read_text())
        assignment=next(n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='INSTALLED_APPS' for t in n.targets))
        guarded=next(n for n in tree.body if isinstance(n,ast.If) and any(isinstance(call,ast.Call) and isinstance(call.func,ast.Attribute) and call.func.attr=='append' and isinstance(call.func.value,ast.Name) and call.func.value.id=='INSTALLED_APPS' and any(isinstance(a,ast.Constant) and a.value=='training.apps.TrainingConfig' for a in call.args) for call in ast.walk(n)))
        for enabled in [False,True]:
            ns={'COMMUNITY_CHAT_TRAINING_ENABLED':enabled}
            exec(compile(ast.Module([assignment,guarded],type_ignores=[]),'actual-settings-registration','exec'),ns)
            self.assertEqual('training.apps.TrainingConfig' in ns['INSTALLED_APPS'],enabled)
        flag=next(n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='COMMUNITY_CHAT_TRAINING_ENABLED' for t in n.targets))
        self.assertLess(flag.lineno,assignment.lineno)

    def test_disabled_adapter_does_not_register_pending_models(self):
        tree=ast.parse((ROOT/'community_chat/models.py').read_text())
        guard=next(n for n in tree.body if isinstance(n,ast.If) and any(isinstance(x,ast.ImportFrom) and x.module=='volunteer.training.models' for x in ast.walk(n)))
        imports=[]
        def importing(name,*args,**kwargs):
            imports.append(name)
            return O(**{key:object() for key in ('VolunteerAvailability','VolunteerTrainingRestriction','EventVolunteerBriefing','EventVolunteerBriefingAccess')})
        for enabled in [False,True]:
            imports.clear();ns={'settings':O(COMMUNITY_CHAT_TRAINING_ENABLED=enabled),'__builtins__':{**vars(builtins),'__import__':importing}}
            exec(compile(ast.Module([guard],type_ignores=[]),'actual-adapter-registration','exec'),ns)
            self.assertEqual(imports,['volunteer.training.models'] if enabled else [])

    def load_disabled_routes(self,relative,module_name):
        django=ModuleType('django');conf=ModuleType('django.conf');urls=ModuleType('django.urls')
        conf.settings=O(COMMUNITY_CHAT_TRAINING_ENABLED=False)
        urls.path=lambda route,view:(route,view)
        view_names=('ProgrammeListView','SummaryView','VolunteerSummaryView','BadgesView','DisabledView')
        disabled=ModuleType('training.disabled_views')
        for name in view_names:setattr(disabled,name,type(name,(),{'as_view':classmethod(lambda cls:cls.__name__)}))
        real_import=builtins.__import__
        def fence(name,globals=None,locals=None,fromlist=(),level=0):
            package=(globals or {}).get('__package__','')
            if (name in ('training.models','training.services','training.views','community_chat.volunteer.training.views')
                or 'views' in fromlist and package in ('training','community_chat.volunteer.training')):
                raise AssertionError('Schema-bearing training import while disabled')
            return real_import(name,globals,locals,fromlist,level)
        with patch.dict(sys.modules,{'django':django,'django.conf':conf,'django.urls':urls,'training.disabled_views':disabled}),patch('builtins.__import__',side_effect=fence):
            spec=importlib.util.spec_from_file_location(module_name,ROOT/relative)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module.urlpatterns

    def test_disabled_shared_routes_never_import_real_training_views(self):
        paths=dict(self.load_disabled_routes('training/urls.py','training.registration_probe'))
        self.assertEqual(paths['programmes/'],'ProgrammeListView')
        self.assertEqual(paths['programmes/<slug:programme_slug>/summary/'],'SummaryView')
        self.assertEqual(paths['programmes/<slug:programme_slug>/certifications/badges/'],'BadgesView')

    def test_disabled_volunteer_routes_never_import_real_training_views(self):
        paths=dict(self.load_disabled_routes('community_chat/volunteer/training/urls.py','community_chat.volunteer.training.registration_probe'))
        self.assertEqual(paths['training/summary/'],'VolunteerSummaryView')
        self.assertEqual(paths['certifications/badges/'],'BadgesView')

    def test_disabled_projections_preserve_account_binding_without_models(self):
        actor=O(pk=3,community_chat_profile_id='public-member')
        for volunteer in [False,True]:
            result=disabled_contracts.summary(actor,'trusted','wss://relay.invalid',volunteer=volunteer)
            self.assertFalse(result['enabled']);self.assertEqual(result['account_id'],'3')
            self.assertEqual(result['member_id'],'public-member');self.assertEqual(result['certifications'],[])
            self.assertTrue(all(value is False for value in result['capabilities'].values()))
        self.assertEqual(disabled_contracts.badges(public_keys=['A'*64,'a'*64]),{'results':[{'public_key':'a'*64,'certifications':[]}]})
        for kwargs in ({},{'public_keys':['bad']},{'public_keys':['a'*64]*51},{'public_keys':['a'*64],'member_ids':['bad']}):
            with self.subTest(kwargs=kwargs),self.assertRaises(TrainingError):disabled_contracts.badges(**kwargs)

    def test_disabled_boundary_keeps_existing_auth_and_membership_without_schema_imports(self):
        source=(ROOT/'training/views_boundary.py').read_text()
        for expected in ['CommunityChatAccountAuthentication','CustomJWTAuthentication','IsAuthenticated','access.scope(request.user,feature=False)','private, no-store']:
            self.assertIn(expected,source)
        for relative in ['training/disabled_views.py','training/views_boundary.py','training/disabled_contracts.py']:
            source=(ROOT/relative).read_text()
            self.assertNotIn('training.models',source);self.assertNotIn('training.services',source)

    def test_pilot_proposal_import_does_not_import_unregistered_models(self):
        tree=ast.parse((ROOT/'training/management/commands/seed_training_pilot.py').read_text())
        top_imports=[n.module for n in tree.body if isinstance(n,ast.ImportFrom)]
        self.assertNotIn('training.models',top_imports);self.assertNotIn('training.services',top_imports)

if __name__=='__main__':unittest.main()
