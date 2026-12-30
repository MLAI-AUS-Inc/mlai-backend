"""What a founder may do with an article that is being written: only stop it. Reading that changes and asks nothing."""
from copy import deepcopy
import json
import os
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from roo.models import Ledger
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStep
from .tests_founder_journey_unit import JourneyFixture, make_run
from .founder_article_controls import article_controls
from .models import ContentFactoryJob, OrganizationContentConfig

NOTHING = {'canCancel': False, 'canDeny': False, 'cancelCopy': None, 'denyCopy': None, 'cancelOutcome': None}


class FounderArticleControlTests(JourneyFixture, TransactionTestCase):
    def http(self, run, *, user=None, company=None):
        from community_chat.my_startup_journey_views import FounderJourneyView
        request = APIRequestFactory().get('/api/v1/my-startup/journey/', {
            'company_id': str((company or self.company).pk), 'runId': run.run_id})
        force_authenticate(request, user=user or self.owner)
        return FounderJourneyView.as_view()(request)

    def read(self, run):
        before = list(ContentFactoryRun.objects.values())
        configs = list(OrganizationContentConfig.objects.values())
        ledgers = list(Ledger.objects.values())
        with patch('requests.sessions.Session.request', side_effect=AssertionError('GET cannot call a provider')):
            with CaptureQueriesContext(connection) as queries:
                response = self.http(run)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(any(row['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE ')) for row in queries))
        self.assertEqual(list(ContentFactoryRun.objects.values()), before)
        self.assertEqual(list(OrganizationContentConfig.objects.values()), configs)
        self.assertEqual(list(Ledger.objects.values()), ledgers)
        value = response.data['article']['controls']
        self.assertEqual(set(value), set(NOTHING))
        # Nothing of an article waits for an approval any more.
        self.assertEqual((value['canDeny'], value['denyCopy']), (False, None))
        return response.data, value

    def controls(self, run, user=None):
        return article_controls(organization=self.org, company=self.company, user=user or self.owner, run=run)

    def paid(self):
        from integrations.services.article_generation import _ledger_reference_id
        key = 'canonical-owner-cancel-paid'
        PointsService.credit_purchased_topup(user=self.owner, delta=50, description='Synthetic cancel fixture funding',
            idempotency_key='canonical-cancel-funding')
        spend, _ = PointsService.spend(user=self.owner, delta=12, source='CONTENT_FACTORY',
            description='Synthetic actual original article debit', created_by_slack_id='mlai_user:' + str(self.owner.pk),
            idempotency_key='content_factory:charge:' + key, reference_type='CONTENT_FACTORY', reference_id=_ledger_reference_id(key))
        request = {'delivery_mode': 'content_only', 'delivery_mode_confirmed': True, 'domain': self.org.domain,
            'client_request_id': key, 'roo_points_action': 'article_generation', 'roo_points_authorized': True,
            'roo_points_cost': 12, 'roo_points_required': 12, 'roo_points_billing_status': 'charged',
            'roo_points_ledger_id': str(spend.pk), 'roo_points_billing_user_id': self.owner.pk}
        run = make_run(self.org, request=request)
        ContentFactoryJob.objects.create(job_id=run.run_id, domain=self.org.domain, client_request_id=key,
            slack_user_id='mlai_user:' + str(self.owner.pk), request_meta=request,
            billing_status='charged', billing_ledger_id=spend.pk, billing_amount=12)
        return run

    def test_stopping_a_paid_article_only_says_that_points_may_come_back(self):
        run = self.paid()
        for written in (False, True):
            if written:
                ContentFactoryRunStep.objects.create(run=run, step_key='assemble_article', status='running', started_at=timezone.now())
            payload, controls = self.read(run)
            self.assertTrue(controls['canCancel'])
            self.assertEqual(controls['cancelOutcome'], {'state': 'refund', 'points': 12, 'freeArticle': False})
            self.assertIn('12 points may be returned', controls['cancelCopy']['body'])
            self.assertIn('after the stop', controls['cancelCopy']['body'])
        target = os.environ.get('FOUNDER_EXPORT_R5_CONTROLS')
        if target:
            Path(target).write_text(json.dumps({'source': 'actual authenticated FounderJourneyView GET, real synthetic original ARTICLE debit, no worker/provider or mutation',
                'companyId': str(self.company.pk), 'runId': run.run_id, 'payload': payload}, indent=2) + '\n')

    def test_actual_http_free_grant_never_promises_an_immediate_release_or_points(self):
        from .first_article_entitlement import reserve_entitlement, entitled_authorization
        request = {'domain': self.org.domain, 'client_request_id': 'canonical-free-cancel',
            'delivery_mode': 'content_only', 'delivery_mode_confirmed': True, 'topic': 'Retained synthetic article',
            'expected_cost_points': 0}
        grant = reserve_entitlement(organization=self.org, user=self.owner, client_request_id=request['client_request_id'],
            data=request, config=self.built.config)
        self.assertIsNotNone(grant)
        request.update(entitled_authorization(domain=self.org.domain, action='article_generation', ledger=grant))
        run = make_run(self.org, request=request)
        for written in (False, True):
            if written:
                ContentFactoryRunStep.objects.create(run=run, step_key='assemble_article', status='running', started_at=timezone.now())
            _, controls = self.read(run)
            self.assertTrue(controls['canCancel'])
            self.assertEqual(controls['cancelOutcome'], {'state': 'no_charge', 'points': None, 'freeArticle': True})
            self.assertIn("confirm whether your free article can be used again", controls['cancelCopy']['body'])
        self.assertFalse(Ledger.objects.filter(kind__in=['SPEND', 'REFUND']).exists())

    def test_an_article_with_a_page_of_its_own_has_no_draft_before_it_is_finished(self):
        from founder_articles.runs import MARK
        run = make_run(self.org, request={'domain': self.org.domain, 'topic': 'Retained synthetic article', MARK: True})
        _, controls = self.read(run)
        self.assertTrue(controls['canCancel'])
        self.assertEqual(controls['cancelCopy']['body'], "We'll stop this article. There is no draft yet.")

    def test_frozen_invalid_roster_inactive_foreign_and_member_do_not_receive_owner_commands(self):
        from core.models import User
        run = make_run(self.org)
        original = deepcopy(self.built.config.pillar_strategy)
        for roster in ({'version': 1, 'frozen': True, 'owner_user_id': self.owner.pk}, ['invalid']):
            OrganizationContentConfig.objects.filter(organization=self.org).update(pillar_strategy={**original, 'startup_team': roster})
            response = self.http(run)
            self.assertIn(response.status_code, {200, 404}, response.data)
            # Invalid retained ownership may be hidden by the facade before
            # projection; it must never be treated as a command capability.
            if response.status_code == 200:
                self.assertEqual(response.data['article']['controls'], NOTHING)
            self.assertEqual(self.controls(run), NOTHING)
        OrganizationContentConfig.objects.filter(organization=self.org).update(pillar_strategy=original)
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        response = self.http(run)
        self.assertIn(response.status_code, {200, 403, 404})
        if response.status_code == 200:
            self.assertFalse(response.data['article']['controls']['canCancel'])
        User.objects.filter(pk=self.owner.pk).update(is_active=True)
        other = User.objects.create_user(email='synthetic-control-reader@example.test')
        response = self.http(run, user=other)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.controls(run, user=other), NOTHING)

    def test_an_article_that_is_over_or_can_be_read_is_never_offered_to_be_stopped(self):
        from founder_articles import store
        from founder_articles.tests.sample import article
        run = make_run(self.org)
        self.assertTrue(self.controls(run)['canCancel'])
        closed = {'article_terminal_refund': {'status': 'refunded', 'settlement_reason': 'not_written'}}
        for status, result in [('completed', {}), ('cancelled', {}), ('denied', {}), ('failed', closed), ('blocked', closed)]:
            with self.subTest(status=status):
                ContentFactoryRun.objects.filter(pk=run.pk).update(status=status, result=result)
                run.refresh_from_db()
                self.assertEqual(self.controls(run), NOTHING)
        # A run that stopped with a draft that can be read, whatever its own status says.
        readable = make_run(self.org, status='blocked')
        store.keep(readable, article())
        self.assertEqual(self.controls(readable), NOTHING)
